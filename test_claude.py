import asyncio
import os
import tempfile
import time
import unittest
import winreg
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch

import agents
import autostart
import claude_live
import telegram_bridge as tg
import telegram_mcp as server
from test_bridge import click, msg


def codex(kind=None):
    if kind:
        return kind()
    return Obj(thread="main", cli="main", cwd=tg.DESKTOP, first_pending=False, events=asyncio.Queue(), windows={},
               call=AsyncMock(return_value={"turn": {"id": "turn1"}}), write=Mock())


class Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.state = Path(tempfile.mkdtemp(prefix="claude-test-"))
        self.enterContext(patch.object(tg, "STATE", self.state))
        self.bot = AsyncMock()
        self.bot.id = 5
        self.bot.send_message.return_value = Obj(message_id=15)
        self.window = Obj(pid=42, sid="first", cwd=tg.DESKTOP, status="idle", pipe="local", waiting="", since=1,
                          started="0", history=lambda: self.state / "none.jsonl")
        self.windows = self.enterContext(patch.object(agents, "windows", return_value=[self.window]))
        self.enterContext(patch.object(claude_live, "current", side_effect=lambda pid: self.window))
        self.post = self.enterContext(patch.object(claude_live, "post"))

    def make(self, kind=None, carry=None):
        chat = tg.Chat(self.bot, 7, codex(kind))
        self.panel = agents.Panel(chat, time.time(), carry)
        self.addAsyncCleanup(self.panel.close)
        return self.panel

    async def tick(self):
        self.panel.next_tick = 0
        await self.panel.tick()

    def said(self):
        return [c.args[1] for c in self.bot.send_message.await_args_list]

    def sent(self):
        return [c.args[2] for c in self.post.call_args_list]

    def done(self, name="claude", ok=True):
        return self.panel.event({"claude": name, "turn": self.panel.states[name].turn, "ok": ok, "answer": "итог"})


class QueueTests(Base):
    async def test_messages_wait_and_go_in_order(self):
        self.make()
        for text in ("/claude один", "/claude два", "/claude три"):
            await self.panel.update(msg(text))
        self.assertEqual(self.sent(), ["один"])
        self.assertIn("номер 2", self.said()[-1])
        await self.tick()
        self.assertEqual(self.sent(), ["один"])
        await self.done()
        await self.panel.update(msg("/claude четыре"))  # Окно свободно, но очередь важнее.
        await self.tick()
        self.assertEqual(self.sent(), ["один", "два"])
        for _ in range(2):
            await self.done()
            await self.tick()
        self.assertEqual(self.sent(), ["один", "два", "три", "четыре"])
        self.assertEqual(self.bot.edit_message_reply_markup.await_count, 3)

    async def test_window_busy_on_pc(self):
        self.window.status = "busy"
        self.make()
        await self.panel.update(msg("/claude позже"))
        await self.tick()
        self.post.assert_not_called()
        self.window.status = "idle"
        await self.tick()
        self.assertEqual(self.sent(), ["позже"])

    async def test_window_taken_right_before_sending(self):
        self.make()
        self.post.side_effect = [claude_live.Busy(), claude_live.Busy(), None]
        await self.panel.update(msg("/claude раз"))
        await self.tick()
        self.assertEqual(len(self.panel.states["claude"].queue), 1)
        self.assertEqual(len(self.said()), 1)
        await self.tick()
        self.assertEqual(self.sent(), ["раз"] * 3)
        self.assertFalse(self.panel.states["claude"].queue)

    async def test_uncertain_delivery_is_not_repeated(self):
        self.window.status = "busy"
        self.make()
        await self.panel.update(msg("/claude раз"))
        self.window.status = "idle"
        self.post.side_effect = OSError()
        await self.tick()
        await self.tick()
        self.post.assert_called_once()
        self.assertIn("раз", self.said()[-1])

    async def test_queue_does_not_go_to_another_dialog(self):
        self.window.status = "busy"
        self.make()
        await self.panel.update(msg("/claude секретный план"))
        self.windows.return_value = [Obj(**{**vars(self.window), "sid": "second", "status": "idle"})]
        await self.tick()
        self.post.assert_not_called()
        self.assertIn("секретный план", self.said()[-1])
        self.assertFalse(self.panel.states["claude"].queue)

    async def test_closed_window_with_topics_reports_queue(self):
        self.window.status = "busy"
        self.make()
        await self.panel.update(msg("/claude раз"))
        self.windows.return_value = []
        await self.panel.sync_claude()
        self.assertIn("раз", self.said()[-1])

    async def test_remove_button_and_stop(self):
        self.make()
        for text in ("/claude один", "/claude два", "/claude три"):
            await self.panel.update(msg(text))
        button = self.bot.send_message.await_args_list[1].kwargs["reply_markup"].inline_keyboard[0][0]
        self.assertLessEqual(len(button.callback_data.encode()), 64)
        await self.panel.update(click(button.callback_data, user=8))
        self.assertEqual(len(self.panel.states["claude"].queue), 2)
        await self.panel.update(click(button.callback_data))
        self.assertEqual([j.text for j in self.panel.states["claude"].queue], ["три"])
        await self.panel.update(click(button.callback_data))
        self.assertIn("устарела", self.bot.answer_callback_query.await_args.kwargs["text"])
        await self.panel.update(msg("/stop claude"))
        await self.tick()
        self.assertEqual(self.sent(), ["один"])

    async def test_limit_and_separate_agent(self):
        self.make()
        self.panel.add_claude("test", tg.DESKTOP)
        agent = self.panel.claudes["test"]
        async def start(text):
            agent.state.start(text, time.time(), text)
        with patch.object(agent, "start", side_effect=start) as run:
            for i in range(agents.MAX_QUEUE + 2):
                await self.panel.update(msg(f"/to test {i}"))
            self.assertEqual(len(agent.state.queue), agents.MAX_QUEUE)
            self.assertIn("уже", self.said()[-1])
            await self.done("test")
            await self.tick()
            self.assertEqual([c.args[0] for c in run.await_args_list], ["0", "1"])
        self.assertIn("В очереди · 9", agent.state.describe(time.time()))
        agent.state.finish("completed", 1)

    async def test_shutdown_names_unsent_messages(self):
        self.window.status = "busy"
        self.make()
        await self.panel.update(msg("/claude не забудь"))
        await self.panel.close()
        self.assertIn("не забудь", self.said()[-1])


class SharedWindowTests(Base):
    """Первое окно закрыли, второе ведёт claude2. Кнопка claude не должна заводить ему вторую тему."""
    async def test_claude_button_uses_agent_of_the_window(self):
        first = Obj(**{**vars(self.window), "pid": 1, "sid": "old"})
        self.windows.return_value = [first, self.window]
        self.make().topics.on = True
        self.bot.create_forum_topic.side_effect = [Obj(message_thread_id=i) for i in (100, 101, 102)]
        await self.panel.sync_windows()
        topic = self.panel.topics.agents["claude2"]
        await self.panel.update(msg("/to claude2 долгая задача"))
        self.windows.return_value = [self.window]
        async def sync():
            self.panel.next_sync = 0
            await self.panel.sync_windows()
        await sync()
        for action in (click("use:claude"), click("window:first"), msg("/claude"), msg("/claude ещё")):
            await self.panel.update(action)
            await sync()
            self.assertIsNone(self.panel.claudes["claude"].window)
            self.assertEqual(self.panel.selected, "claude2")
        self.assertEqual([j.text for j in self.panel.states["claude2"].queue], ["ещё"])
        await self.done("claude2")
        await sync()
        await self.tick()
        self.assertEqual(self.panel.topics.agents["claude2"], topic)
        self.assertEqual(self.sent(), ["долгая задача", "ещё"])
        self.assertEqual(self.bot.create_forum_topic.await_count, 3)

    async def test_free_window_is_still_connected(self):
        self.make()
        await self.panel.update(click("use:claude"))
        self.assertIs(self.panel.claudes["claude"].window, self.window)


class WaitingTests(Base):
    async def test_alert_once_per_question(self):
        self.make()
        await self.panel.update(msg("/claude один"))
        count = len(self.said())
        self.window.status, self.window.waiting = "waiting", "permission prompt"
        await self.tick()
        self.assertEqual(len(self.said()), count)  # Владелец может быть за компьютером.
        agent = self.panel.claudes["claude"]
        for since in (1, 1, 2):
            self.window.since = since
            agent.waiting_since = time.monotonic() - 5
            await self.tick()
        self.assertEqual(len(self.said()), count + 2)
        self.assertIn("просит разрешение", self.said()[-1])
        await self.panel.dashboard()
        self.assertIn("Ждёт ответа", self.said()[-1])
        self.window.status = "busy"
        await self.tick()
        self.assertEqual(agent.waiting, "")

    async def test_no_alert_for_work_on_pc(self):
        self.make()
        await self.panel.update(msg("/claude"))
        count = len(self.said())
        self.window.status, self.window.waiting = "waiting", "input needed"
        for _ in range(2):
            self.panel.claudes["claude"].waiting_since = time.monotonic() - 5
            await self.tick()
        self.assertEqual(len(self.said()), count)


class OfflineTests(Base):
    async def test_claude_works_and_codex_explains(self):
        self.make(tg.NoCodex)
        await self.panel.update(msg("привет"))
        self.assertEqual(self.sent(), ["привет"])
        for text in ("/codex тест", "/agent a codex", "/new", "/effort codex", "/to codex тест", "/codex"):
            await self.panel.update(msg(text))
            self.assertIn("Codex закрыт", self.said()[-1], text)
        await self.panel.update(msg("/status"))
        self.assertIn("Codex закрыт, работаю с Claude", self.said()[-1])
        buttons = [b.callback_data for row in self.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertNotIn("use:codex", buttons)

    async def test_guest_gets_an_answer_without_codex(self):
        self.make(tg.NoCodex)
        self.panel.guests.allowed = {8: Obj(left=lambda: None)}
        self.panel.guests.say = AsyncMock()
        self.enterContext(patch.object(tg, "DESKTOP", self.state))
        await self.panel.update(msg("задача", 8, 8))
        self.assertIn("Не удалось", self.panel.guests.say.await_args.args[1])

    async def test_topics_skip_closed_codex(self):
        self.make(tg.NoCodex)
        self.panel.topics.on = True
        self.panel.topics.open = AsyncMock()
        await self.panel.sync_windows()
        self.assertEqual([c.args[0] for c in self.panel.topics.open.await_args_list], ["claude"])

    async def test_task_and_queue_survive_reconnect(self):
        old = self.make()
        await self.panel.update(msg("/claude один"))
        await self.panel.update(msg("/claude два"))
        turn = old.states["claude"].turn
        carry = old.handoff()
        self.assertTrue(carry.busy)
        await old.close()
        await old.main.codex.events.put({"claude": "claude", "turn": turn, "ok": True, "answer": "готово"})
        await old.main.codex.events.put(None)
        panel = self.make(tg.NoCodex, carry)
        self.assertEqual(panel.main.codex.events.qsize(), 1)
        await panel.event(panel.main.codex.events.get_nowait())
        self.assertTrue(any("готово" in text for text in self.said()))
        await self.tick()
        self.assertEqual(self.sent(), ["один", "два"])


class StandaloneTests(Base):
    def setUp(self):
        super().setUp()
        for name, value in (("claude_active", lambda: False), ("owner_id", lambda: 7)):
            self.enterContext(patch.object(tg, name, value))
        self.pid = self.enterContext(patch.object(tg, "cli_pid", return_value=None))
        self.closed = self.enterContext(patch.object(tg, "codex_closed", return_value=True))
        self.enabled = self.enterContext(patch.object(autostart, "enabled", return_value=True))
        self.updated = self.enterContext(patch.object(autostart, "updated", return_value=False))
        self.enterContext(patch.object(server, "windows", return_value=[]))
        self.enterContext(patch.object(server, "RETRY", .01))
        connect = self.enterContext(patch.object(tg, "telegram"))
        connect.return_value.context.return_value.__aenter__.return_value = self.bot
        connect.return_value.context.return_value.__aexit__.return_value = False
        self.receiver = server.Receiver(standalone=True)
        self.receiver.born = 100
        self.enterContext(patch.object(server, "Path", return_value=Obj(stat=lambda: Obj(st_mtime=0))))

    @staticmethod
    def update(number, text):
        update = msg(text)
        update.update_id = number
        update.message.date = Obj(timestamp=lambda: 101)
        return update

    async def test_works_without_codex(self):
        self.bot.get_updates.side_effect = [[self.update(1, "привет")], [self.update(2, "/off")]]
        self.assertFalse(await self.receiver.serve(7))  # Процесс остаётся и ждёт нового окна.
        self.assertEqual(self.sent(), ["привет"])
        self.assertFalse(self.receiver.enabled(self.receiver.newest()))

    async def test_mcp_copy_still_needs_codex(self):
        with self.assertRaises(tg.WaitForCli):
            await server.Receiver().session(7)

    async def test_full_access_codex_keeps_bot_off(self):
        self.closed.return_value = False
        with self.assertRaises(tg.WaitForCli):
            await self.receiver.session(7)

    async def test_off_ends_with_new_window(self):
        self.receiver.publish("off")
        self.bot.get_updates.side_effect = [[self.update(1, "/off")]]
        await self.receiver.session(7)
        self.bot.get_updates.assert_not_awaited()
        future = str(int((time.time() + 60 + 11644473600) * 10_000_000))
        update = self.update(1, "/off")
        update.message.date = Obj(timestamp=lambda: time.time() + 90)
        self.bot.get_updates.side_effect = [[update]]
        with patch.object(server, "windows", return_value=[Obj(started=future)]):
            await self.receiver.session(7)
        self.bot.get_updates.assert_awaited_once()

    async def test_codex_opened_during_claude_task(self):
        self.bot.get_updates.side_effect = [[self.update(1, "долгая задача")], []]
        first = self.receiver.check
        async def check(chat, pid):
            await first(chat, pid)
            if self.post.called:
                self.pid.return_value = 99
        self.receiver.check = check
        with self.assertRaises(tg.WaitForCli):
            await self.receiver.session(7)
        self.assertTrue(self.receiver.carry.busy)
        self.assertTrue(self.receiver.carry.states["claude"].turn)
        await self.receiver.carry.close()

    async def test_unsuitable_codex_falls_back_to_claude(self):
        self.pid.return_value = 99
        self.bot.get_updates.side_effect = [[self.update(1, "привет")], [self.update(2, "/off")]]
        with patch.object(server.psutil, "Process", return_value=Obj(create_time=lambda: 100)), \
                patch.object(tg.Codex, "open", AsyncMock(side_effect=tg.WaitForCli())):
            await self.receiver.session(7)
        self.assertEqual(self.sent(), ["привет"])

    async def test_mcp_copy_yields_to_standalone(self):
        copy = server.Receiver()
        copy.session = AsyncMock()
        with autostart.single() as first:
            self.assertTrue(first)
            self.assertTrue(autostart.running())
            task = asyncio.create_task(copy.run())
            await asyncio.sleep(.05)
            copy.session.assert_not_awaited()
            self.assertEqual(copy.state, "standby")
        self.assertFalse(autostart.running())
        await asyncio.wait_for(task, 1)
        copy.session.assert_awaited_once()

    async def test_leaves_only_when_idle(self):
        self.updated.return_value = True
        self.receiver.panel = Obj(busy=lambda: True)
        self.assertFalse(self.receiver.leaving())
        self.receiver.panel = None
        await asyncio.wait_for(self.receiver.run(), 1)
        self.assertTrue(self.receiver.restart)
        self.updated.return_value, self.enabled.return_value = False, False
        await asyncio.wait_for(self.receiver.run(), 1)
        self.assertFalse(self.receiver.restart)


class AutostartTests(unittest.TestCase):
    def test_registry_round_trip(self):
        key = rf"Software\CodexTelegramTest{os.getpid()}"
        with patch.object(autostart, "KEY", key), patch.object(autostart, "launch") as launch:
            self.assertFalse(autostart.enabled())
            autostart.disable()
            autostart.enable()
            launch.assert_called_once()
            self.assertTrue(autostart.enabled())
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as opened:
                value = winreg.QueryValueEx(opened, autostart.NAME)[0]
            self.assertIn("--standalone", value)
            self.assertLess(len(value), 260)
            autostart.disable()
            self.assertFalse(autostart.enabled())
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)

    def test_update_is_noticed_after_install_finished(self):
        now = max(p.stat().st_mtime for p in Path(autostart.__file__).parent.glob("*.py"))
        with patch.object(autostart.time, "time", return_value=now + 60):
            self.assertTrue(autostart.updated(now - 1))
            self.assertFalse(autostart.updated(now + 1))
        with patch.object(autostart.time, "time", return_value=now + 5):
            self.assertFalse(autostart.updated(now - 1))


if __name__ == "__main__":
    unittest.main()
