import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet

from pilot import updater
from pilot.adapter import load_key, save_key
from pilot.store import Store


class UpdateAndKeyTests(unittest.TestCase):
    def test_key_encryption_and_disable(self):
        with tempfile.TemporaryDirectory() as tmp:
            s = Store(Path(tmp) / "db", Fernet.generate_key())
            key = "a" * 32
            save_key(s, key)
            self.assertNotEqual(s.get("funpay_key_cipher"), key)
            self.assertEqual(load_key(s), key)
            self.assertNotIn(key.encode(), s.path.read_bytes())
            with self.assertRaises(ValueError):
                save_key(s, "not a valid key")
            s.set("funpay_key_cipher", "")
            with patch.dict(os.environ, {"PILOT_GOLDEN_KEY": key}):
                self.assertEqual(load_key(s), "")

    def test_version(self):
        self.assertEqual(updater.version_tuple("0.3.0"), (0, 3, 0))
        self.assertTrue(updater.update_available("999.0.0"))
        self.assertFalse(updater.update_available("0.0.1"))
        with self.assertRaises(ValueError):
            updater.version_tuple("invalid")

    def test_single_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            with (
                patch.dict(os.environ, {"PILOT_DATA": tmp}),
                patch.object(updater, "STATUS", Path(tmp) / "status"),
            ):
                self.assertTrue(updater.request_update())
                self.assertFalse(updater.request_update())
                self.assertTrue((Path(tmp) / "update.request").is_file())
