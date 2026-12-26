"""Отдельный запуск бота вместе с Windows, без окна Codex."""
import msvcrt
import subprocess
import sys
import time
import winreg
from contextlib import contextmanager
from pathlib import Path

import telegram_bridge as tg

KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
NAME = "CodexTelegram"


def command():
    python = Path(sys.executable).with_name("pythonw.exe")  # Без окна консоли.
    return [str(python if python.exists() else sys.executable), "-I", "-B", "-X", "utf8",
            str(Path(__file__).resolve().with_name("telegram_mcp.py")), "--standalone"]


def enabled():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY) as key:
            return bool(winreg.QueryValueEx(key, NAME)[0])
    except FileNotFoundError:
        return False


def enable():
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, KEY) as key:
        winreg.SetValueEx(key, NAME, 0, winreg.REG_SZ, subprocess.list2cmdline(command()))
    launch()


def disable():
    """Запущенный процесс заметит это сам и завершится."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY, access=winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, NAME)
    except FileNotFoundError:
        pass


def launch():
    if running():
        return
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    options = dict(cwd=tg.STATE, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:  # Иначе процесс может закрыться вместе с Codex.
        subprocess.Popen(command(), creationflags=flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, **options)
    except PermissionError:
        subprocess.Popen(command(), creationflags=flags, **options)


def acquire(file):
    try:
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        return True
    except OSError:
        return False


def running():
    path = tg.STATE / "standalone.lock"
    if not path.exists():
        return False
    with path.open("a+b") as file:
        return not acquire(file)


@contextmanager
def single():
    """Не даёт запустить второй такой процесс."""
    with (tg.STATE / "standalone.lock").open("a+b") as file:
        for _ in range(20):  # Проверка running() занимает блокировку на мгновение.
            if acquire(file):
                yield True
                return
            time.sleep(.1)
        yield False


def updated(born):
    """Файлы программы заменили после запуска, и установка уже закончилась."""
    newest = max(path.stat().st_mtime for path in Path(__file__).resolve().parent.glob("*.py"))
    return newest > born and time.time() - newest > 30
