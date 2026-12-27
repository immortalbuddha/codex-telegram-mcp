import asyncio
import msvcrt
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import ClientDecodeError, TelegramServerError
from aiohttp import ClientPayloadError
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import install
import telegram_mcp as server
from test_bridge import click, msg


class ReceiverTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.state = Path(tempfile.mkdtemp(prefix="mcp-test-"))
        for name, value in (("STATE", self.state), ("claude_active", lambda: False), ("owner_id", lambda: 7)):
            self.enterContext(patch.object(server.tg, name, value))
        self.receiver = server.Receiver()
        self.enterContext(patch.object(server, "RETRY", 0.02))

    async def test_old_instance_finishes_late(self):
        self.receiver.session = AsyncMock(return_value=None)
        with (self.state / "listener.lock").open("a+b") as lock:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            task = asyncio.create_task(self.receiver.run())
            await asyncio.sleep(.06)
            self.assertFalse(task.done())
            self.receiver.session.assert_not_awaited()
            self.assertEqual(self.receiver.status().state, "standby")
        await asyncio.wait_for(task, 1)
        self.receiver.session.assert_awaited_once_with(7)
        self.assertEqual(self.receiver.status().state, "off")

    async def test_standby_reports_live_poll_and_honours_off(self):
        other = server.Receiver()
        other.state = "standby"
        self.receiver.offset = 21
        self.receiver.publish("polling")
        self.assertTrue(other.status().ready)
        self.receiver.publish("off")
        self.assertFalse(other.status().ready)
        self.assertFalse(other.enabled(time.time() - 10))
        self.assertTrue(other.enabled(time.time() + 10))
        self.assertEqual(other.offset, 21)

    async def test_stale_poll_does_not_confirm_connection(self):
        self.receiver.publish("polling")
        other = server.Receiver()
        other.state = "standby"
        with patch.object(server.time, "time", return_value=time.time() + 60):
            self.assertFalse(other.status().ready)

    async def test_temporary_error_does_not_stop_receiver(self):
        self.receiver.session = AsyncMock(side_effect=[OSError(), RuntimeError(), None])
        await asyncio.wait_for(self.receiver.run(), 1)
        self.assertEqual(self.receiver.session.await_count, 3)

    async def test_health_needs_recent_poll_and_connection(self):
        self.receiver.state = "polling"
        self.assertFalse(self.receiver.status().ready)
        self.receiver.last_poll = time.monotonic()
        self.assertTrue(self.receiver.status().ready)
        self.receiver.last_poll -= 90
        self.assertFalse(self.receiver.status().ready)
        self.receiver.state = "waiting_cli"
        self.receiver.last_poll = time.monotonic()
        self.assertFalse(self.receiver.status().ready)

    async def test_off_does_not_restart(self):
        self.receiver.session = AsyncMock()
        with patch.object(server.tg, "claude_active", return_value=True):
            task = asyncio.create_task(self.receiver.run())
            await asyncio.sleep(.05)
            self.assertEqual(self.receiver.status().state, "claude")
            self.receiver.session.assert_not_called()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_invalid_input_never_reaches_telegram(self):
        with patch.object(server.tg, "telegram") as connect:
            for name, args in [("send", {}), ("send", {"text": "  "}), ("send", {"files": ["a"] * 6}),
                               ("send", {"text": "x", "chat_id": 88}), ("edit", {"message_id": True, "text": "a"}),
                               ("react", {"message_id": 0, "emoji": "x"}), ("status", {"x": 1}), ("test", {})]:
                result = await server.invoke(name, args)
                self.assertTrue(result.isError)
            connect.assert_not_called()

    async def test_status_is_local(self):
        with patch.object(server.tg, "telegram") as connect:
            result = await server.invoke("status", {})
        self.assertFalse(result.isError)
        self.assertFalse(result.structuredContent["ready"])
        connect.assert_not_called()

    def channel(self, *batches):
        codex = SimpleNamespace(cli="tid", thread="tid", events=asyncio.Queue(), first_pending=False,
                                current_cli=AsyncMock(return_value="tid"), resume_cli=AsyncMock(return_value=None),
                                call=AsyncMock(return_value={"turn": {"id": "turn"}}))
        bot = AsyncMock()
        bot.get_updates.side_effect = batches
        chat = server.tg.Chat(bot, 7, codex)
        chat.active = True
        self.enterContext(patch.object(server.tg, "cli_pid", return_value=99))
        return chat

    @staticmethod
    def update(number, text, date=101, user=7):
        update = msg(text, user)
        update.update_id = number
        update.message.date = datetime.fromtimestamp(date, UTC)
        return update

    async def test_status_does_not_run_backlog(self):
        stale = self.update(1, "old task", 99)
        chat = self.channel([stale], [stale, self.update(2, "/status")], [self.update(3, "/off")])
        await self.receiver.receive(chat, 99, 100)
        self.assertEqual([x.kwargs["offset"] for x in chat.bot.get_updates.await_args_list], [None, None, 3])
        self.assertIn("Codex CLI", chat.bot.send_message.await_args_list[0].args[1])
        self.assertIn("Claude Code", chat.bot.send_message.await_args_list[0].args[1])
        self.assertNotIn("old task", chat.bot.send_message.await_args_list[0].args[1])
        chat.codex.call.assert_not_called()

    async def test_poll_network_failure_keeps_agents(self):
        error = server.TelegramNetworkError(method=None, message="test")
        chat = self.channel([self.update(1, "/agent test claude")], error,
                            [self.update(2, "/status")], [self.update(3, "/off")])
        with patch.object(server.asyncio, "sleep", new_callable=AsyncMock):
            await self.receiver.receive(chat, 99, 100)
        self.assertIn("Выбран test", chat.bot.send_message.await_args_list[1].args[1])
        self.assertEqual([x.kwargs["offset"] for x in chat.bot.get_updates.await_args_list], [None, 2, 2, 3])
        chat.codex.call.assert_not_called()

    async def test_telegram_server_failure_keeps_agents(self):
        for error in (TelegramServerError(method=None, message="Bad Gateway"),
                      ClientDecodeError("Failed to decode object", ValueError(), "<html>")):
            self.receiver = server.Receiver()
            chat = self.channel([self.update(1, "/agent test claude")], error,
                                [self.update(2, "/status")], [self.update(3, "/off")])
            with patch.object(server.asyncio, "sleep", new_callable=AsyncMock):
                await self.receiver.receive(chat, 99, 100)
            self.assertIn("Выбран test", chat.bot.send_message.await_args_list[1].args[1])

    async def test_buttons_of_previous_session_get_an_answer(self):
        def press(number, date):
            update = click("refresh")
            update.update_id, update.callback_query.message.date = number, date
            return update
        old = datetime.fromtimestamp(50, UTC)
        # У недоступного сообщения Telegram присылает date=0 вместо даты.
        chat = self.channel([press(1, 0), press(2, old)], [self.update(3, "/status")], [press(4, old)],
                            [self.update(5, "/off")])
        await self.receiver.receive(chat, 99, 100)
        self.assertEqual([x.kwargs["offset"] for x in chat.bot.get_updates.await_args_list], [None, 3, 4, 5])
        answers = [x.kwargs.get("text") for x in chat.bot.answer_callback_query.await_args_list]
        self.assertEqual(len(answers), 3)
        self.assertTrue(all("/status" in text for text in answers[:2]))
        chat.bot.edit_message_text.assert_awaited_once()

    async def test_expired_button_does_not_stop_receiver(self):
        update = click("refresh")
        update.update_id, update.callback_query.message.date = 1, 0
        chat = self.channel([update], [self.update(2, "/off")])
        chat.bot.answer_callback_query.side_effect = server.TelegramBadRequest(method=None, message="query is too old")
        await self.receiver.receive(chat, 99, 100)
        self.assertEqual(self.receiver.offset, 3)

    async def test_lost_codex_connection_does_not_replay_command(self):
        chat = self.channel([self.update(1, "one")], [self.update(2, "/off")])
        chat.codex.call.side_effect = ConnectionError()
        await self.receiver.receive(chat, 99, 100)
        chat.codex.call.assert_awaited_once()
        self.assertEqual(chat.bot.get_updates.await_args.kwargs["offset"], 2)
        self.assertIn("/status", chat.bot.send_message.await_args_list[0].args[1])

    async def test_unexpected_failure_does_not_replay_command(self):
        chat = self.channel([self.update(1, "one")])
        chat.codex.call.side_effect = LookupError()
        with self.assertRaises(LookupError):
            await self.receiver.receive(chat, 99, 100)
        self.assertEqual(self.receiver.offset, 2)

    async def test_broken_attachment_download_keeps_session(self):
        for error in (ClientPayloadError(), TimeoutError()):
            self.receiver = server.Receiver()
            photo = self.update(1, None)
            photo.message.photo = [SimpleNamespace(file_size=5)]
            chat = self.channel([photo], [self.update(2, "/off")])
            chat.bot.download.side_effect = error
            await self.receiver.receive(chat, 99, 100)
            self.assertIn("вложение", chat.bot.send_message.await_args_list[0].args[1])
            self.assertEqual(self.receiver.offset, 3)

    async def test_failure_in_one_agent_does_not_restart_the_others(self):
        chat = self.channel([self.update(1, "/agent test claude"), self.update(2, "/codex Пример")],
                            [self.update(3, "/status")], [self.update(4, "/off")])
        chat.codex.call.side_effect = RuntimeError("RPC")
        await self.receiver.receive(chat, 99, 100)
        self.assertIn("Выбран test", chat.bot.send_message.await_args_list[-2].args[1])
        self.assertEqual(chat.bot.get_updates.await_args_list[1].kwargs["offset"], 3)
        chat.codex.call.assert_awaited_once()

    async def test_first_message_and_followup(self):
        chat = self.channel([self.update(1, "ignored", user=8), self.update(2, "one"), self.update(3, "two")],
                            [self.update(4, "/off")])
        await self.receiver.receive(chat, 99, 100)
        self.assertEqual([x.args[0] for x in chat.codex.call.await_args_list], ["turn/start", "turn/steer"])
        self.assertEqual(chat.bot.get_updates.await_args.kwargs["offset"], 4)

    async def test_no_delivery_if_thread_changes_while_polling(self):
        chat = self.channel([self.update(1, "one")])
        chat.codex.current_cli.side_effect = ["tid", "other"]
        with self.assertRaises(server.tg.WaitForCli):
            await self.receiver.receive(chat, 99, 100)
        chat.codex.call.assert_not_called()
        self.assertIsNone(self.receiver.offset)

    async def test_no_replay_after_typing_failure(self):
        chat = self.channel([self.update(12, "one")])
        chat.bot.send_chat_action.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await self.receiver.receive(chat, 99, 100)
        self.assertEqual(self.receiver.offset, 13)
        chat.codex.call.assert_awaited_once()

    async def test_inbox_is_cleaned_on_start_and_once_a_day(self):
        chat = self.channel([], [], [self.update(1, "/off")])
        with patch.object(server.tg, "clean_inbox") as clean:
            await self.receiver.receive(chat, 99, 100)
            clean.assert_called_once()
            self.receiver.clean_at -= 86401
            await self.receiver.receive(self.channel([self.update(2, "/off")]), 99, 100)
            self.assertEqual(clean.call_count, 2)

    async def test_edit_formats_text_and_rejects_too_long(self):
        with patch.object(server.tg, "telegram") as connect:
            bot = connect.return_value.context.return_value.__aenter__.return_value
            bot.edit_message_text = AsyncMock()
            result = await server.invoke("edit", {"message_id": 15, "text": "**Готово**"})
            self.assertFalse(result.isError)
            self.assertEqual(bot.edit_message_text.await_args.args, ("Готово",))
            self.assertEqual([e.type for e in bot.edit_message_text.await_args.kwargs["entities"]], ["bold"])
            result = await server.invoke("edit", {"message_id": 15, "text": "🪙" * 2100})
            self.assertTrue(result.isError)
            bot.edit_message_text.assert_awaited_once()

    async def test_mcp_delivery_uses_owner_only(self):
        with patch.object(server.tg, "telegram") as connect:
            bot = connect.return_value.context.return_value.__aenter__.return_value
            bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=15))
            receipt = await server.invoke("send", {"text": "test"})
            self.assertEqual(receipt.structuredContent, {"message_ids": [15]})
            self.assertEqual(bot.send_message.await_args.args, (7, "test"))
            bot.edit_message_text = AsyncMock()
            bot.set_message_reaction = AsyncMock()
            for name, arg in [("edit", {"text": "update"}), ("react", {"emoji": "👍"})]:
                result = await server.invoke(name, {"message_id": 15, **arg})
                self.assertEqual(result.structuredContent, {"message_ids": [15]})
            self.assertEqual(bot.edit_message_text.await_args.kwargs["chat_id"], 7)
            self.assertEqual(bot.set_message_reaction.await_args.args, (7, 15))


    async def test_send_only_mode_for_claude_window(self):
        with patch.object(server.tg, "telegram") as connect, patch.object(server.receiver, "state", "send"):
            bot = connect.return_value.context.return_value.__aenter__.return_value
            bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=15))
            self.assertEqual([t.name for t in await server.list_tools()], ["send"])
            self.assertFalse((await server.invoke("send", {"text": "Готово"})).isError)
            self.assertEqual(bot.send_message.await_args.args, (7, f"[Claude · {Path.cwd().name[:32]}] Готово"))
            for name in ("edit", "react", "status"):
                self.assertTrue((await server.invoke(name, {})).isError)
            with patch.object(server.Receiver, "run") as run:
                async with server.lifespan(server.app):
                    pass
            run.assert_not_called()

    async def test_refused_file_names_reason_and_sends_nothing(self):
        with patch.object(server.tg, "telegram") as connect, patch.object(server.tg, "DESKTOP", Path.cwd()):
            bot = connect.return_value.context.return_value.__aenter__.return_value
            bot.send_message = AsyncMock()
            result = await server.invoke("send", {"text": "a", "files": ["README.md", "LICENSE"]})
            self.assertTrue(result.isError)
            self.assertIn("Файл 2. Файлы без расширения", result.content[0].text)
            self.assertNotIn("LICENSE", result.content[0].text)
            bot.send_message.assert_not_called()


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    def test_install_panel_backs_up_live_modules_and_repeats(self):
        home = Path(tempfile.mkdtemp(prefix="mcp-install-"))
        root = home / ".codex/telegram"
        root.mkdir(parents=True)
        legacy = home / ".claude/channels/telegram"
        legacy.mkdir(parents=True)
        (legacy / "access.json").touch()
        (legacy / ".env").touch()
        config = root.parent / "config.toml"
        config.write_text("[features]\nmcp_lazy_stdio_startup = false\n[mcp_servers.telegram]\n"
                          f"command = 'python'\nargs = ['{root / 'telegram_mcp.py'}', '--mcp']\n", "utf-8")
        for module in ("telegram_bridge", "telegram_mcp"):
            (root / f"{module}.py").write_bytes(b"old")
        with patch.object(install.subprocess, "run") as calls:
            install.install(home)
            settings = config.read_bytes()
            install.install(home)
        self.assertFalse(any("--pair" in c.args[0] for c in calls.call_args_list))
        self.assertEqual(config.read_bytes(), settings)
        for module in ("telegram_bridge", "telegram_mcp"):
            self.assertEqual((root / f"{module}.before-agents.py").read_bytes(), b"old")
        for name in ("telegram_bridge.py", "telegram_mcp.py", "agents.py", "claude_live.py"):
            self.assertEqual((root / name).read_bytes(), Path(name).read_bytes())

    def test_config_preserves_other_servers_and_repeats(self):
        root = Path("C:/codex/telegram")
        for nl in ("\n", "\r\n"):
            src = nl.join(["[features]", "mcp_lazy_stdio_startup = false", "[mcp_servers.telegram]",
                           "command = 'python'", "args = ['C:/codex/telegram/telegram_bridge.py', '--mcp']",
                           "", "[mcp_servers.local]", "command = 'keep'", ""]).encode()
            updated = install.server_config(src, root)
            self.assertEqual(install.server_config(updated, root), updated)
            self.assertIn(b"telegram_mcp.py", updated)
            self.assertEqual(src.split(b"[mcp_servers.local]")[1], updated.split(b"[mcp_servers.local]")[1])

    async def test_send_only_stdio(self):
        params = StdioServerParameters(command=sys.executable,
            args=["-I", "-B", "-X", "utf8", "telegram_mcp.py", "--send"])
        async with asyncio.timeout(30), stdio_client(params) as streams, ClientSession(*streams) as client:
            start = await client.initialize()
            tools = (await client.list_tools()).tools
        self.assertIn("дай ответ в тг", start.instructions)
        self.assertEqual([t.name for t in tools], ["send"])

    async def test_stdio(self):
        params = StdioServerParameters(command=sys.executable,
            args=["-I", "-B", "-X", "utf8", "telegram_mcp.py", "--inspect"])
        async with asyncio.timeout(30), stdio_client(params) as streams, ClientSession(*streams) as client:
            await client.initialize()
            tools = {t.name: t for t in (await client.list_tools()).tools}
            status = await client.call_tool("status", {})
            write = await client.call_tool("send", {"text": "test"})
        self.assertEqual(set(tools), {"send", "edit", "react", "status"})
        self.assertTrue(tools["status"].annotations.readOnlyHint)
        self.assertFalse(tools["send"].inputSchema["additionalProperties"])
        self.assertEqual(status.structuredContent["state"], "inspect")
        self.assertTrue(write.isError)
