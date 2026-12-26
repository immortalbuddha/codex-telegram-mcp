"""Личные задачи доверенных гостей. Владелец управляет доступом из своего чата."""
import asyncio
import json
import re
import secrets
from dataclasses import dataclass
from pathlib import Path

from aiogram.exceptions import TelegramAPIError

import telegram_bridge as tg
from agent_icons import TRANSIENT

OUTBOX = 20  # Больше неотправленных сообщений одному человеку не копим.


@dataclass
class Dialog:
    thread: str
    turn: str | None = None
    answered: bool = False


class Guests:
    def __init__(self, main):
        self.owner, self.bot, self.rpc = main.owner, main.bot, main.codex
        self.dialogs: dict[int, Dialog] = {}
        self.outbox: dict[int, list[str]] = {}
        self.senders: dict[int, asyncio.Task] = {}
        self.path = tg.STATE / f"guests-{int(self.bot.id)}-{self.owner}.json"
        try:
            ids = json.loads(self.path.read_bytes())
            if not isinstance(ids, list) or not all(type(uid) is int and uid > 0 for uid in ids):
                raise ValueError()
            self.allowed = set(ids) - {self.owner}
        except FileNotFoundError:
            self.allowed = set()
        except (ValueError, OSError):
            self.allowed = None

    async def manage(self, command, arg):
        if command == "/id":
            return f"Твой Telegram ID {self.owner}."
        if self.allowed is None:
            return "Не удалось прочитать список гостей. Доступ закрыт. Проверь файл guests на ПК."
        if command == "/access":
            lines = [f"{uid} · " + ("работает" if uid in self.dialogs and self.dialogs[uid].turn else "свободен")
                     for uid in sorted(self.allowed)]
            return "\n".join(lines or ["Гостей пока нет."]) + (
                "\nПопроси друга написать боту /id. Выдать доступ можно командой /grant ID, "
                "отозвать через /revoke ID. Гостевые задачи запускаются сразу на твоём ПК. "
                "Давай доступ только тем, кому доверяешь.")
        if not re.fullmatch(r"[1-9][0-9]{0,15}", arg) or int(arg) >= 2**52 or int(arg) == self.owner:
            return f"Напиши {command} и числовой Telegram ID друга. Его покажет команда /id."
        uid = int(arg)
        grant = command == "/grant"
        if grant == (uid in self.allowed):
            return f"У {uid} уже есть доступ." if grant else f"У {uid} нет доступа."
        updated = self.allowed | {uid} if grant else self.allowed - {uid}
        try:
            stage = self.path.with_suffix("." + secrets.token_hex(6) + ".tmp")
            with stage.open("x", encoding="ascii") as f:
                json.dump(sorted(updated), f)
            stage.replace(self.path)
        except OSError:
            return "Не удалось сохранить список гостей. Доступ остался прежним."
        self.allowed = updated
        if grant:
            return f"Доступ для {uid} открыт. Друг может написать задачу боту в личку. Отозвать доступ /revoke {uid}."
        stopped = await self.disconnect(uid)
        return f"Доступ для {uid} закрыт." + ("" if stopped else " Проверь на ПК, остановилась ли задача.")

    async def disconnect(self, uid):
        self.outbox.pop(uid, None)
        if sender := self.senders.pop(uid, None):
            sender.cancel()
        dialog = self.dialogs.pop(uid, None)
        if not dialog:
            return True
        try:
            async with asyncio.timeout(5):
                if dialog.turn:
                    await self.rpc.call("turn/interrupt", {"threadId": dialog.thread, "turnId": dialog.turn})
                await self.rpc.call("thread/unsubscribe", {"threadId": dialog.thread})
        except (OSError, RuntimeError, TimeoutError):
            return False
        return True

    async def close(self):
        senders = list(self.senders.values())
        if senders:
            await asyncio.wait(senders, timeout=5)
        await asyncio.gather(*(self.disconnect(uid) for uid in {*self.dialogs, *self.senders}))
        await asyncio.gather(*senders, return_exceptions=True)

    async def say(self, uid, text):
        # Отправка идёт отдельно. Лимит Telegram в чате гостя не должен задерживать владельца и других гостей.
        box = self.outbox.setdefault(uid, [])
        if len(box) < OUTBOX:
            box.append(text)
        if uid not in self.senders:
            self.senders[uid] = asyncio.create_task(self.send(uid))

    async def send(self, uid):
        try:
            while box := self.outbox.get(uid):
                try:
                    await tg.deliver(self.bot, uid, box.pop(0), claude=False)
                except (*TRANSIENT, TelegramAPIError, TimeoutError):
                    # Блокировка бота гостем не должна оборвать работу владельца.
                    pass
        finally:
            if self.senders.get(uid) is asyncio.current_task():
                del self.senders[uid]
                self.outbox.pop(uid, None)

    async def start(self, cwd):
        config = (await self.rpc.call("config/read", {"cwd": str(cwd)}))["config"]
        servers = set(config.get("mcp_servers") or {}) | {"telegram"}
        options = {f"mcp_servers.{name}.enabled": False for name in servers}
        for feature in ("apps", "plugins", "computer_use", "browser_use", "memories", "multi_agent"):
            options[f"features.{feature}"] = False
        options.update({"sandbox_workspace_write.network_access": False,
                        "sandbox_workspace_write.writable_roots": [],
                        "sandbox_workspace_write.exclude_tmpdir_env_var": True,
                        "sandbox_workspace_write.exclude_slash_tmp": True})
        result = await self.rpc.call("thread/start", {
            "cwd": str(cwd), "approvalPolicy": "never", "sandbox": "workspace-write",
            "ephemeral": True, "config": options,
            "developerInstructions": "Это задача гостя Telegram. Отвечай по-русски. Работай только в своей "
            "рабочей папке. Не обращайся к другим проектам, личным файлам, секретам, настройкам, "
            "другим агентам или чатам. Не меняй права. Гость получит итоговый текст автоматически.",
        })
        policy = result["sandbox"]
        thread = result["thread"]["id"]
        if (not thread or thread in (self.rpc.thread, self.rpc.cli)
                or any(d.thread == thread for d in self.dialogs.values())
                or result["approvalPolicy"] != "never" or Path(result["cwd"]).resolve() != cwd
                or policy["type"] not in ("workspaceWrite", "readOnly") or policy.get("networkAccess")
                or any(Path(p).resolve() != cwd for p in policy.get("writableRoots", []))):
            raise RuntimeError("Неподходящий режим гостя")
        return Dialog(thread)

    async def message(self, msg):
        if tg.forwarded(msg):
            return
        uid, text = msg.chat.id, (msg.text or "").strip()
        if text == "/id" or (text == "/start" and uid not in (self.allowed or ())):
            return await self.say(uid, f"Твой Telegram ID {uid}. Передай его владельцу бота для доступа.")
        if uid not in (self.allowed or ()):
            return
        dialog = self.dialogs.get(uid)
        busy = dialog and dialog.turn
        if text == "/status":
            return await self.say(uid, "Выполняю твою задачу." if busy else "Можешь прислать задачу.")
        if text == "/stop" and not busy:
            return await self.say(uid, "Сейчас нет активной задачи.")
        if not text or (text.startswith("/") and text != "/stop"):
            return await self.say(uid, "Пришли задачу текстом. /status покажет её состояние, /stop прервёт работу. "
                                  "Задачи выполняются на компьютере владельца. Не присылай секреты.")
        try:
            if text == "/stop":
                await self.rpc.call("turn/interrupt", {"threadId": dialog.thread, "turnId": dialog.turn})
                return
            if busy:
                return await self.say(uid, "Дождись ответа или отправь /stop.")
            cwd = tg.DESKTOP.resolve() / "CodexGuests" / str(uid)
            if cwd.resolve() != cwd:
                raise ValueError()
            cwd.mkdir(parents=True, exist_ok=True)
            if cwd.resolve() != cwd:
                raise ValueError()
            if not dialog:
                dialog = self.dialogs[uid] = await self.start(cwd)
            result = await self.rpc.call("turn/start", {"threadId": dialog.thread,
                                          "input": [{"type": "text", "text": text}]})
            dialog.turn, dialog.answered = result["turn"]["id"], False
            await self.say(uid, "Принял задачу. Ответ пришлю сюда.")
        except (RuntimeError, ValueError, OSError, KeyError, TimeoutError):
            await self.say(uid, "Не удалось выполнить команду. Попроси владельца проверить Codex на ПК.")

    async def event(self, data):
        p = data.get("params") or {}
        for uid, dialog in self.dialogs.items():
            if p.get("threadId") != dialog.thread:
                continue
            method = data["method"]
            if "id" in data:
                reply = {"error": {"code": -32601, "message": "Unsupported guest request"}}
                if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
                    reply = {"result": {"decision": "decline"}}
                elif method == "item/permissions/requestApproval":
                    reply = {"result": {"permissions": {}, "scope": "turn"}}
                self.rpc.write({"id": data["id"], **reply})
            elif dialog.turn and method == "item/completed" and p.get("turnId") == dialog.turn:
                item = p["item"]
                if item["type"] == "agentMessage" and item.get("phase") == "final_answer" and item.get("text"):
                    dialog.answered = True
                    await self.say(uid, item["text"])
            elif dialog.turn and method == "turn/completed" and p["turn"]["id"] == dialog.turn:
                dialog.turn = None
                status = p["turn"]["status"]
                if not dialog.answered:
                    await self.say(uid, {"interrupted": "Задача остановлена.", "completed": "Задача завершена."}
                                   .get(status, "Codex не закончил задачу."))
            return True
        return False
