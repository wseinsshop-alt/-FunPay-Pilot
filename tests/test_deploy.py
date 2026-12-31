import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import mock_open, patch

from cryptography.fernet import Fernet, InvalidToken

from deploy import manager as m
from pilot import backup, branding, update_check
from pilot.errors import InputError
from pilot.store import Store

SRC = Path(__file__).resolve().parents[1]
SECRET = "fixture" * 5


class AvatarPackage(unittest.TestCase):
    def test_bundled_avatar_survives_staging_and_rejects_replacement(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src"
            dest = Path(tmp) / "staged"
            m.copy_source(SRC, src)
            assets = src / "assets"
            assets.mkdir(exist_ok=True)
            image = assets / "pilot.jpg"
            data = b"fixture"
            image.write_bytes(data)
            with self.assertRaises(m.Failure):
                m.copy_source(src, Path(tmp) / "invalid")
            with patch.object(m, "BUNDLED_AVATAR", hashlib.sha256(data).hexdigest()):
                m.copy_source(src, dest)
            self.assertEqual((dest / "assets/avatar.jpg").read_bytes(), data)
            packaged = src / "assets/avatar.jpg"
            if packaged.exists():
                with patch.dict(os.environ, PILOT_AVATAR_FILE=str(packaged)):
                    self.assertEqual(branding.avatar(), packaged.read_bytes())


class Sandbox(m.Manager):
    """Real filesystem, Python preparation and SQLite. No host administration."""

    def __init__(self, root):
        super().__init__(root / "opt", root / "units")
        self.units.mkdir()
        self.setup_dirs()
        self.running = False
        self.fail = False
        self.calls = []
        self.uid, self.gid = os.getuid(), os.getgid()

    def setup_dirs(self):
        for d in (self.base, self.releases, self.admin, self.requests, self.backups):
            d.mkdir()
        m.atomic(self.marker, m.STAMP)

    def verify_root(self, install=False):
        if not self.marker.is_file():
            raise m.Failure("Нет установки")

    def account(self, install):
        pass

    def owner(self, path, mode):
        path.chmod(mode)

    def system(self, *args, check=True):
        self.calls.append(args)
        if args[0] == "restart":
            if self.fail:
                self.fail = False
                (self.data / m.DB).write_bytes(b"broken new DB")
                raise m.Failure("Startup failure")
            self.running = True
        if args[0] in ("stop", "disable") and args[-1] == m.BOT:
            self.running = False
        if args[0] == "is-active":
            return 0 if self.running else 3
        return 0

    def as_bot(self, release, *args, **kwargs):
        env = {
            "PATH": os.environ["PATH"],
            "PILOT_DEV_DATA": str(self.data),
            "PILOT_KEY_FILE": str(self.data / "stock.key"),
        }
        subprocess.run(
            [sys.executable, "-B", *args], cwd=release / "src", env=env, check=True, capture_output=True
        )

    def stage(self, name):
        release = self.releases / name
        release.mkdir()
        m.copy_source(SRC, release / "src")
        return release


class Deployment(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.manager = Sandbox(self.root)
        self.m = self.manager
        self.config = {"PILOT_TOKEN": "13:" + SECRET, "PILOT_ADMINS": "11,12", "PILOT_READ_ALLOWED": "1"}
        ctx = redirect_stdout(StringIO())
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)

    def install(self):
        self.first = self.m.stage("build.first")
        self.m.activate(self.first, {"id": "a" * 32}, self.config)
        self.assertTrue(self.m.running)
        self.s = Store(self.m.data / m.DB, (self.m.data / "stock.key").read_bytes().strip())
        self.s.connect(0, SECRET, {"id": 42, "account": "Seller"})
        self.s.set_notices(11, ["key"], False)
        self.s.pset("review:5", "Спасибо!")
        self.s.pset("enabled:review", True)
        w = self.s.warehouse("W")
        self.s.import_codes(w, b"unique-item")
        self.s.bind("7", w)
        self.s.offset(1800)

    def healthy(self):
        s = Store(self.m.data / m.DB, (self.m.data / "stock.key").read_bytes().strip())
        s.check()
        self.assertEqual(s.read()[1], SECRET)
        self.assertEqual(s.pget("review:5"), "Спасибо!")
        self.assertTrue(s.enabled("review"))
        self.assertEqual(s.warehouses()[0]["available"], 1)
        self.assertFalse(s.notice(11, "key"))
        self.assertEqual(s.offset(), 1800)
        self.assertTrue(self.m.running)
        self.assertFalse(self.m.hold.exists())
        self.assertEqual(self.m.env.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(SECRET, str(self.m.calls))

    def test_update_and_rollback(self):
        self.install()
        release = self.m.stage("build.second")
        before = (self.m.data / m.DB).read_bytes()
        backup_path = self.m.activate(release, {"id": "b" * 32})
        self.assertEqual(before, (backup_path / "data" / m.DB).read_bytes())
        self.assertEqual(self.m.current.resolve(), release)
        self.healthy()
        before = (self.m.data / m.DB).read_bytes()
        self.m.fail = True
        with self.assertRaises(m.Failure):
            self.m.activate(self.m.stage("build.third"), {"id": "c" * 32})
        self.assertEqual(self.m.current.resolve(), release)
        self.assertEqual(before, (self.m.data / m.DB).read_bytes())
        self.assertEqual(json.loads((self.m.base / "status.json").read_text())["state"], "rollback")
        self.healthy()

    def test_failed_migration_rolls_back(self):
        self.install()
        with patch.object(self.m, "as_bot", side_effect=m.Failure("Migration failure")):
            with self.assertRaises(m.Failure):
                self.m.activate(self.m.stage("build.bad"), {"id": "d" * 32})
        self.assertEqual(self.m.current.resolve(), self.first)
        self.healthy()

    def test_missing_key_never_overwritten(self):
        self.install()
        (self.m.data / "stock.key").unlink()
        with self.assertRaises(m.Failure):
            self.m.activate(self.m.stage("build.bad"), {"id": "e" * 32})
        self.assertFalse((self.m.data / "stock.key").exists())

    def test_first_start_failure(self):
        self.m.fail = True
        with self.assertRaises(m.Failure):
            self.m.activate(self.m.stage("build.first"), {"id": "a" * 32}, self.config)
        self.assertFalse(self.m.current.is_symlink())
        self.assertFalse(self.m.env.exists())
        self.assertFalse((self.m.units / m.BOT).exists())

    def test_removal_preserves_siblings(self):
        self.install()
        others = [self.root / "H1Reward", self.root / "AutoReward", self.m.units / "other.service"]
        for path in others:
            path.write_bytes(b"leave intact")
        (self.m.data / "foreign-link").symlink_to(others[0])
        self.m.uninstall()
        self.assertFalse(self.m.base.exists())
        self.assertTrue(all(path.read_bytes() == b"leave intact" for path in others))
        self.assertFalse(any("Reward" in str(call) for call in self.m.calls))

    def test_pinned_job_rejects_moving_head(self):
        self.install()
        job = {
            "id": "d" * 32,
            "action": "update",
            "sha": "b" * 40,
            "version": "9.0.0",
            "created": int(time.time()),
        }
        with patch("subprocess.run"), patch("subprocess.check_output", return_value=b"c" * 40):
            with self.assertRaises(m.Failure):
                self.m.checkout(self.first / "src", job)
        for changes in ({"sha": "../"}, {"id": "x"}, {"action": "exec"}, {"path": "/tmp/x"}, {"created": 1}):
            with self.assertRaises(m.Failure):
                m.validate_job({**job, **changes}, int(time.time()))

    def test_update_request_consumption_and_failure(self):
        self.install()
        target = {"latest": "9.0.0", "newer": True, "checked": int(time.time()), "sha": "d" * 40}
        with patch.dict(os.environ, {"PILOT_MAINTENANCE_DIR": str(self.m.requests)}):
            job_id = update_check.request("update", target)
            with self.assertRaises(InputError):
                update_check.request("update", target)
            with (
                patch.object(self.m, "space"),
                patch.object(self.m, "checkout", side_effect=m.Failure("bad checkout")),
            ):
                with self.assertRaises(m.Failure):
                    self.m.request()
            self.assertEqual(update_check.read_status(), {"id": job_id, "state": "aborted"})
            self.assertFalse((self.m.requests / "request.json").exists())
            self.healthy()

    def test_version_is_bound_to_commit(self):
        header = json.dumps({"ref": "refs/heads/main", "object": {"type": "commit", "sha": "a" * 40}})
        with patch("pilot.update_check.get", side_effect=[header, '__version__ = "9.0.0"']) as get:
            result = update_check.check()
        self.assertTrue(result["newer"])
        self.assertIn("a" * 40, get.call_args.args[0])
        with patch(
            "pilot.update_check.get", return_value=header.replace("refs/heads/main", "refs/heads/evil")
        ):
            self.assertIn("error", update_check.check())

    def test_new_config_only_prompts_for_id_and_token(self):
        from pilot.permissions import FLAGS

        with (
            patch("builtins.open", mock_open()) as tty,
            patch("deploy.manager.getpass.getpass", side_effect=["11, 12, 11", "13:" + SECRET]) as prompt,
        ):
            values = m.installation_config(self.m.env)
            self.assertEqual(prompt.call_count, 2)
            tty().readline.assert_not_called()
        self.assertEqual(values["PILOT_ADMINS"], "11,12")
        self.assertEqual(set(m.FEATURES), set(FLAGS.values()))
        self.assertTrue(all(values[key] == "1" for key in m.FEATURES))
        self.assertNotIn(SECRET, str(prompt.call_args_list))
        values.update(PILOT_DELIVERY_ALLOWED="0", PILOT_CHAT_READ_ALLOWED="0")
        self.m.configure(values)
        with patch("deploy.manager.getpass.getpass") as prompt:
            self.assertEqual(m.installation_config(self.m.env)["PILOT_DELIVERY_ALLOWED"], "0")
            updated = m.installation_config(self.m.env, enable_plugins=True)
            self.assertEqual(updated["PILOT_DELIVERY_ALLOWED"], "1")
            self.assertEqual(updated["PILOT_CHAT_READ_ALLOWED"], "0")
            self.assertEqual(updated["PILOT_TOKEN"], "13:" + SECRET)
            prompt.assert_not_called()

    def test_enable_sleep_preserves_unrelated_permissions_and_credentials(self):
        config = {
            "PILOT_ADMINS": "11,12",
            "PILOT_TOKEN": "13:" + SECRET,
            "PILOT_READ_ALLOWED": "0",
            "PILOT_SLEEP_LOTS_ALLOWED": "0",
            "PILOT_DELIVERY_ALLOWED": "0",
            "PILOT_RAISE_ALLOWED": "1",
            "PILOT_PROFILE_ALLOWED": "0",
        }
        self.m.configure(config)
        saved = m.read_config(self.m.env)
        updated = m.installation_config(self.m.env, enable_sleep=True)
        self.assertEqual(updated, {**saved, "PILOT_READ_ALLOWED": "1", "PILOT_SLEEP_LOTS_ALLOWED": "1"})
        self.assertEqual(m.read_config(self.m.env), saved)

    def test_installer_retries_only_invalid_field(self):
        with (
            patch("builtins.open", mock_open()),
            patch(
                "deploy.manager.getpass.getpass", side_effect=["bad", "14", "bad", "17:" + SECRET]
            ) as prompt,
        ):
            values = m.installation_config(self.m.env)
            self.assertEqual(values["PILOT_ADMINS"], "14")
            self.assertEqual(values["PILOT_TOKEN"], "17:" + SECRET)
            self.assertEqual(prompt.call_count, 4)

    def test_install_preview_is_offline_and_unprivileged(self):
        result = subprocess.run(
            ["bash", str(SRC / "install.sh"), "--preview"],
            check=True,
            capture_output=True,
            text=True,
            env={**os.environ, "NO_COLOR": "1"},
        )
        self.assertIn("ДЕМО", result.stdout)
        self.assertEqual(result.stdout.strip().splitlines()[0], "FunPay Pilot")
        self.assertEqual(result.stdout.count("FunPay Pilot"), 1)
        for credit in ("MIT", "Kewanmov", "yungspiderq", "funpayhub", "Qvvonk"):
            self.assertIn(credit, result.stdout)
        self.assertNotIn("\033", result.stdout)
        for i in range(1, 6):
            self.assertEqual(result.stdout.count(f"0{i}/05"), 1)
        self.assertNotIn("Токен", result.stdout)
        bad = subprocess.run(["bash", str(SRC / "install.sh"), "--wrong"], capture_output=True)
        self.assertEqual(bad.returncode, 2)

    def test_verifies_actual_test_count(self):
        self.assertEqual(m.verified_tests(b"debug\nRan 88 tests in 0.402s\n\nOK\n"), 88)
        for report in (b"", b"Ran 0 tests in 0.000s\nOK", b"Ran 1 test in 1.0s\nRan 2 tests in 2.0s\n"):
            with self.assertRaises(m.Failure):
                m.verified_tests(report)

    def test_single_file_bootstrap_ignores_nearby_manager(self):
        boot = self.root / "download"
        boot.write_bytes((SRC / "install.sh").read_bytes())
        (self.root / "deploy").mkdir()
        (self.root / "deploy" / "manager.py").write_text("raise SystemExit(90)")
        result = subprocess.run(["bash", str(boot), "--preview"], capture_output=True, text=True, check=True)
        self.assertIn("Полный просмотр", result.stdout)

    def test_install_scripts(self):
        for name in ("install.sh", "uninstall.sh"):
            subprocess.run(["bash", "-n", str(SRC / name)], check=True)
        text = (SRC / "install.sh").read_text()
        self.assertNotIn("AutoReward", text)
        self.assertNotIn("H1Reward", text)
        self.assertIn("FunPay Pilot", text)
        self.assertIn("getpass.getpass", (SRC / "deploy/manager.py").read_text())
        self.assertIn("Type=notify", (SRC / "deploy" / m.BOT).read_text())


class Database(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.path = self.root / "db"
        self.key = Fernet.generate_key()

    def test_07_migration_idempotent(self):
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("CREATE TABLE vault(id INTEGER PRIMARY KEY,revision INTEGER,secret BLOB,snapshot TEXT)")
            c.execute(
                "INSERT INTO vault VALUES(1,4,?,?)", (Fernet(self.key).encrypt(SECRET.encode()), '{"id":42}')
            )
            c.execute("CREATE TABLE preferences(owner INTEGER,k TEXT,v TEXT,PRIMARY KEY(owner,k))")
            c.execute("""INSERT INTO preferences VALUES(11,'notice:key','false')""")
        for _ in range(2):
            s = Store(self.path, self.key)
            self.assertEqual(s.read(), (4, SECRET, {"id": 42}))
            self.assertFalse(s.notice(11, "key"))
            self.assertEqual(s.account(), "42")
        with self.assertRaises(InvalidToken):
            Store(self.path, Fernet.generate_key())

    def test_06_migration_preserves_stock_templates_tickets(self):
        cipher = Fernet(self.key)
        old = {
            "account_id": 42,
            "funpay_key_cipher": cipher.encrypt(SECRET.encode()).decode(),
            "review:positive": "Спасибо",
            "enabled:review": True,
            "notice:11:confirmed": False,
            "telegram_offset": 21,
        }
        with closing(sqlite3.connect(self.path)) as c, c:
            c.executescript("""PRAGMA user_version=1;
                CREATE TABLE settings(k TEXT PRIMARY KEY, v TEXT);
                CREATE TABLE warehouses(id INTEGER PRIMARY KEY, name TEXT);
                CREATE TABLE bindings(lot TEXT,warehouse INTEGER);
                CREATE TABLE stock(id INTEGER PRIMARY KEY,warehouse INTEGER,digest TEXT,secret BLOB,state TEXT,order_id TEXT);
                CREATE TABLE tickets(order_id TEXT,external_id TEXT,status TEXT,created INTEGER,updated INTEGER);
                INSERT INTO warehouses VALUES(3,'warehouse');
                INSERT INTO bindings VALUES('900',3);
                INSERT INTO tickets VALUES('ORDER','99','open',7,8);""")
            c.executemany("INSERT INTO settings VALUES(?,?)", [(k, json.dumps(v)) for k, v in old.items()])
            c.execute("INSERT INTO stock VALUES(7,3,'digest',?,'available',NULL)", (cipher.encrypt(b"unit"),))
        s = Store(self.path, self.key)
        self.assertEqual(s.read()[1], SECRET)
        self.assertEqual(s.pget("review:5"), "Спасибо")
        self.assertTrue(s.enabled("review"))
        self.assertFalse(s.notice(11, "closed_order"))
        self.assertEqual(s.offset(), 21)
        self.assertEqual(s.warehouses()[0]["available"], 1)
        self.assertEqual(s.history("support")[0]["ref"], "99")
        self.assertIn("900", s.bindings())
        s.check()

    def test_newer_schema_is_untouched(self):
        with closing(sqlite3.connect(self.path)) as c, c:
            c.execute("PRAGMA user_version=700")
        before = self.path.read_bytes()
        with self.assertRaises(InputError):
            Store(self.path, self.key)
        self.assertEqual(before, self.path.read_bytes())

    def test_v2_upgrade_preserves_outbox_stock_and_auth(self):
        s = Store(self.path, self.key)
        s.connect(0, SECRET, {"id": 42, "account": "Seller", "_orders": {}})
        s.enqueue([("system", "pending")], [11])
        s.pset("review:5", "Ответ")
        s.pset("enabled:online", True)
        s.import_codes(s.warehouse("W"), b"one-unit")
        with s.tx() as c:
            c.execute("DROP TABLE notice_attempts")
            c.execute("PRAGMA user_version=2")
        s = Store(self.path, self.key)
        self.assertEqual(s.read()[1], SECRET)
        self.assertEqual(s.pget("review:5"), "Ответ")
        self.assertTrue(s.enabled("online"))
        self.assertEqual(s.warehouses()[0]["available"], 1)
        ident, uid, kind, message = s.next_notice()
        self.assertEqual((uid, kind, message), (11, "system", "pending"))
        s = Store(self.path, self.key)
        self.assertIsNone(s.next_notice())
        self.assertEqual(s.notice_status(11)[0]["text"], "pending")
        s.finish_notice(ident, True)
        self.assertEqual(s.notice_status(11), [])
        s.check()

    def test_encrypted_online_backup_and_restore(self):
        s = Store(self.path, self.key)
        s.connect(0, SECRET, {"id": 42})
        s.pset("review:1", "private template")
        s.import_codes(s.warehouse("Goods"), b"synthetic-unit")
        encrypted = self.root / "backup.enc"
        backup.backup(self.path, encrypted, self.key)
        self.assertNotIn(b"private template", encrypted.read_bytes())
        s.factory_reset()
        restored = self.root / "restored"
        with encrypted.open("rb") as stream:
            backup.restore(stream, restored, self.key)
        copy = Store(restored, self.key)
        self.assertEqual(copy.read()[1], SECRET)
        self.assertEqual(copy.pset("enabled:review", True), None)
        self.assertEqual(copy.pget("review:1"), "private template")
        self.assertEqual(copy.warehouses()[0]["available"], 1)
        before = restored.read_bytes()
        encrypted.write_bytes(encrypted.read_bytes()[:-1] + bytes([encrypted.read_bytes()[-1] ^ 1]))
        with encrypted.open("rb") as stream, self.assertRaises(ValueError):
            backup.restore(stream, restored, self.key, replace=True)
        self.assertEqual(before, restored.read_bytes())
