"""The installer's fixed paths are all remapped into a temporary tree. No host administration."""

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.fernet import Fernet

from deploy import install
from deploy import maintenance as m
from pilot import __version__, adapter, backup
from pilot.release import Release
from pilot.store import Store

SRC = Path(__file__).resolve().parents[1]


class InstallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for key in ("BASE", "DATA", "CONFIG", "BACKUPS", "UNIT_DIR", "HELPER", "CONTROL", "LOCK"):
            val = self.root / key
            if key not in {"HELPER", "CONTROL", "LOCK"}:
                val.mkdir()
            change = patch.object(m, key, val)
            change.start()
            self.addCleanup(change.stop)
        (m.BASE / "admin").mkdir()
        (m.BASE / "releases").mkdir()
        self.cfg = m.CONFIG / "bot.env"
        self.account = SimpleNamespace(pw_gid=os.getgid())
        self.target = Release("c" * 40, __version__)
        self.active = False
        self.commands = []

    def test_only_two_prompts_and_reuse(self):
        with (
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(sys.stderr, "isatty", return_value=True),
            patch("builtins.input", return_value="12, 12, 34") as ids,
            patch("getpass.getpass", return_value="12:demo") as token,
        ):
            values = install.read_config(self.cfg)
            self.assertEqual(values["PILOT_ADMINS"], "12,34")
            self.assertNotIn("PILOT_GOLDEN_KEY", values)
            self.assertEqual(values["PILOT_READ_ALLOWED"], "0")
            self.assertEqual(values["PILOT_KEY_CHAT"], "1")
            self.cfg.write_bytes(install.config_bytes(values))
            self.assertEqual(install.read_config(self.cfg), values)
            ids.assert_called_once()
            token.assert_called_once()

    def test_bad_config_without_source_or_secret_leak(self):
        for config in (
            "PILOT_ADMINS=-2\nPILOT_TOKEN=1:secret",
            "PILOT_ADMINS=1\nPILOT_TOKEN=x\n",
            "PILOT_ADMINS=1\nPILOT_TOKEN=1:secret\nOTHER=$(echo x)",
        ):
            self.cfg.write_text(config)
            with self.assertRaises(m.Failure) as err:
                install.read_config(self.cfg)
            self.assertNotIn("secret", str(err.exception))
            self.assertEqual(self.cfg.read_text(), config)

    def test_refuse_new_key_for_existing_database(self):
        (m.DATA / "pilot.sqlite3").touch()
        with self.assertRaises(m.Failure):
            install.prepare_key(self.account)
        self.assertFalse((m.CONFIG / "stock.key").exists())

    def test_legacy_key_must_match(self):
        (m.DATA / "stock.key").write_bytes(Fernet.generate_key())
        (m.CONFIG / "stock.key").write_bytes(Fernet.generate_key())
        original = (m.CONFIG / "stock.key").read_bytes()
        with self.assertRaises(m.Failure):
            install.prepare_key(self.account)
        self.assertEqual((m.CONFIG / "stock.key").read_bytes(), original)

    def systemctl(self, *args, **kwargs):
        self.commands.append(args)
        if args[:2] == ("start", m.UNIT):
            self.active = True
        elif args[:2] == ("stop", m.UNIT):
            self.active = False
        elif args[0] == "is-active":
            return "active" if self.active or args[-1] == m.WATCH else "inactive"
        elif args[0] == "is-enabled":
            return "enabled"
        return ""

    def app(self, path, command, *, env=None):
        self.assertIn(command, {"check", "migrate-key"})
        subprocess.run(
            [sys.executable, "-B", "-m", "pilot", command],
            cwd=path,
            env={**m.SAFE_ENV, **m.service_env(), **(env or {})},
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=20,
        )

    def save(self):
        if not (m.DATA / "pilot.sqlite3").is_file():
            return None
        dest = m.BACKUPS / f"pilot-{time.time_ns()}.enc"
        backup.backup(m.DATA / "pilot.sqlite3", dest, (m.CONFIG / "stock.key").read_bytes())
        return dest

    def bootstrap(self):
        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            stack.enter_context(patch.object(os, "chown"))
            stack.enter_context(patch.object(install, "prepare_python"))
            stack.enter_context(patch.object(install, "setup_user", return_value=self.account))
            stack.enter_context(patch.object(m, "test_release"))
            stack.enter_context(patch.object(m, "verify_ready", return_value="OfflineBot"))
            for name, obj in [
                ("app", self.app),
                ("systemctl", self.systemctl),
                ("idle_database", contextlib.nullcontext),
                ("save_database", self.save),
            ]:
                stack.enter_context(patch.object(m, name, obj))
            result = install.install(SRC, self.target, install.read_config(self.cfg))
            self.assertEqual(result[0], "OfflineBot")
        self.assertTrue(self.active)
        self.assertEqual(m.installed_release(m.current()), self.target)
        for name in m.UNITS:
            self.assertTrue((m.UNIT_DIR / name).is_file())

    def test_offline_initial_and_repeat_real_staged_cli(self):
        self.cfg.write_text("PILOT_ADMINS=7, 9\nPILOT_TOKEN=12:demo\n")
        self.bootstrap()
        original = (m.CONFIG / "stock.key").read_bytes()
        self.assertEqual((m.CONFIG / "stock.key").stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.cfg.stat().st_mode & 0o777, 0o600)
        db = m.DATA / "pilot.sqlite3"
        s = Store(db, original)
        s.set("reminder_interval", 25)
        s.warehouse("W")
        s.import_codes(1, b"PROTECTED-DEMO")
        s.bind("111", 1)
        s.reserve("R", "111", 1)
        self.bootstrap()
        self.assertEqual(original, (m.CONFIG / "stock.key").read_bytes())
        s = Store(db, original)
        self.assertEqual(s.get("reminder_interval"), 25)
        self.assertEqual(s.get_reserved_codes("R"), ["PROTECTED-DEMO"])
        self.assertEqual(len(list(m.BACKUPS.glob("*.enc"))), 1)
        self.assertEqual(install.read_config(self.cfg)["PILOT_ADMINS"], "7,9")
        self.assertEqual(install.read_config(self.cfg)["PILOT_TOKEN"], "12:demo")

    def test_migration_protects_legacy_environment_key(self):
        key = "fixture" * 4
        self.cfg.write_text(f"PILOT_ADMINS=7\nPILOT_TOKEN=12:demo\nPILOT_GOLDEN_KEY={key}\n")
        stock_key = Fernet.generate_key()
        (m.DATA / "stock.key").write_bytes(stock_key)
        self.bootstrap()
        self.assertNotIn(key, self.cfg.read_text())
        self.assertFalse((m.DATA / "stock.key").exists())
        s = Store(m.DATA / "pilot.sqlite3", stock_key)
        self.assertEqual(adapter.load_key(s), key)
        adapter.disconnect(s)
        self.bootstrap()
        self.assertFalse(adapter.key_configured(s))
