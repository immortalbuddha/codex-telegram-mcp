import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, Mock, patch

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter

import agent_icons
import agents
import telegram_bridge as tg
from test_bridge import click, msg


class TopicTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(tg, "STATE", Path(tempfile.mkdtemp())))
        self.enterContext(patch.object(tg, "DESKTOP", Path(tempfile.mkdtemp())))
        agent_icons.LOST.clear()
        agent_icons.TOPIC.set(None)
        self.bot = AsyncMock()
        self.bot.id = 42
        self.bot.send_message.return_value = Obj(message_id=15)
        self.bot.get_me.return_value = Obj(has_topics_enabled=True)
        self.ids = iter(range(101, 200))
        self.bot.create_forum_topic.side_effect = lambda *_, **__: Obj(message_thread_id=next(self.ids))
        self.claude = []
        self.enterContext(patch.object(agents, "windows", side_effect=lambda: list(self.claude)))
        self.turns = {}
        self.start()

    def start(self):
        """Новое подключение приёмника. Файл с темами остаётся прежним."""
        self.rpc = tg.Codex()
        self.rpc.thread = self.rpc.cli = "main"
        self.rpc.cwd = tg.DESKTOP / "Main"
        self.rpc.call, self.rpc.write = AsyncMock(side_effect=self.answer), Mock()
        self.codex("main", "Main")
        self.chat = tg.Chat(self.bot, 7, self.rpc)
        self.chat.active = True
        self.panel = agents.Panel(self.chat, 100)

    def codex(self, tid, folder):
        self.rpc.windows[tid] = {"id": tid, "cwd": str(tg.DESKTOP / folder), "preview": "x"}

    def answer(self, method, params):
        if method == "thread/resume":
            t = self.rpc.windows[params["threadId"]]
            return {"thread": {"id": t["id"]}, "cwd": t["cwd"], "sandbox": {"type": t.get("sandbox", "workspaceWrite")}}
        return {"thread/turns/list": {"data": []}, "turn/start": {"turn": {"id": "t-" + params["threadId"]}}}.get(method, {})

    @staticmethod
    def window(sid, folder, pid):
        (tg.DESKTOP / folder).mkdir(exist_ok=True)
        return Obj(sid=sid, cwd=tg.DESKTOP / folder, pid=pid, pipe="pipe", status="idle")

    async def sync(self):
        self.panel.next_sync = 0
        await self.panel.sync_windows()

    async def write(self, text, topic=None):
        update = msg(text)
        update.message.message_thread_id = topic
        self.bot.send_message.reset_mock()
        await self.panel.update(update)

    async def press(self, data, topic=None):
        update = click(data)
        update.callback_query.message.message_thread_id = topic
        await self.panel.update(update)

    def places(self):
        return [c.kwargs.get("message_thread_id") for c in self.bot.send_message.await_args_list]

    def titles(self):
        return [c.args[1] for c in self.bot.create_forum_topic.await_args_list]

    async def test_second_codex_window_works_without_topics(self):
        self.codex("other", "Demo")
        self.codex("unsafe", "Demo")
        self.rpc.windows["unsafe"]["sandbox"] = "dangerFullAccess"
        await self.sync()
        await self.sync()
        self.assertEqual(set(self.panel.states), {"codex", "claude", "codex2"})
        self.assertEqual([c.args[1]["threadId"] for c in self.rpc.call.await_args_list if c.args[0] == "thread/resume"],
                         ["other", "unsafe"])
        await self.write("/to codex2 Задача")
        self.assertEqual(self.rpc.call.await_args.args[1]["threadId"], "other")
        self.bot.create_forum_topic.assert_not_called()
        self.panel.selected = "codex2"
        del self.rpc.windows["other"]
        await self.sync()
        self.assertEqual((set(self.panel.states), self.panel.selected), ({"codex", "claude"}, "codex"))
        self.rpc.call.assert_awaited_with("thread/unsubscribe", {"threadId": "other"})

    async def test_each_window_has_topic_and_messages_stay_in_it(self):
        self.codex("other", "Demo")
        self.claude = [self.window("s1", "Demo", 1), self.window("s2", "Demo", 2)]
        await self.write("/topics on")
        self.assertEqual(self.titles(), ["Main · Codex", "Demo · Claude", "Demo · Codex", "Demo · Claude 2"])
        self.bot.set_my_settings.assert_awaited_with(has_topics_enabled=True, allows_users_to_create_topics=False)
        topics = self.panel.topics.agents
        await self.write("Проверь", topics["codex2"])
        self.assertEqual(self.rpc.call.await_args.args[1]["threadId"], "other")
        self.assertEqual(self.panel.selected, "codex")
        self.bot.send_message.reset_mock()
        await self.panel.event({"method": "item/completed", "params": {"threadId": "other", "turnId": "t-other",
                                "item": {"type": "agentMessage", "phase": "final_answer", "text": "Готово"}}})
        self.assertEqual(self.places(), [topics["codex2"]])
        with patch.object(agents.LiveClaude, "start", AsyncMock()) as start:
            await self.write("Привет", topics["claude2"])
        start.assert_awaited_once_with("Привет")
        self.assertEqual(self.places(), [topics["claude2"]])
        self.panel.states["claude2"].start("x", 100)
        self.bot.send_message.reset_mock()
        await self.panel.event({"claude": "claude2", "turn": "x", "ok": True, "answer": "Ответ"})
        self.assertEqual(self.places(), [topics["claude2"]])
        await self.write("/status", topics["codex2"])
        self.assertIn("codex2 ·", self.bot.send_message.await_args.args[1])
        self.assertNotIn("claude ·", self.bot.send_message.await_args.args[1])
        await self.write("Общий чат")
        self.assertEqual(self.rpc.call.await_args.args[1]["threadId"], "main")

    async def test_topic_is_reused_after_restart_and_new_dialog(self):
        self.claude = [self.window("s1", "Demo", 1)]
        await self.write("/topics on")
        before = dict(self.panel.topics.agents)
        self.claude = [self.window("s1-new", "Demo", 1)]
        await self.sync()
        self.assertEqual(self.panel.topics.agents, before)
        self.claude = [self.window("s3", "Demo", 9)]
        self.start()
        await self.sync()
        self.assertEqual(self.panel.topics.agents, before)
        self.assertEqual(self.bot.create_forum_topic.await_count, 2)

    async def test_message_in_topic_of_closed_window_goes_nowhere(self):
        self.codex("other", "Demo")
        await self.write("/topics on")
        topic = self.panel.topics.agents["codex2"]
        del self.rpc.windows["other"]
        await self.sync()
        self.rpc.call.reset_mock()
        await self.write("Удали всё", topic)
        self.rpc.call.assert_not_called()
        self.assertIn("закрыто", self.bot.send_message.await_args.args[1])
        self.assertEqual(self.places(), [topic])

    async def test_delete_topic_of_open_window_only_after_confirmation(self):
        self.codex("other", "Demo")
        await self.write("/topics on")
        topic = self.panel.topics.agents["codex2"]
        await self.write("/delete", topic)
        buttons = self.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0]
        self.assertEqual([b.callback_data for b in buttons], [f"topic:delete:{topic}", "topic:keep"])
        self.assertIn("продолжит работать", self.bot.send_message.await_args.args[1])
        await self.press("topic:keep", topic)
        self.bot.delete_forum_topic.assert_not_called()
        self.bot.send_message.reset_mock()
        await self.press(f"topic:delete:{topic}", topic)
        self.bot.delete_forum_topic.assert_awaited_once_with(7, topic)
        self.assertEqual(self.places(), [None])
        self.bot.create_forum_topic.reset_mock()
        await self.sync()
        self.start()
        self.codex("other", "Demo")
        await self.sync()
        self.bot.create_forum_topic.assert_not_called()
        self.assertIn("codex2", self.panel.states)
        await self.press(f"topic:delete:{topic}")
        self.assertEqual(self.bot.delete_forum_topic.await_count, 1)
        await self.write("/topics on")
        self.assertEqual(self.titles(), ["Demo · Codex"])

    async def test_clean_and_auto_delete_touch_only_closed_topics(self):
        for number in range(3):
            self.codex(f"w{number}", f"Demo{number}")
        await self.write("/topics on")
        topics = dict(self.panel.topics.agents)
        del self.rpc.windows["w0"], self.rpc.windows["w1"]
        await self.sync()
        await self.write("/topics clean")
        self.bot.delete_forum_topic.assert_not_called()
        self.assertNotIn("Main", self.bot.send_message.await_args.args[1])
        await self.write("/topics")
        self.assertIn("Demo2 · Codex — открыто, codex4", self.bot.send_message.await_args.args[1])
        await self.write("/topics auto 7")
        self.panel.topics.row(topics["codex2"])["closed"] -= 8 * 86400
        await self.sync()
        self.bot.delete_forum_topic.assert_awaited_once_with(7, topics["codex2"])
        await self.press("topic:clean")
        self.assertEqual([c.args[1] for c in self.bot.delete_forum_topic.await_args_list], [topics["codex2"], topics["codex3"]])
        self.assertEqual({t["id"] for t in self.panel.topics.saved}, {topics["codex"], topics["codex4"]})

    async def test_topic_deleted_in_telegram_does_not_lose_answer(self):
        await self.write("/topics on")
        self.bot.send_message.reset_mock()
        async def send(*_, message_thread_id=None, **__):
            if message_thread_id:
                raise TelegramBadRequest(method=None, message="Bad Request: message thread not found")
            return Obj(message_id=1)
        self.bot.send_message.side_effect = send
        self.chat.turn = "t"
        await self.panel.event({"method": "item/completed", "params": {"threadId": "main", "turnId": "t",
                                "item": {"type": "agentMessage", "phase": "final_answer", "text": "Ответ"}}})
        self.assertIsNone(self.places()[-1])
        await self.sync()
        self.assertEqual((self.panel.topics.saved, self.panel.topics.agents), ([], {}))
        await self.sync()
        self.assertEqual(self.bot.create_forum_topic.await_count, 1)

    async def test_off_guests_and_limits(self):
        self.claude = [self.window("s1", "A", 1), self.window("s2", "B", 2)]
        self.bot.create_forum_topic.side_effect = TelegramRetryAfter(method=None, message="x", retry_after=60)
        await self.write("/topics on")
        self.assertGreater(self.panel.next_sync, time.monotonic() + 50)
        guest = msg("/id", 8, 8)
        guest.message.message_thread_id = 5
        await self.panel.update(guest)
        await asyncio.sleep(0)
        self.assertEqual(self.places()[-1], None)
        await self.write("/topics off")
        self.assertEqual(set(self.panel.states), {"codex", "claude"})
        self.bot.set_my_settings.assert_awaited_with(has_topics_enabled=False)
        self.start()
        self.bot.create_forum_topic.reset_mock()
        await self.sync()
        self.bot.create_forum_topic.assert_not_called()

    async def test_topics_unavailable_and_damaged_file(self):
        self.bot.get_me.return_value = Obj(has_topics_enabled=False)
        await self.write("/topics on")
        self.assertIn("BotFather", self.bot.send_message.await_args.args[1])
        self.assertFalse(self.panel.topics.on)
        self.panel.topics.path.write_text('{"on": true, "topics": [{}]}')
        self.start()
        self.assertFalse(self.panel.topics.on)


if __name__ == "__main__":
    unittest.main()
