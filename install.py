"""Установка Telegram MCP для Codex CLI на Windows."""
import asyncio
import getpass
import json
import logging
import re
import secrets
import subprocess
import sys
import tomllib
from datetime import datetime
from pathlib import Path

MODULES = ("agent_icons.py", "markdown_text.py", "topics.py", "telegram_bridge.py", "claude_live.py", "autostart.py",
           "guest_access.py", "agents.py", "telegram_mcp.py")
FOLDERS = """# Папки, в которых бот работает с Codex и Claude. Рабочий стол разрешён всегда.
# Папку, где ты открыл окно Codex или Claude, бот добавляет сюда сам.
"""


async def pair(bot):
    from telegram_bridge import forwarded, private_message
    me = await bot.get_me()
    command = f"/start {10_000_000 + secrets.randbelow(90_000_000)}"
    print(f"Открой @{me.username} в Telegram и отправь ему в личку в течение трёх минут")
    print(command, flush=True)
    offset = None
    async with asyncio.timeout(180):
        while True:
            updates = await bot.get_updates(offset=offset, timeout=5, request_timeout=15, allowed_updates=[])
            for update in updates:
                offset = update.update_id + 1
                msg = private_message(update)
                if msg and not update.callback_query and not forwarded(msg) and msg.text == command:
                    return msg.chat.id


async def setup_bot(*, window=False):
    import win32crypt
    import telegram_bridge as tg
    from aiogram.exceptions import TelegramConflictError

    token = (input() if window else getpass.getpass("Вставь токен нового бота от @BotFather и нажми Enter. Ввод скрыт. ")).strip()
    try:
        async with tg.telegram(token).context() as bot:
            owner = await pair(bot)
    except TelegramConflictError:
        raise SystemExit("Этот бот уже подключён к другому приложению. Создай отдельного бота.")
    except tg.ProxyError as exc:
        raise SystemExit(str(exc))
    except TimeoutError:
        raise SystemExit("Время ожидания истекло. Запусти install.cmd ещё раз.")
    except Exception:
        raise SystemExit("Не удалось подключиться к боту. Проверь токен и доступ к Telegram.")
    payload = json.dumps([owner, token]).encode("utf-8")
    encrypted = win32crypt.CryptProtectData(payload, None, None, None, None, 1)
    with (tg.STATE / "bot.dat").open("xb") as file:
        file.write(encrypted)
    print("Твой аккаунт Telegram привязан к боту.")


def startup_config(data, bridge):
    text = data.decode("utf-8")
    config = tomllib.loads(text)
    server = config["mcp_servers"]["telegram"]
    if not server.get("enabled", True) or "--mcp" not in server.get("args", []) or not any(
            Path(arg) == bridge for arg in server["args"]):
        raise ValueError("Проверь путь к Telegram MCP в config.toml.")
    flag = "mcp_lazy_stdio_startup"
    if config["features"].get(flag) is False:
        return data
    newline = "\r\n" if "\r\n" in text else "\n"
    if flag in config["features"]:
        text = re.sub(r"(?m)^([ \t]*mcp_lazy_stdio_startup[ \t]*=[ \t]*)true\b", r"\g<1>false", text)
    else:
        text = text.replace("[features]" + newline, f"[features]{newline}{flag} = false{newline}", 1)
    config["features"][flag] = False
    if tomllib.loads(text) != config:
        raise ValueError("Не удалось изменить настройку автозапуска.")
    return text.encode("utf-8")


def server_config(data: bytes, root: Path, python=None) -> bytes:
    text = data.decode("utf-8-sig")
    config = tomllib.loads(text)
    newline = "\r\n" if "\r\n" in text else "\n"
    if "features" not in config:
        text += newline + "[features]" + newline
    target = root / "telegram_mcp.py"
    original = root / "telegram_bridge.py"
    server = config.get("mcp_servers", {}).get("telegram")
    if server is None:
        args = json.dumps([str(target), "--mcp"], ensure_ascii=False)
        text += f"{newline}[mcp_servers.telegram]{newline}args = {args}{newline}"
        old = target
    else:
        old = target if any(Path(a) == target for a in server.get("args", [])) else original
    text = startup_config(text.encode("utf-8"), old).decode("utf-8")
    config = tomllib.loads(text)
    server = config["mcp_servers"]["telegram"]
    server["command"] = str(python or root / "venv-mcp/Scripts/python.exe")
    server["args"] = ["-I", "-B", "-u", "-X", "utf8", str(target), "--mcp"]
    server["startup_timeout_sec"] = 30
    prefix, section = text.split("[mcp_servers.telegram]", 1)
    end = re.search(r"(?m)^\s*\[", section)
    body, rest = (section[:end.start()], section[end.start():]) if end else (section, "")
    for key in ("command", "args", "startup_timeout_sec"):
        line = f"{key} = {json.dumps(server[key], ensure_ascii=False)}"
        body, count = re.subn(rf"(?m)^[ \t]*{key}[ \t]*=[^\r\n]*", lambda _: line, body)
        if not count:
            body = body.rstrip("\r\n") + newline + line + newline
    updated = prefix + "[mcp_servers.telegram]" + body + rest
    if tomllib.loads(updated) != config:
        raise ValueError("Проверь раздел Telegram MCP в config.toml.")
    return updated.encode("utf-8")


def connect_claude(home: Path, python: Path, script: Path) -> None:
    """Добавляет в Claude Code инструмент отправки. Без Claude или при сбое остальная установка продолжается."""
    exe = next((p for p in (home / "AppData/Roaming/npm/node_modules/@anthropic-ai/claude-code/bin/claude.exe",
                            home / ".local/bin/claude.exe") if p.is_file()), None)
    if not exe:
        return
    args = ["-I", "-B", "-u", "-X", "utf8", str(script), "--send"]
    try:
        config = home / ".claude.json"
        data = json.loads(config.read_text(encoding="utf-8")) if config.exists() else {}
        server = data.get("mcpServers", {}).get("telegram_bot")
        if server and server.get("command") == str(python) and server.get("args") == args:
            return
        if server:
            if str(script) not in server.get("args", []):
                print("В Claude Code уже есть другой сервер telegram_bot. Оставил его без изменений.")
                return
            subprocess.run([exe, "mcp", "remove", "--scope", "user", "telegram_bot"],
                           stdout=subprocess.DEVNULL, check=True, timeout=60)
        subprocess.run([exe, "mcp", "add", "--scope", "user", "telegram_bot", "--", str(python), *args],
                       stdout=subprocess.DEVNULL, check=True, timeout=60)
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        print("Не удалось добавить отправку в Claude Code. Остальное установлено.")
    else:
        print("Claude Code теперь может писать в Telegram. Переоткрой его окна.")


def install(home: Path, *, bundled=False) -> None:
    root = home / ".codex/telegram"
    config = root.parent / "config.toml"
    source = Path(__file__).resolve().parent
    previous = config.read_bytes() if config.exists() else None
    updated = server_config(previous or b"", root, sys.executable if bundled else None)
    root.mkdir(parents=True, exist_ok=True)
    legacy = home / ".claude/channels/telegram"
    existing = (any((root / name).is_file() for name in ("telegram_mcp.py", "telegram_bridge.py"))
                and (legacy / "access.json").is_file() and (legacy / ".env").is_file())
    modules = []
    for name in MODULES:
        path = root / name
        modules.append((path, path.read_bytes() if path.exists() else None, (source / name).read_bytes()))
    python = Path(sys.executable) if bundled else root / "venv-mcp/Scripts/python.exe"
    if not bundled:
        if not python.exists():
            subprocess.run([sys.executable, "-I", "-m", "venv", root / "venv-mcp"], check=True)
        print("Проверяю зависимости Python. Для первой установки нужен интернет.", flush=True)
        subprocess.run([python, "-I", "-m", "pip", "--disable-pip-version-check", "install", "-q",
                        "--only-binary=:all:", "-r", source / "requirements.txt"], check=True)
    subprocess.run([python, "-I", "-B", "-X", "utf8", source / "telegram_mcp.py", "--help"],
                   stdout=subprocess.DEVNULL, check=True, timeout=30)
    if not existing and not (root / "bot.dat").exists():
        if bundled:
            asyncio.run(setup_bot(window=True))
        else:
            subprocess.run([python, "-I", "-B", "-X", "utf8", source / "install.py", "--pair"], check=True)
        if not (root / "bot.dat").exists():
            raise RuntimeError("Не удалось привязать бота.")
    if not (root / "folders.txt").exists():
        (root / "folders.txt").write_text(FOLDERS, encoding="utf-8")
    for path, old, new in [*modules, (config, previous, updated)]:
        if old == new:
            continue
        if old is not None:
            backup = path.with_suffix(".before-agents" + path.suffix)
            if backup.exists() and backup.read_bytes() != old:
                backup = path.with_suffix(datetime.now().strftime(".before-agents-%Y%m%d-%H%M%S") + path.suffix)
            if not backup.exists():
                with backup.open("xb") as file:
                    file.write(old)
        if (path.read_bytes() if path.exists() else None) != old:
            raise RuntimeError("Файл изменился во время установки.")
        stage = path.with_suffix(path.suffix + ".mcp-stage")
        stage.write_bytes(new)
        stage.replace(path)
        if path.read_bytes() != new:
            raise OSError("Не удалось проверить обновление.")
    connect_claude(home, python, root / "telegram_mcp.py")


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    if "--pair" in sys.argv or "--bundled" in sys.argv:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        if "--pair" in sys.argv:
            asyncio.run(setup_bot())
        else:
            install(Path.home(), bundled="--bundled" in sys.argv)
    except subprocess.CalledProcessError:
        raise SystemExit("Установка прервалась. Проверь сообщение выше и снова запусти install.cmd.")
    except Exception as exc:
        raise SystemExit(f"Установка не завершена ({type(exc).__name__}). Проверь доступ к .codex и раздел telegram в config.toml.")
    if "--pair" not in sys.argv:
        print("Telegram MCP установлен. Переоткрой Codex CLI в папке проекта и отправь боту /status.")
