import json
import tempfile
import sys
import secrets
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, patch

import install
import telegram_bridge as tg
from test_bridge import msg


class FirstInstallTests(unittest.TestCase):
    def test_bundled_setup_reuses_pairing_and_skips_pip(self):
        home = Path(tempfile.mkdtemp())
        root = home / ".codex/telegram"
        root.mkdir(parents=True)
        (root / "bot.dat").write_bytes(b"already paired")
        with patch.object(install.subprocess, "run") as calls:
            for _ in range(2):
                install.install(home, bundled=True)
        self.assertEqual(calls.call_count, 2)
        self.assertTrue(all("--help" in c.args[0] for c in calls.call_args_list))
        config = tomllib.loads((root.parent / "config.toml").read_text("utf8"))
        self.assertEqual(config["mcp_servers"]["telegram"]["command"], sys.executable)
        self.assertEqual((root / "bot.dat").read_bytes(), b"already paired")
        self.assertTrue((root / "agent_icons.py").exists())

    def test_claude_gets_send_tool_once(self):
        home, python, script = Path(tempfile.mkdtemp()), Path("python.exe"), Path("telegram_mcp.py")
        with patch.object(install.subprocess, "run") as run, patch("builtins.print"):
            install.connect_claude(home, python, script)
            run.assert_not_called()  # Claude Code не установлен.
            exe = home / ".local/bin/claude.exe"
            exe.parent.mkdir(parents=True)
            exe.touch()
            install.connect_claude(home, python, script)
            command = run.call_args.args[0]
            self.assertEqual(command[:6], [exe, "mcp", "add", "--scope", "user", "telegram_bot"])
            self.assertEqual(command[-1], "--send")
            def config(path, args):
                (home / ".claude.json").write_text(json.dumps(
                    {"mcpServers": {"telegram": {}, "telegram_bot": {"command": path, "args": args}}}), "utf-8")
                run.reset_mock()
                install.connect_claude(home, python, script)
                return [c.args[0][2] for c in run.call_args_list]
            self.assertEqual(config("python.exe", command[8:]), [])
            self.assertEqual(config("old.exe", command[8:]), ["remove", "add"])
            self.assertEqual(config("node", ["чужой.js"]), [])
            run.side_effect = OSError
            self.assertEqual(config("old.exe", command[8:]), ["remove"])

    def test_repeat_after_interrupted_update(self):
        home = Path(tempfile.mkdtemp())
        root = home / ".codex/telegram"
        root.mkdir(parents=True)
        (root / "bot.dat").write_bytes(b"already paired")
        with patch.object(install.subprocess, "run"):
            with patch.object(Path, "replace", side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    install.install(home, bundled=True)
            install.install(home, bundled=True)
        self.assertEqual((root / "agents.py").read_bytes(), Path("agents.py").read_bytes())
        self.assertFalse(list(root.glob("*.mcp-stage")))

    def test_folder_list_is_created_once_and_kept(self):
        home = Path(tempfile.mkdtemp())
        root = home / ".codex/telegram"
        root.mkdir(parents=True)
        (root / "bot.dat").write_bytes(b"already paired")
        with patch.object(install.subprocess, "run"):
            install.install(home, bundled=True)
            with patch.object(tg, "STATE", root):
                self.assertEqual(tg.folders(), [tg.DESKTOP.resolve()])
            (root / "folders.txt").write_text("E:\\Code", "utf-8")
            install.install(home, bundled=True)
        self.assertEqual((root / "folders.txt").read_text("utf-8"), "E:\\Code")

    def test_create_and_update(self):
        root = Path("C:/Users/Test User/.codex/telegram")
        for src in (b"", b"model = 'keep'\n", b"[features]\nother = true\n",
                    b"[mcp_servers.other]\r\ncommand = 'keep'\r\n"):
            result = install.server_config(src, root)
            settings = tomllib.loads(result.decode())
            self.assertFalse(settings["features"]["mcp_lazy_stdio_startup"])
            self.assertIn(str(root / "telegram_mcp.py"), settings["mcp_servers"]["telegram"]["args"])
            self.assertEqual(install.server_config(result, root), result)
            if b"keep" in src:
                self.assertIn(b"keep", result)

    def test_foreign_mcp_untouched(self):
        for args in ("url = 'https://example.org'", "args = ['other.py', '--mcp']"):
            with self.assertRaises(ValueError):
                install.server_config(("[mcp_servers.telegram]\n" + args).encode(), Path("C:/tg"))

    def test_new_pc_requires_pairing_only_once(self):
        home = Path(tempfile.mkdtemp())
        root = home / ".codex/telegram"
        def run(args, **kw):
            if "--pair" in args:
                (root / "bot.dat").write_bytes(b"test")
        with patch.object(install.subprocess, "run", side_effect=run) as calls:
            install.install(home)
            install.install(home)
        self.assertEqual(sum("--pair" in c.args[0] for c in calls.call_args_list), 1)
        self.assertTrue((root / "guest_access.py").exists())
        self.assertTrue((root.parent / "config.toml").exists())

    def test_pairing_failure_does_not_activate_mcp(self):
        home = Path(tempfile.mkdtemp())
        with patch.object(install.subprocess, "run"):
            with self.assertRaises(RuntimeError):
                install.install(home)
        self.assertFalse((home / ".codex/config.toml").exists())

    def test_damaged_local_credentials_never_fall_back_to_claude(self):
        root = Path(tempfile.mkdtemp())
        (root / "bot.dat").write_bytes(b"invalid")
        with patch.object(tg, "STATE", root):
            with self.assertRaises(ValueError):
                tg.owner_id()
            self.assertFalse(tg.claude_active())


class PairingTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_settings_survive_restart_without_claude(self):
        root = Path(tempfile.mkdtemp())
        with (patch.object(tg, "STATE", root), patch.object(tg, "CLAUDE", root / "missing"),
              patch("getpass.getpass", return_value=secrets.token_urlsafe(16)),
              patch.object(tg, "telegram"), patch.object(install, "pair", AsyncMock(return_value=7)),
              patch("builtins.print")):
            await install.setup_bot()
            self.assertEqual(tg.owner_id(), 7)
            self.assertFalse(tg.claude_active())
            self.assertTrue((root / "bot.dat").is_file())

    async def test_only_matching_private_message_can_pair(self):
        bot = AsyncMock()
        bot.get_me.return_value = Obj(username="test")
        code = "/start 12345678"
        quote = msg(code, 1, 1)
        quote.message.forward_origin = Obj()
        batch = [msg(code, 2, 2, "group"), msg(code, 3, 5), msg("/start", 4, 4), quote, msg(code, 9, 9)]
        for i, update in enumerate(batch):
            update.update_id = i
        bot.get_updates.return_value = batch
        with patch("secrets.randbelow", return_value=2345678), patch("builtins.print"):
            self.assertEqual(await install.pair(bot), 9)
