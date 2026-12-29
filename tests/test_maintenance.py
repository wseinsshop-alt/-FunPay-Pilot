"""Temporary release trees and mocked systemd only. Never run root services or remove a real installation."""

import json
import shutil
import stat
import subprocess
import tempfile
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet

from deploy import maintenance as m
from pilot import backup
from pilot.release import Release
from pilot.store import Store

SRC = Path(__file__).resolve().parents[1]
HEAD = Release("b" * 40, "0.5.0")
OLD = Release("a" * 40, "0.4.0")
validate_restore = m.restore_database


class MaintenanceTests(unittest.TestCase):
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
        (m.BASE / "admin/protocol").write_text("2")
        shutil.copyfile(SRC / "requirements.lock", m.BASE / "admin/requirements.lock")
        self.request = {
            "id": "b" * 32,
            "time": int(time.time()),
            "version": HEAD.version,
            "commit": HEAD.commit,
            "action": "update",
        }
        self.old = self.release("old", OLD)
        self.new = self.release("new", HEAD)
        m.switch(self.old)
        self.key = Fernet.generate_key()
        self.db = m.DATA / "pilot.sqlite3"
        self.store = Store(self.db, self.key)
        self.store.set("marker", "previous")
        self.system = []
        self.running = True
        for name, value in [
            ("systemctl", self.systemctl),
            ("idle_database", nullcontext),
            ("app", self.app),
            ("save_database", self.save),
            ("restore_database", self.restore),
        ]:
            obj = patch.object(m, name, value)
            obj.start()
            self.addCleanup(obj.stop)

    def release(self, label, identity):
        path = m.BASE / "releases" / ("build." + label)
        (path / "pilot").mkdir(parents=True)
        (path / ".commit").write_text(identity.commit)
        (path / "pilot/__init__.py").write_text(f"VERSION = __version__ = '{identity.version}'")
        return path

    def systemctl(self, *args, **kwargs):
        self.system.append(args)
        if args[0] == "stop" and args[-1] == m.UNIT:
            self.running = False
        if args[0] == "start":
            self.running = True
        if args[0] == "is-active":
            return "active" if self.running or args[-1] == m.WATCH else "inactive"
        if args[0] == "is-enabled":
            return "enabled"
        if args[0] == "show":
            return "111"
        return ""

    def app(self, path, command, **kwargs):
        if command == "check":
            self.assertFalse(self.running)
            self.store.set("marker", "migrated")
        if command == "idle-check":
            self.store.ensure_idle()

    def save(self):
        self.assertFalse(self.running)
        path = m.BACKUPS / "pilot-111.enc"
        self.store.backup(path)
        return path

    def restore(self, path):
        self.assertFalse(self.running)
        with path.open("rb") as stream:
            backup.restore(stream, self.db, self.key, replace=True)

    def status(self):
        return json.loads((m.BASE / "update-status").read_text())

    def test_release_checks_report_only_failed_stage(self):
        (self.root / "assets").mkdir()
        (self.root / "assets/avatar.jpg").touch()
        for index, label in enumerate(("pip", "офлайн-тесты", "JPEG")):
            error = subprocess.CalledProcessError(1, ["private"], stderr=b"private")
            with (
                self.subTest(stage=label),
                patch.object(m, "app", side_effect=error),
                patch.object(m, "process", side_effect=[None] * index + [error]),
                self.assertRaisesRegex(m.Failure, label) as failure,
            ):
                m.test_release(self.root)
            self.assertNotIn("private", str(failure.exception))

    def test_build_permissions_and_local_asset_retention(self):
        # The public archive need not redistribute an unlicensed asset.
        jpeg = SRC / "assets/avatar.jpg"
        data = jpeg.read_bytes() if jpeg.is_file() else b"simulated jpeg for packaging"
        (m.CONFIG / "avatar.jpg").write_bytes(data)
        import hashlib

        with patch.object(m, "AVATAR_HASH", hashlib.sha256(data).hexdigest()):
            release = m.build(SRC, HEAD.commit)
        self.assertEqual((release / "assets/avatar.jpg").read_bytes(), data)
        self.assertEqual(stat.S_IMODE((release / "assets/avatar.jpg").stat().st_mode), 0o644)
        self.assertEqual(stat.S_IMODE(release.stat().st_mode), 0o755)
        self.assertTrue((release / "pilot/schema.sql").is_file())
        self.assertFalse((release / ".git").exists())
        self.assertFalse((release / "pilot/__pycache__").exists())
        self.assertEqual((release / ".commit").read_text().strip(), HEAD.commit)

    def test_build_rejects_modified_lock_and_links(self):
        (m.BASE / "admin/requirements.lock").write_text("unverified")
        with self.assertRaises(m.Failure):
            m.build(SRC, HEAD.commit)
        shutil.copyfile(SRC / "requirements.lock", m.BASE / "admin/requirements.lock")
        other = self.root / "checkout"
        other.mkdir()
        (other / "deploy").mkdir()
        shutil.copyfile(SRC / "deploy/protocol", other / "deploy/protocol")
        shutil.copyfile(SRC / "requirements.lock", other / "requirements.lock")
        (other / "pilot").symlink_to(SRC / "pilot")
        with self.assertRaises(m.Failure):
            m.build(other, HEAD.commit)

    def test_commit_and_readiness_before_success(self):
        def ready(target, stamp):
            self.assertEqual(target, HEAD)
            self.assertEqual(self.status()["state"], "running")
            self.assertTrue((m.DATA / "maintenance.lock").exists())
            self.assertEqual(m.current(), self.new)
            return "DemoBot"

        with patch.object(m, "verify_ready", side_effect=ready):
            self.assertEqual(m.activate(self.new, HEAD, self.request), "DemoBot")
        self.assertEqual(self.status()["state"], "ok")
        self.assertEqual(self.store.get("marker"), "migrated")
        self.assertFalse((m.DATA / "maintenance.lock").exists())
        self.assertFalse((m.BASE / "recovery.json").exists())
        self.assertTrue(self.old.is_dir())

    def test_failed_migration_rolls_back(self):
        def fail(*args):
            self.store.set("marker", "broken")
            raise RuntimeError("fixture")

        with (
            patch.object(m, "app", side_effect=fail),
            patch.object(m, "verify_ready", return_value="OldBot"),
            self.assertRaises(m.Failure),
        ):
            m.activate(self.new, HEAD, self.request)
        self.assertEqual(self.store.get("marker"), "previous")
        self.assertEqual(m.current(), self.old)
        self.assertEqual(self.status()["state"], "rollback")

    def test_restart_failure_rolls_back_code_and_db(self):
        with (
            patch.object(m, "verify_ready", side_effect=[m.Failure("unhealthy"), "OldBot"]) as ready,
            self.assertRaises(m.Failure),
        ):
            m.activate(self.new, HEAD, self.request)
        self.assertEqual([x.args[0] for x in ready.call_args_list], [HEAD, OLD])
        self.assertEqual(self.store.get("marker"), "previous")
        self.assertEqual(m.current(), self.old)
        self.assertTrue(self.running)
        self.assertEqual(self.status()["state"], "rollback")

    def test_failed_rollback_does_not_report_success(self):
        with (
            patch.object(m, "verify_ready", side_effect=m.Failure("unhealthy")),
            self.assertRaises(m.Failure),
        ):
            m.activate(self.new, HEAD, self.request)
        self.assertEqual(self.status()["state"], "failed")
        self.assertTrue((m.BASE / "recovery.json").exists())
        with patch.object(m, "verify_ready", return_value="Recovered"):
            m.recover()
        self.assertEqual(m.current(), self.old)
        self.assertEqual(self.status()["state"], "rollback")

    def test_test_failure_never_stops_service(self):
        with (
            patch.object(m.release, "fetch_release"),
            patch.object(m, "build", return_value=self.new),
            patch.object(m, "test_release", side_effect=m.Failure("test failed")),
            self.assertRaises(m.Failure),
        ):
            m.update(self.request)
        self.assertTrue(self.running)
        self.assertFalse(self.system)
        self.assertEqual(m.current(), self.old)
        self.assertFalse(self.new.exists())

    def test_untrusted_or_expired_request_and_wrong_head(self):
        for extra in (
            {"url": "evil.invalid"},
            {"action": "shell"},
            {"id": "../x"},
            {"time": 0},
            {"commit": "x" * 40},
            {"version": "0.5.0+dev"},
        ):
            with self.assertRaises(m.Failure):
                m.parse_request(json.dumps(self.request | extra), "update", time.time())
        with (
            patch.object(m.release, "fetch_release"),
            patch.object(m, "build", return_value=self.new),
            patch.object(m, "test_release"),
            patch.object(m.release, "main_ref", return_value="d" * 40),
            self.assertRaises(m.Failure),
        ):
            m.update(self.request)
        self.assertTrue(self.running)
        self.assertFalse(self.system)

    def test_never_trust_path_or_link(self):
        file = self.root / "other"
        file.write_text("unchanged")
        path = m.DATA / "remove.request"
        path.symlink_to(file)
        with self.assertRaises(OSError):
            m.take_request()
        self.assertEqual(file.read_text(), "unchanged")
        self.assertFalse(path.is_symlink())
        with self.assertRaises(m.Failure):
            m.switch(self.root)
        with self.assertRaises(m.Failure):
            validate_restore(file)

    def test_locks_and_health_require_real_pid_version_and_commit(self):
        with m.file_lock(m.LOCK), self.assertRaises(m.Failure), m.file_lock(m.LOCK):
            pass
        now = int(time.time())
        packet = {
            "time": now,
            "pid": 111,
            "version": HEAD.version,
            "commit": HEAD.commit,
            "username": "Fixture",
        }
        (m.DATA / "ready.json").write_text(json.dumps(packet))
        self.assertEqual(m.verify_ready(HEAD, now, timeout=0.1), "Fixture")
        for extra in ({"time": now - 5}, {"pid": 222}, {"version": OLD.version}, {"commit": OLD.commit}):
            (m.DATA / "ready.json").write_text(json.dumps(packet | extra))
            with patch.object(m.time, "sleep"), self.assertRaises(m.Failure):
                m.verify_ready(HEAD, now, timeout=0.002)

    def test_only_project_directories_removed_mock(self):
        for name in m.UNITS:
            (m.UNIT_DIR / name).touch()
        other = m.UNIT_DIR / "unrelated.service"
        other.write_text("fixture")
        outside = self.root / "untouched"
        outside.mkdir()
        (outside / "keep").write_text("ok")
        (m.DATA / "nested-link").symlink_to(outside)
        m.remove(data=True)
        self.assertEqual((outside / "keep").read_text(), "ok")
        self.assertEqual(other.read_text(), "fixture")
        self.assertFalse(m.BASE.exists() or m.CONFIG.exists() or m.DATA.exists() or m.BACKUPS.exists())
        self.assertNotIn("unrelated", str(self.system))

    def test_removal_blocked_when_unfinished(self):
        self.store.put_event("local", "paid_order", {"order_id": "example"})
        with self.assertRaises(m.Failure):
            m.remove(data=True)
        self.assertTrue(m.BASE.is_dir() and self.db.is_file() and self.running)
