import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from cryptography.fernet import Fernet

from pilot import adapter, backup
from pilot.store import Store, load_key
from pilot.validation import preview_template


class StorageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.key = load_key(self.root / "stock.key")
        self.s = Store(self.root / "db", self.key)
        self.w = self.s.warehouse("Первый")
        self.s.import_codes(self.w, b"\xef\xbb\xbfDEMO-A\r\nDEMO-B\nDEMO-C\r\n")
        self.s.bind("111", self.w)

    def test_import_precise_duplicates_and_validation(self):
        self.assertEqual(self.s.preview_codes(b"DEMO-A\r\n DEMO-A  \nDEMO-D\nDEMO-D"), (2, 2))
        self.assertEqual(self.s.parse_codes(b"  AA +./_==  \n\n"), ["  AA +./_==  "])
        for raw in (
            b"",
            b"\xff",
            b"u:p",
            b"user|pass",
            b"u\tp",
            b"mail@host password",
            b"password=foo",
            b"X" * 257,
            b"CODE\n" * 5001,
            b"X" * 1_000_001,
            b"a\0b",
        ):
            with self.subTest(length=len(raw)), self.assertRaises(ValueError):
                self.s.parse_codes(raw)
        self.assertEqual(self.s.get_warehouse(self.w)["available"], 3)

    def test_concurrent_reservations_cannot_share_units(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            jobs = [pool.submit(self.s.reserve, f"test{i}", "111", 2) for i in range(8)]
        won = [future for future in jobs if not future.exception()]
        self.assertEqual(len(won), 1)
        self.assertEqual(self.s.get_warehouse(self.w)["reserved"], 2)
        self.assertEqual(self.s.get_warehouse(self.w)["available"], 1)
        self.assertEqual(len(self.s.reservations()), 1)

    def test_ambiguous_never_released_on_cancel_or_rebind(self):
        self.s.reserve("order", "111", 3)
        w2 = self.s.warehouse("Второй")
        self.s.import_codes(w2, b"OTHER")
        self.s.bind("111", w2, expected=self.w)
        self.assertEqual(self.s.get_reserved_codes("order"), ["DEMO-A", "DEMO-B", "DEMO-C"])
        self.s.mark_reservation("order", "sending")
        self.s.mark_reservation("order", "unknown")
        self.s = Store(self.s.path, self.key)
        for action in (
            lambda: self.s.delete_warehouse(1),
            lambda: self.s.mark_reservation("order", "cancelled"),
            lambda: self.s.mark_reservation("order", "sending"),
            self.s.factory_reset,
        ):
            with self.assertRaises(ValueError):
                action()
        self.assertEqual(self.s.get_reserved_codes("order"), [])
        self.assertEqual(self.s.get_warehouse(1)["reserved"], 3)
        self.assertEqual(self.s.get_warehouse(w2)["available"], 1)
        self.assertTrue(self.s.record_delivery("order"))
        self.assertFalse(self.s.record_delivery("order"))
        self.assertEqual(self.s.stats("delivery"), (3, 3))
        self.s.reset_stats()
        self.assertEqual(self.s.stats("delivery"), (0, 0))
        self.assertFalse(self.s.reserve("order", "111", 3))
        self.s.delete_warehouse(1)
        self.assertEqual(self.s.import_codes(w2, b"DEMO-B"), (0, 1))
        self.assertTrue(self.s.reserve("order2", "111", 1))
        self.s.record_delivery("order2")
        self.assertEqual(self.s.stats("delivery"), (1, 1))

    def test_cancel_before_access_and_atomic_rollback(self):
        self.s.reserve("A", "111", 2)
        self.s.mark_reservation("A", "cancelled")
        self.assertTrue(self.s.reserve("B", "111", 3))
        self.assertFalse(self.s.reserve("A", "111", 2))
        with self.assertRaises(ValueError), self.s.tx():
            self.s.rename(1, "Изменён")
            self.s.delete_warehouse(1)
        self.assertEqual(self.s.get_warehouse(1)["name"], "Первый")

    def test_encrypted_restore_wrong_key_and_corruption(self):
        self.s.set("review:positive", "not-for-backup-inspection")
        self.s.reserve("R", "111", 1)
        path = self.root / "backup.enc"
        self.s.backup(path)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(b"SQLite format", path.read_bytes())
        self.assertNotIn(b"not-for-backup-inspection", path.read_bytes())
        with self.assertRaises(FileExistsError):
            self.s.backup(path)
        copied = self.root / "copy"
        with path.open("rb") as stream:
            backup.restore(stream, copied, self.key)
        restored = Store(copied, self.key)
        self.assertEqual(restored.get_reserved_codes("R"), ["DEMO-A"])
        restored.check()
        with path.open("rb") as stream, self.assertRaises(ValueError):
            backup.restore(stream, self.root / "wrong", Fernet.generate_key())
        self.assertFalse((self.root / "wrong").exists())
        data = bytearray(path.read_bytes())
        data[100] ^= 1
        path.write_bytes(data)
        with path.open("rb") as stream, self.assertRaises(ValueError):
            backup.restore(stream, copied, self.key, replace=True)
        self.assertEqual(restored.get_reserved_codes("R"), ["DEMO-A"])

    def test_original_schema_upgrade_idempotent(self):
        old = self.root / "old"
        with sqlite3.connect(old) as db:
            db.executescript("""
              CREATE TABLE warehouses(id INTEGER PRIMARY KEY,name TEXT NOT NULL UNIQUE);
              CREATE TABLE stock(id INTEGER PRIMARY KEY, warehouse INTEGER NOT NULL REFERENCES warehouses(id),
              digest TEXT NOT NULL UNIQUE,secret BLOB NOT NULL,state TEXT NOT NULL DEFAULT 'available',order_id TEXT);
              CREATE TABLE settings(k TEXT PRIMARY KEY, v TEXT NOT NULL);
              CREATE TABLE bindings(lot TEXT PRIMARY KEY,warehouse INTEGER NOT NULL REFERENCES warehouses(id));
              INSERT INTO warehouses VALUES(9,'Склад');
              INSERT INTO bindings VALUES('123',9);
              INSERT INTO settings VALUES('enabled:delivery','true');
              INSERT INTO settings VALUES('raise_due','2222222222');
            """)
            db.execute(
                "INSERT INTO stock VALUES(1,9,'fixture',?,'available',NULL)",
                (self.s.cipher.encrypt(b"SYNTHETIC"),),
            )
        db.close()
        for _ in range(2):
            s = Store(old, self.key)
            self.assertTrue(s.enabled("delivery"))
            self.assertEqual(s.get("raise_due"), 2222222222)
            self.assertEqual(s.get_warehouse(9)["available"], 1)
            s.check()
        self.assertEqual(s.warehouse("Склад"), 10)
        self.assertTrue(s.reserve("OLD", "123", 1))
        self.assertEqual(s.get_reserved_codes("OLD"), ["SYNTHETIC"])

    def test_factory_reset_tombstone_and_preferences(self):
        adapter.save_key(self.s, "fixture" * 4)
        self.s.set_notice(1, "plugins", False)
        self.s.set("telegram_offset", 500)
        self.s.factory_reset()
        self.assertEqual(self.s.get("telegram_offset"), 500)
        self.assertEqual(self.s.get("funpay_key_cipher"), "")
        self.assertFalse(self.s.warehouses())
        self.assertTrue(self.s.notice(1, "plugins"))

    def test_template_no_lookups_or_format_bombs(self):
        for text in (
            "{product.foo}",
            "{product!r}",
            "{product:100000}",
            "{product}{product}",
            "{product}{buyer[0]}",
            "{product}{missing}",
            "{product} {",
            "no product",
        ):
            with self.assertRaises(ValueError):
                preview_template("delivery_template", text)
        self.assertIn(
            "LICENSE-DEMO-001", preview_template("delivery_template", "{product} {lot} {quantity}")
        )
