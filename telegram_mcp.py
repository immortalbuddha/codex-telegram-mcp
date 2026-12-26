"""Telegram MCP for the local Codex CLI on Windows."""
import argparse
import asyncio
import logging
import msvcrt
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Annotated, Any

import anyio
import psutil
from aiogram.exceptions import TelegramBadRequest, TelegramConflictError, TelegramNetworkError, TelegramRetryAfter, TelegramUnauthorizedError
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))  # python -I
import telegram_bridge as tg
from agent_icons import TRANSIENT
from agents import Panel

RETRY = 2
HINTS = {
    "inspect": "Проверка без доступа к Telegram.",
    "starting": "Запускаю приём сообщений.",
    "standby": "Другая копия держит блокировку. Жду её освобождения.",
    "claude": "Бот занят Claude. Подключусь, когда он освободится.",
    "waiting_cli": "Открой окно Codex CLI в папке проекта. Папка пользователя целиком и корень диска не подходят.",
    "connecting": "Подключаюсь к открытому диалогу Codex.",
    "polling": "Ожидаю ответ Telegram.",
    "conflict": "Останови другой приёмник этого бота или проверь вебхук.",
    "auth": "Проверь привязку бота на ПК. В старой установке проверь владельца в allowlist Claude.",
    "proxy": "Проверь адрес прокси в .codex\\telegram\\proxy.txt.",
    "network": "Telegram не отвечает. Повторю подключение.",
    "limited": "Telegram временно ограничил запросы. Жду разрешённого времени.",
    "retry": "Соединение прервалось. Подключусь снова.",
    "off": "Приём выключен командой /off. Для подключения заново открой Codex CLI.",
}


class Health(BaseModel):
    state: str
    ready: bool
    last_poll_seconds: int | None
    detail: str


class Receiver:
    def __init__(self) -> None:
        self.state = "starting"
        self.last_poll: float | None = None
        self.offset: int | None = None
        self.subscribed: tuple[int, str] | None = None
        self.marker = tg.STATE / "receiver.status"
        self.clean_at = 0.0

    def publish(self, state: str) -> None:
        # Only the lock holder writes. No message contents, user IDs or credentials.
        value = f"{state} {self.offset or 0}"
        if self.marker.exists() and self.marker.read_text("ascii") == value:
            self.marker.touch()
        else:
            self.marker.write_text(value, "ascii")

    def enabled(self, launched: float) -> bool:
        if not self.marker.exists():
            return True
        state, _, value = self.marker.read_text("ascii").partition(" ")
        stamp = self.marker.stat().st_mtime
        if value.isdecimal() and time.time() - stamp < 86400:
            self.offset = int(value) or None
        return state != "off" or launched > stamp

    def status(self) -> Health:
        age = None if self.last_poll is None else int(time.monotonic() - self.last_poll)
        ready = self.state == "polling" and age is not None and age <= 20
        if self.state == "standby" and self.marker.exists():
            age = max(0, int(time.time() - self.marker.stat().st_mtime))
            ready = age <= 20 and self.marker.read_text("ascii").startswith("polling ")
            if not ready:
                age = None
        return Health(state=self.state, ready=ready, last_poll_seconds=age,
                      detail="Telegram отвечает. Панель агентов открывается командой /status." if ready else HINTS[self.state])

    async def run(self) -> None:
        while True:
            delay = RETRY
            try:
                if tg.claude_active():
                    self.state = "claude"
                else:
                    owner = tg.owner_id()
                    with (tg.STATE / "listener.lock").open("a+b") as lock:
                        try:
                            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                        except OSError:
                            self.state = "standby"
                        else:
                            self.last_poll = None
                            await self.session(owner)
                            self.state = "off"
                            return
            except tg.WaitForCli:
                self.state = "waiting_cli"
            except TelegramConflictError:
                self.state, delay = "conflict", 30
            except TelegramRetryAfter as exc:
                self.state, delay = "limited", exc.retry_after
            except TelegramNetworkError:
                self.state, delay = "network", 5
            except tg.ProxyError:
                self.state, delay = "proxy", 10
            except (TelegramUnauthorizedError, FileNotFoundError, ValueError, KeyError):
                self.state, delay = "auth", 10
            except Exception as exc:
                # Never print exception details: Telegram errors can contain the bot URL.
                self.state = "retry"
                print("Receiver:", type(exc).__name__, file=sys.stderr, flush=True)
            await asyncio.sleep(delay)

    async def session(self, owner: int) -> None:
        pid = tg.cli_pid()
        if pid is None:
            raise tg.WaitForCli()
        launched = psutil.Process(pid).create_time()
        if not self.enabled(launched):
            return
        self.state = "connecting"
        started = max(int(launched), int(Path(__file__).stat().st_mtime))
        codex = tg.Codex()
        try:
            async with asyncio.timeout(20):
                await codex.open()
            async with tg.telegram().context() as bot:
                chat = tg.Chat(bot, owner, codex)
                async with asyncio.timeout(20):
                    await chat.attach()
                await self.receive(chat, pid, started, launched)
        finally:
            await codex.close()

    async def check(self, chat: tg.Chat, pid: int) -> None:
        if tg.claude_active() or tg.owner_id() != chat.owner or tg.cli_pid() != pid:
            raise tg.WaitForCli()
        async with asyncio.timeout(10):
            if await chat.codex.current_cli() != chat.codex.cli:
                raise tg.WaitForCli()
            if chat.codex.first_pending and chat.codex.cli_started:
                await chat.subscribe_first()

    async def receive(self, chat: tg.Chat, pid: int, started: int, launched: float | None = None) -> None:
        panel = Panel(chat, launched or started)
        try:
            while True:
                try:
                    return await self.poll(panel, pid, started)
                except TRANSIENT as exc:
                    self.state = "limited" if isinstance(exc, TelegramRetryAfter) else "network"
                    await asyncio.sleep(getattr(exc, "retry_after", 5))
        finally:
            await panel.close()

    async def poll(self, panel: Panel, pid: int, started: int) -> None:
        # Only one request at a time. Do not acknowledge a batch before handling it.
        chat = panel.main
        self.state = "polling"
        channel = (pid, chat.codex.cli)
        while True:
            await self.check(chat, pid)
            await panel.sync_windows()
            if time.monotonic() >= self.clean_at:
                tg.clean_inbox()
                self.clean_at = time.monotonic() + 86400
            pending = asyncio.create_task(chat.bot.get_updates(
                offset=self.offset, timeout=3, request_timeout=12, allowed_updates=[]))
            try:
                while not pending.done():
                    panel.expire_buttons()
                    await panel.refresh()
                    try:
                        event = await asyncio.wait_for(chat.codex.events.get(), .5)
                    except TimeoutError:
                        continue
                    if event is None:
                        raise ConnectionError()
                    await panel.event(event, notify=self.subscribed == channel)
                updates = await pending
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            await self.check(chat, pid)
            self.last_poll = time.monotonic()
            self.publish("polling")
            previous = self.offset
            for update in updates:
                message = tg.private_message(update)
                callback = update.callback_query
                # A button press has no time of its own, and an inaccessible message has date=0.
                if message and not callback and message.date.timestamp() < started:
                    continue
                if message:
                    if message.chat.id == chat.owner and self.subscribed != channel:
                        if callback:
                            with suppress(TelegramBadRequest):
                                await chat.bot.answer_callback_query(
                                    callback.id, text="Панель устарела. Отправь /status.")
                            self.offset = update.update_id + 1
                            continue
                        if not chat.codex.first_pending and chat.codex.thread == chat.codex.cli:
                            chat.turn = await chat.codex.resume_cli(chat.codex.cli)
                        panel.sync_main()
                        self.subscribed = channel
                    await self.check(chat, pid)
                    # A turn may have started before its notification failed. Never replay a command.
                    self.offset = update.update_id + 1
                    self.publish("polling")
                    try:
                        if not await panel.update(update):
                            self.publish("off")
                            return
                    except ValueError:
                        await chat.say("Не удалось получить вложение. Проверь, что оно не больше 20 МБ, и отправь ещё раз.")
                    except (RuntimeError, ConnectionError, TelegramBadRequest):
                        await panel.say("Команда не прошла. Проверь состояние агентов через /status.")
                self.offset = update.update_id + 1
                self.publish("polling")
            if updates and previous == self.offset:
                # Keep the pre-installation backlog intact until a fresh message arrives.
                if len(updates) == 100:
                    self.offset = updates[-1].update_id + 1
                else:
                    await asyncio.sleep(RETRY)


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Send(Arguments):
    text: str = Field("", max_length=40000, description="Текст сообщения, например «Отчёт готов».")
    files: list[Annotated[str, Field(min_length=1, max_length=1024)]] = Field(
        default_factory=list, max_length=5, description="Файлы из разрешённых папок. Полный путь или путь от рабочего стола, например Reports/result.pdf.")

    @model_validator(mode="after")
    def not_empty(self) -> "Send":
        if not self.text.strip() and not self.files:
            raise ValueError("Нужен текст или файл.")
        return self


class Message(Arguments):
    message_id: int = Field(gt=0, description="Номер сообщения в личном чате, например 125.")


class Edit(Message):
    text: str = Field(min_length=1, max_length=4096, description="Новый текст целиком, например «Отчёт обновлён».")


class React(Message):
    emoji: str = Field(min_length=1, max_length=32, description="Одна реакция Telegram, например 👍.")


class Receipt(BaseModel):
    message_ids: list[int]


MODELS = {"status": Arguments, "send": Send, "edit": Edit, "react": React}
DESCRIPTIONS = {
    "status": "Проверить приём сообщений без отправки. Возвращает состояние, готовность и возраст последнего опроса в секундах.",
    "send": "Только по явной просьбе отправить текст или до пяти файлов владельцу. Возвращает номера сообщений.",
    "edit": "Только по явной просьбе заменить текст сообщения бота в чате владельца. Возвращает номер сообщения.",
    "react": "Только по явной просьбе поставить реакцию в чате владельца. Возвращает номер сообщения.",
}
receiver = Receiver()


@asynccontextmanager
async def lifespan(_: Server) -> AsyncIterator[None]:
    task = None if receiver.state == "inspect" else asyncio.create_task(receiver.run())
    try:
        yield
    finally:
        if task:
            with anyio.CancelScope(shield=True):
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


app = Server("telegram_mcp", version="2.4.1", lifespan=lifespan)


@app.list_tools()
async def list_tools() -> list[types.Tool]:
    return [types.Tool(name=name, description=DESCRIPTIONS[name], inputSchema=model.model_json_schema(),
                       outputSchema=(Health if name == "status" else Receipt).model_json_schema(),
                       annotations=types.ToolAnnotations(readOnlyHint=name == "status", destructiveHint=name == "edit",
                                                         idempotentHint=name != "send", openWorldHint=name != "status"))
            for name, model in MODELS.items()]


def result(text: str, data: BaseModel | None = None) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)],
                                structuredContent=data.model_dump() if data else None, isError=data is None)


@app.call_tool(validate_input=False)
async def invoke(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
    # Validate here so the SDK never echoes invalid input or private paths.
    if name not in MODELS:
        return result("Неизвестный инструмент. Проверь tools/list.")
    try:
        args = MODELS[name].model_validate(arguments)
    except ValidationError:
        return result("Проверь параметры. Для send укажи текст или от одного до пяти файлов." if name == "send"
                      else "Проверь обязательные поля и типы параметров в tools/list.")
    if name == "status":
        health = receiver.status()
        return result(health.detail, health)
    if receiver.state == "inspect":
        return result("В режиме проверки отправка отключена.")
    try:
        async with tg.telegram().context() as bot:
            ids = await tg.mcp_call(bot, {"name": name, "arguments": args.model_dump()})
        return result("Номера сообщений " + ", ".join(map(str, ids)), Receipt(message_ids=ids))
    except TelegramRetryAfter as exc:
        return result(f"Повтори через {exc.retry_after} с.")
    except TelegramNetworkError:
        return result("Нет ответа от Telegram. Проверь чат перед повторной отправкой.")
    except (OSError, ValueError, KeyError):
        return result("Проверь длину текста, настройки владельца, путь, формат и размер файла. Файл должен лежать в разрешённой папке.")
    except Exception:
        return result("Telegram не подтвердил операцию. Проверь доступ к боту и номер сообщения.")


async def main() -> None:
    async with stdio_server() as (reader, writer):
        await app.run(reader, writer, app.create_initialization_options())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--mcp", action="store_true", help="Run the Telegram receiver and MCP tools.")
    mode.add_argument("--inspect", action="store_true", help="Offline MCP tool inspection, no Telegram access.")
    if parser.parse_args().inspect:
        receiver.state = "inspect"
    logging.disable(logging.CRITICAL)
    asyncio.run(main())
