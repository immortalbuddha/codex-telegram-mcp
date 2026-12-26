"""Сборка автономного установщика на Windows x64."""
import hashlib
import os
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path


VERSION = "3.15.3"
SHA256 = "7a81e95e5d28752c0a22b3eb6511738ce22749c78d58785bcd41678477b1be50"
FILES = ("install.py", "agent_icons.py", "markdown_text.py", "topics.py", "agents.py", "guest_access.py", "telegram_mcp.py",
         "telegram_bridge.py", "claude_live.py", "autostart.py")


def prepare(build):
    root = build / "runtime"
    package = build / "python.zip"
    urllib.request.urlretrieve(f"https://www.python.org/ftp/python/{VERSION}/python-{VERSION}-embed-amd64.zip", package)
    if hashlib.sha256(package.read_bytes()).hexdigest() != SHA256:
        raise ValueError("Не совпала контрольная сумма Python.")
    with zipfile.ZipFile(package) as z:
        z.extractall(root)
    (root / "python315._pth").write_text("python315.zip\n.\nLib\\site-packages\nimport site\n", "ascii")
    subprocess.run([sys.executable, "-I", "-m", "pip", "--isolated", "install", "--no-compile",
                    "--python-version", "3.15", "--platform", "win_amd64", "--implementation", "cp",
                    "--only-binary=:all:", "--ignore-installed", "--target", root / "Lib/site-packages",
                    "-r", "requirements.txt"], check=True)


def compile_setup(build, output):
    root = build / "runtime"
    archive = build / "payload.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(root)
            if not path.is_file() or any(p in {"bin", "__pycache__", "tests", "test", "demos"} for p in rel.parts):
                continue
            if path.suffix.lower() in (".exe", ".chm", ".pyc") and str(rel) not in ("python.exe", "pythonw.exe"):
                continue
            if path.name in (".env", "bot.dat", "access.json", "direct_url.json") or path.is_symlink():
                raise ValueError("Обнаружен неожиданный файл в сборке.")
            if b"\\users\\" + os.environ["USERNAME"].lower().encode() + b"\\" in path.read_bytes().lower():
                raise ValueError(f"В файле {rel} найден личный путь.")
            z.write(path, rel)
        for name in FILES:
            z.write(name, name)
    csc = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    subprocess.run([csc, "/nologo", "/target:winexe", "/platform:x64", "/optimize+", "/codepage:65001",
                    "/reference:System.IO.Compression.dll", "/reference:System.IO.Compression.FileSystem.dll",
                    f"/resource:{archive},payload.zip", f"/out:{output}", "Setup.cs"], check=True)
    print(output.name, output.stat().st_size, hashlib.sha256(output.read_bytes()).hexdigest())


if __name__ == "__main__":
    build = Path(tempfile.mkdtemp(prefix="codex-telegram-build-"))
    prepare(build)
    compile_setup(build, build / "CodexTelegram-Setup.exe")
    print(build)
