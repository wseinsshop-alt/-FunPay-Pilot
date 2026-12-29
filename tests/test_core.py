import asyncio
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

from cryptography.fernet import Fernet

from pilot.__main__ import event_payload
from pilot.bot import MENU, SETTINGS, Bot, render
from pilot.store import Store
from pilot.workflows import MSK, Engine, in_window, review_group


class Core(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.s = Store(Path(self.tmp.name) / "db", Fernet.generate_key())

    def tearDown(self):
        self.tmp.cleanup()

    def test_home(self):
        text, rows = render(self.s, "home")
        self.assertEqual(rows, [[MENU, SETTINGS]])
        self.assertIn("🔴 Неактивен", text)

    def test_stock(self):
        w = self.s.warehouse("Test")
        self.assertEqual(self.s.import_codes(w, b"CODE1\r\nCODE2\r\nCODE1"), (2, 1))
        self.s.bind("123", w)
        with self.assertRaises(ValueError):
            self.s.reserve("x", "123", 3)
        self.assertTrue(self.s.reserve("x", "123", 2))
        self.assertFalse(self.s.reserve("x", "123", 2))
        self.assertEqual(self.s.get_reserved_codes("x"), ["CODE1", "CODE2"])
        self.assertTrue(self.s.record_delivery("x"))
        self.assertFalse(self.s.record_delivery("x"))
        self.assertNotIn(b"CODE1", self.s.path.read_bytes())

    def test_reject_password_lists(self):
        with self.assertRaises(ValueError):
            self.s.parse_codes(b"username:password")

    def test_dedup(self):
        self.s.toggle("review")
        self.s.set("review:positive", "Thanks")
        self.assertTrue(self.s.put_event("e", "review", {"stars": 5}))
        self.assertFalse(self.s.put_event("e", "review", {"stars": 5}))
        e = Engine(self.s)
        e.tick()
        e.tick()
        self.assertEqual(len(e.due(123)), 1)
        e.ack(123, "review:e")
        self.assertFalse(e.due(123))

    def test_sleep(self):
        self.s.toggle("review")
        self.s.set("review:positive", "Thanks")
        self.s.put_event("e", "review", {"stars": 5})
        e = Engine(self.s)
        e.tick()
        self.s.set("sleep", True)
        self.assertFalse(e.due(1))
        self.s.set("sleep", False)
        self.assertEqual(len(e.due(1)), 1)

    def test_schedule(self):
        self.assertTrue(in_window(datetime(2026, 12, 29, 1, 0, tzinfo=MSK), "23:00", "07:00", [0]))
        self.assertFalse(in_window(datetime(2026, 12, 29, 8, 0, tzinfo=MSK), "23:00", "07:00", [0]))

    def test_review(self):
        self.assertEqual(
            [review_group(x) for x in range(1, 6)],
            ["negative", "negative", "neutral", "positive", "positive"],
        )

    def test_event(self):
        with self.assertRaises(ValueError):
            event_payload("balance", '{"amount_minor":true,"currency":"RUB"}')

    def test_allowlist(self):
        class Fake:
            async def send(self, *a):
                raise AssertionError("unauthorized access")

        b = Bot(self.s, Fake(), {1})
        asyncio.run(
            b.handle(
                {"message": {"from": {"id": 2}, "chat": {"id": 2, "type": "private"}, "text": "/start"}}
            )
        )

    def test_payout_threshold(self):
        self.s.toggle("payout")
        self.s.set("payout_threshold", {"currency": "RUB", "minor": 50000})
        e = Engine(self.s)
        self.s.put_event("a", "balance", {"amount_minor": 50001, "currency": "RUB"})
        e.tick()
        self.s.put_event("b", "balance", {"amount_minor": 60000, "currency": "RUB"})
        e.tick()
        self.assertEqual(len(e.due(1)), 1)

    def test_restart(self):
        self.s.set("payout_method", "card")
        self.assertEqual(Store(self.s.path, self.s.key).get("payout_method"), "card")

    def test_live_home(self):
        self.s.set(
            "funpay_live",
            {
                "connected": True,
                "checked_at": time.time(),
                "snapshot": {"account": "Fixture", "balance": "0 ₽", "observed_at": "fixture"},
            },
        )
        text, _ = render(self.s, "home")
        self.assertIn("Fixture", text)
        self.assertIn("0 ₽", text)
        self.assertIn("FunPay: 🟢 Активен", text)
        self.s.set("funpay_live", {"connected": False})
        self.assertIn("FunPay: 🔴 Неактивен", render(self.s, "home")[0])
