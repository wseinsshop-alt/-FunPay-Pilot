import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet

from pilot import branding, ui
from pilot import settings as cfg
from pilot.store import Store


class Settings(unittest.TestCase):
    def test_schedule_midnight(self):
        s = cfg.parse_schedule("23:00 08:00 Пн,Ср")
        self.assertTrue(cfg.scheduled(s, datetime(2026, 12, 28, 23, 30, tzinfo=cfg.MSK)))
        self.assertTrue(cfg.scheduled(s, datetime(2026, 12, 29, 7, 30, tzinfo=cfg.MSK)))
        self.assertFalse(cfg.scheduled(s, datetime(2026, 12, 29, 8, 0, tzinfo=cfg.MSK)))
        self.assertFalse(
            cfg.sleeping(
                s, {"active": False, "baseline": True}, datetime(2026, 12, 29, 7, 30, tzinfo=cfg.MSK)
            )
        )
        with self.assertRaises(ValueError):
            cfg.parse_schedule("24:00 08:00 каждый день")

    def test_events_no_baseline_and_diff(self):
        old = {"id": 42, "_orders": {"A": "active"}, "balances": {"RUB": "0"}}
        new = {"id": 42, "_orders": {"A": "completed", "B": "active"}, "balances": {"RUB": "2"}}
        self.assertFalse(cfg.events({}, new))
        self.assertEqual({k for k, _ in cfg.events(old, new)}, {"closed_order", "new_order", "balance"})
        self.assertFalse(cfg.events(new, new))

    def test_store_restart_and_notices(self):
        with tempfile.TemporaryDirectory() as d:
            key = Fernet.generate_key()
            p = Path(d) / "db"
            s = Store(p, key)
            s.set_notices(1, ["balance"], False)
            s.set("schedule", cfg.parse_schedule("23:00 08:00 будни"))
            self.assertTrue(s.connect(0, "synthetic" * 4, {"id": 42}))
            self.assertTrue(s.refresh(1, {"id": 42}, [("balance", "fixture")], [1, 2]))
            s = Store(p, key)
            self.assertFalse(s.notice(1, "balance"))
            self.assertEqual(s.claim(), (2, "balance", "fixture"))
            self.assertIsNone(s.claim())
            self.assertEqual(s.get("schedule")["days"], list(range(5)))
            s.offset(100)
            s.factory_reset()
            self.assertFalse(s.configured())
            self.assertIsNone(s.get("schedule"))
            self.assertEqual(s.offset(), 100)

    def test_ui_no_duplicate_active(self):
        self.assertNotIn("Активен", ui.connection_success({"id": 42, "account": "Fixture"}))
        text, _ = ui.render("settings", options={"sleep": True})
        self.assertIn("Спящий режим: 🟢 Включён", text)
        text, rows = ui.render("notices", options={"notices": {"balance": False}})
        self.assertIn("💰 Изменение баланса — 🔴", text)
        self.assertIn("недоступно", text)
        self.assertIn(cfg.ALL_ON, ui.values(rows))


class Branding(unittest.IsolatedAsyncioTestCase):
    async def test_branding_partial_missing_avatar(self):
        with tempfile.TemporaryDirectory() as d:
            s = Store(Path(d) / "db", Fernet.generate_key())
            api = AsyncMock()
            api.call.side_effect = [
                {"name": "Old"},
                {"description": "Old desc"},
                True,
                {"name": branding.NAME},
                True,
                {"description": branding.description("Fixture")},
            ]
            with patch.object(branding, "avatar", return_value=None):
                note = await branding.apply(api, s, "Fixture")
            self.assertIn("✅ Название", note)
            self.assertIn("⚠️ Аватарка", note)
            self.assertEqual(s.get("branding_original")["name"], "Old")

    async def test_manual_sleep_and_notice_buttons_use_current_state(self):
        from pilot.bot import Bot

        with tempfile.TemporaryDirectory() as d:
            s = Store(Path(d) / "db", Fernet.generate_key())
            api = AsyncMock()
            api.send.return_value = {"message_id": 123}
            api.call.return_value = True
            b = Bot(api, s, [1])
            b.pages[1] = "sleep"

            def update(text):
                return {
                    "message": {
                        "from": {"id": 1},
                        "chat": {"id": 1, "type": "private"},
                        "text": text,
                        "message_id": 99,
                    }
                }

            await b.handle(update(cfg.SLEEP_ON))
            await b.handle(update(ui.CONFIRM))
            self.assertTrue(b.options(1)["sleep"])
            await b.handle(update(cfg.SLEEP_OFF))
            self.assertIn(1, b.dialogs)
            await b.handle(update(ui.CONFIRM))
            self.assertFalse(b.options(1)["sleep"])
            b.pages[1] = "notices"
            await b.handle(update(cfg.ALL_OFF))
            self.assertFalse(s.notice(1, "balance"))
            await b.handle(update(cfg.NOTICES["balance"]))
            self.assertTrue(s.notice(1, "balance"))
