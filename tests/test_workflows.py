import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet

from pilot import views
from pilot.funpay import parse_account_details
from pilot.store import MSK, Store
from pilot.validation import event_payload, threshold
from pilot.workflows import Engine


def when(day, hour, minute=0):
    return int(datetime(2026, 12, day, hour, minute, tzinfo=MSK).timestamp())


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.s = Store(Path(tmp.name) / "db", Fernet.generate_key())
        self.e = Engine(self.s)
        self.t = when(28, 22)
        self.schedule = {"start": "23:00", "end": "07:00", "days": [0], "enabled": True}

    def reboot(self):
        self.s = Store(self.s.path, self.s.key)
        self.e = Engine(self.s)

    def ids(self, at, admin=1):
        self.e.tick(at)
        return [r["id"] for r in self.e.due(admin, at)]

    def event(self, eid, kind, **payload):
        with patch("pilot.store.time.time", return_value=self.t):
            data = event_payload(kind, json.dumps(payload))
            return self.s.put_event(eid, kind, data)

    def slot(self, eid, section, due, **kw):
        self.event(
            eid,
            "raise_slot",
            section=section,
            available_at=datetime.fromtimestamp(due, MSK).isoformat(),
            **kw,
        )

    def test_midnight_and_manual_override_survive_reboot(self):
        self.e.set_schedule(self.schedule, self.t)
        self.assertFalse(self.s.get("sleep", False))
        self.ids(when(28, 23))
        self.assertTrue(self.s.get("sleep"))
        self.reboot()
        self.ids(when(29, 3))
        self.assertEqual(self.s.get("sleep_seq"), 1)
        self.e.manual_sleep(False, when(29, 4))
        self.reboot()
        self.ids(when(29, 5))
        self.assertFalse(self.s.get("sleep"))
        self.assertEqual(self.s.get("sleep_schedule"), self.schedule)
        self.ids(when(29, 7))
        self.assertFalse(self.s.get("sleep"))
        self.ids(when(29, 23))
        self.assertFalse(self.s.get("sleep"))
        self.assertEqual(self.s.get("sleep_seq"), 2)
        self.assertFalse(self.s.enabled("raise"))

    def test_overdue_reminder_and_section_slots(self):
        self.s.toggle("raise")
        self.e.set_schedule(self.schedule, self.t)
        self.slot("a", "A", self.t + 60)
        self.slot("b", "B", when(28, 23, 10))
        self.slot("inactive", "C", self.t, active=False)
        self.slot("unsupported", "D", self.t, supported=False)
        self.assertFalse(self.ids(self.t))
        first = f"raise:A:{self.t + 60}"
        second = f"raise:B:{when(28, 23, 10)}"
        self.assertEqual(self.ids(self.t + 60), [first])
        self.e.ack(1, first, now=self.t + 60)
        self.reboot()
        self.assertNotIn(second, self.ids(when(29, 1)))
        self.assertTrue(self.s.enabled("raise"))
        self.assertIn(second, self.ids(when(29, 7)))
        self.e.ack(1, second, now=when(29, 7))
        self.assertFalse(any(x.startswith("raise:") for x in self.ids(when(29, 8))))
        self.assertEqual(self.s.stats("raise", when(29, 8)), (1, 2))
        self.assertEqual(len([r for r in self.s.tasks() if r["plugin"] == "raise"]), 2)

    def test_changed_slot_empty_stock_and_disabling_on_pause(self):
        self.s.toggle("raise")
        w = self.s.warehouse("W")
        self.s.bind("11", w)
        self.slot("a1", "A", self.t, lot="11")
        self.assertFalse(self.ids(self.t))
        self.e.manual_sleep(True, self.t)
        self.s.import_codes(w, b"DUMMY")
        self.s.toggle("raise")
        self.e.manual_sleep(False, self.t + 1)
        self.assertFalse(any(x.startswith("raise:") for x in self.ids(self.t + 1)))
        self.s.toggle("raise")
        old = f"raise:A:{self.t}"
        self.assertIn(old, self.ids(self.t + 5))
        self.s.reserve("order", "11", 1)
        self.assertNotIn(old, self.ids(self.t + 10))
        self.slot("a2", "A", self.t + 100, lot="11")
        self.s.import_codes(w, b"DUMMY2")
        self.assertFalse(any(x.startswith("raise:") for x in self.ids(self.t + 50)))
        self.assertIn(f"raise:A:{self.t + 100}", self.ids(self.t + 100))
        self.slot("a3", "A", self.t + 100, active=False)
        self.assertFalse(any(x.startswith("raise:") for x in self.ids(self.t + 101)))

    def test_original_manual_timer_without_catch_up_burst(self):
        self.s.toggle("raise")
        self.s.set("raise_interval", 3)
        self.s.set("raise_due", self.t)
        self.assertEqual(self.ids(self.t + 86400), [f"raise:{self.t}"])
        self.assertEqual(self.s.get("raise_due"), self.t + 86400 + 180)

    def test_review_groups_dedup_and_answered_skip(self):
        self.s.toggle("review")
        self.s.set("review:positive", "yes")
        self.s.set("review:negative", "no")
        for stars in range(1, 6):
            self.event(f"e{stars}", "review", review_id=f"r{stars}", stars=stars)
        self.event("answered", "review", stars=5, answered=True, review_id="a")
        self.event("should-skip", "review", stars=5, review_id="a")
        self.event("double", "review", stars=4, review_id="r4")
        self.assertEqual(set(self.ids(self.t)), {"review:r1", "review:r2", "review:r4", "review:r5"})
        self.reboot()
        self.event("late", "review", stars=4, answered=True, review_id="r4")
        self.assertNotIn("review:r4", self.ids(self.t))
        self.assertEqual(self.s.stats("review", self.t), (4, 4))
        self.s.reset_stats()
        self.event("r1again", "review", stars=1, review_id="r1")
        self.ids(self.t)
        self.assertEqual(self.s.stats("review", self.t), (0, 0))

    def test_order_clock_manual_support_and_cancel(self):
        for plugin in ("support", "reminder"):
            self.s.toggle(plugin)
        self.s.set("reminder_interval", 1)
        self.s.set("reminder_template", "A synthetic draft")
        self.s.set("support_interval", 2)
        self.event("delivered", "delivered", order_id="AB1")
        self.event("delivered2", "delivered", order_id="AB1")
        self.assertFalse(self.ids(self.t + 59))
        # Buyer reminders are never routed to administrator Telegram chats.
        self.assertFalse(self.ids(self.t + 60))
        self.assertFalse(self.ids(self.t + 60, admin=2))
        pending = [r for r in self.s.tasks() if r["id"] == "reminder:AB1"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["message"], "A synthetic draft")
        self.assertEqual(pending[0]["due"], self.t + 60)
        self.assertEqual(self.s.stats("reminder", self.t + 61), (0, 0))
        self.assertFalse(self.s.tickets())
        self.reboot()
        self.assertFalse(self.ids(self.t + 120))
        self.assertEqual(self.s.tickets()[0]["status"], "draft")
        alert = next(t for t in self.s.tasks() if t["id"] == "support:AB1")
        self.assertIn("Прошу проверить заказ #AB1", alert["message"])
        self.assertNotIn("Требуется внимание администратора", alert["message"])
        self.assertEqual(alert["state"], "pending")
        self.s.ticket("AB1", "CASE1")
        self.s.ticket("AB1")
        self.assertFalse(self.s.order_blocked("AB1"))
        self.event("late", "delivered", order_id="AB1")
        self.assertFalse(self.ids(self.t + 500))
        self.assertEqual(len(self.s.tickets()), 1)

    def test_terminal_state_wins_even_if_events_out_of_order(self):
        self.s.toggle("support")
        self.s.toggle("reminder")
        self.s.set("support_interval", 1)
        self.s.set("reminder_interval", 1)
        self.s.set("reminder_template", "text")
        for key in ("confirmed", "cancelled", "disputed"):
            self.event(key, key, order_id=key)
            self.event(key + "-late", "delivered", order_id=key)
        self.assertFalse(any(k.startswith(("support:", "reminder:")) for k in self.ids(self.t + 90)))
        self.assertFalse(self.s.tickets())
        self.event("good", "delivered", order_id="other")
        self.ids(self.t)
        self.event("closed", "confirmed", order_id="other")
        self.assertNotIn("support:other", self.ids(self.t + 140))
        self.assertNotIn("reminder:other", self.ids(self.t + 140))

    def test_currency_dedup_after_reset_reboot_and_recrossing(self):
        self.s.toggle("payout")
        self.s.set("payout_threshold", threshold("5,00 RUB"))
        for eid, value, code in (
            ("x", 700, "EUR"),
            ("a", 499, "RUB"),
            ("b", 500, "RUB"),
            ("c", 600, "RUB"),
        ):
            self.event(eid, "balance", amount_minor=value, currency=code)
        self.assertEqual(self.ids(self.t), ["payout:b"])
        self.e.ack(1, "payout:b")
        self.s.reset_stats()
        self.reboot()
        self.event("same", "balance", currency="RUB", amount_minor=600)
        self.assertFalse(self.ids(self.t))
        self.event("below", "balance", currency="RUB", amount_minor=1)
        self.event("above", "balance", currency="RUB", amount_minor=510)
        self.assertEqual(self.ids(self.t), ["payout:above"])
        self.assertEqual(self.s.stats("payout"), (0, 0))
        for value in ("0 RUB", "1.123 RUB", "Infinity RUB", "500", "3 USD EUR", "-3 EUR", "1e8 RUB"):
            with self.assertRaises(ValueError):
                threshold(value)

    def test_money_preserves_fractional_amounts(self):
        for value, expected in [(None, views.NODATA), ("", views.NODATA), (0, "0 ₽"), ("0.001", "0.001 ₽")]:
            raw = {
                "status": "SUCCESS",
                "data": {"currency": "RUB", "user_id": 4, "balances": {"RUB": {"amount": value}}},
            }
            result = parse_account_details(json.dumps(raw), 4)
            self.assertEqual(views.money(result.get("balance"), "RUB"), expected)
        self.assertEqual(views.money("2 EUR", "RUB"), "2 EUR")
        self.assertEqual(views.money("1 USD 3 EUR", "USD"), views.NODATA)
