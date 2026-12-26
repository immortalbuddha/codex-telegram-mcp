"""Темы в личном чате владельца. У каждого окна Codex и Claude своя тема."""
import json
import secrets
import time
from pathlib import Path

from aiogram.exceptions import TelegramBadRequest

import telegram_bridge as tg
from agent_icons import LOST

COLORS = {"Codex": 7322096, "Claude": 16766590}


class Topics:
    def __init__(self, bot, owner):
        self.bot, self.owner = bot, owner
        self.path = tg.STATE / f"topics-{int(bot.id)}-{owner}.json"
        self.agents = {}  # Имя агента и номер его темы.
        self.on, self.days, self.saved, self.hidden = False, 0, [], []
        try:
            data = json.loads(self.path.read_bytes())
            rows = [{"id": int(t["id"]), "key": str(t["key"]), "engine": str(t["engine"]), "cwd": str(t["cwd"]),
                     "title": str(t["title"]), "closed": float(t["closed"])} for t in data["topics"]]
            hidden, days = [str(key) for key in data["hidden"]], int(data["days"])
            self.on, self.days, self.saved, self.hidden = data["on"] is True, days, rows, hidden
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def save(self):
        stage = self.path.with_suffix("." + secrets.token_hex(6) + ".tmp")
        with stage.open("x", encoding="utf-8") as file:
            json.dump({"on": self.on, "days": self.days, "topics": self.saved, "hidden": self.hidden[-100:]},
                      file, ensure_ascii=False)
        stage.replace(self.path)

    def name(self, topic):
        return next((name for name, tid in self.agents.items() if tid == topic), None)

    def row(self, topic):
        return next((t for t in self.saved if t["id"] == topic), None)

    async def open(self, name, engine, cwd, key):
        """Находит тему агента или создаёт новую. key отличает диалоги в одной папке."""
        if key in self.hidden:  # Владелец удалил тему этого диалога.
            return
        cwd, used = str(cwd), set(self.agents.values()) - {self.agents.get(name)}
        free = [t for t in self.saved if t["id"] not in used and t["engine"] == engine]
        row = next((t for t in free if t["key"] == key), None)
        if row is None and name in self.agents:  # В том же окне начали новый диалог.
            row = next((t for t in free if t["id"] == self.agents[name]), None)
        if row is None:  # Окно в этой папке уже закрывали. Продолжаем в его теме.
            row = next((t for t in reversed(free) if t["cwd"] == cwd), None)
        if row is None:
            base = title = f"{Path(cwd).name[:100]} · {engine}"
            number = 1
            while any(t["title"] == title for t in self.saved):
                number += 1
                title = f"{base} {number}"
            topic = await self.bot.create_forum_topic(self.owner, title, icon_color=COLORS[engine])
            row = {"id": topic.message_thread_id, "engine": engine, "title": title}
            self.saved.append(row)
        if (row.get("key"), row.get("cwd"), row.get("closed")) != (key, cwd, 0):
            row.update(key=key, cwd=cwd, closed=0)
            self.save()
        self.agents[name] = row["id"]

    def close(self, name):
        self.agents.pop(name, None)

    def closed(self):
        return [t for t in self.saved if t["id"] not in self.agents.values()]

    async def tidy(self):
        """Отмечает время закрытия, забывает темы, удалённые в Telegram, и удаляет давно закрытые."""
        for topic in [t["id"] for t in self.saved if t["id"] in LOST]:
            self.drop(topic)
        now = time.time()
        for row in self.closed():
            if not row["closed"]:
                row["closed"] = now
                self.save()
            elif self.days and now - row["closed"] > self.days * 86400:
                await self.delete(row["id"])

    def drop(self, topic):
        row, name = self.row(topic), self.name(topic)
        if name:  # Окно ещё открыто. Без этой отметки тема сразу появилась бы снова.
            self.hidden.append(row["key"])
            self.close(name)
        self.saved.remove(row)
        LOST.discard(topic)
        self.save()

    async def delete(self, topic):
        if not self.row(topic):
            return False
        try:
            await self.bot.delete_forum_topic(self.owner, topic)
        except TelegramBadRequest as exc:
            if not any(word in str(exc).lower() for word in ("not found", "topic_id_invalid", "topic_deleted")):
                raise
        self.drop(topic)
        return True

    async def clean(self):
        old = [t["id"] for t in self.closed()]
        for topic in old:
            await self.delete(topic)
        return len(old)

    async def enable(self):
        await self.bot.set_my_settings(has_topics_enabled=True, allows_users_to_create_topics=False)
        if not (await self.bot.get_me()).has_topics_enabled:
            return False
        self.on = True
        self.hidden.clear()
        self.save()
        return True

    async def disable(self):
        self.on = False
        self.agents.clear()
        self.save()
        await self.bot.set_my_settings(has_topics_enabled=False)
