import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet

from pilot.external_orders import allowed, process_one, read_order
from pilot.funpay import PilotError
from pilot.store import Store


class ExternalOrdersTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.s = Store(Path(tmp.name) / "db", Fernet.generate_key())
        self.s.set("account_id", 42)
        self.client = Mock(account={"id": 42, "username": "Fixture"})
        self.now = int(time.time())
        self.flags = {
            "PILOT_READ_ALLOWED": "1",
            "PILOT_BUYER_MESSAGES_ALLOWED": "1",
            "PILOT_SUPPORT_TICKETS_ALLOWED": "1",
        }

    def task(self, plugin, order="A1"):
        self.s.toggle(plugin)
        if plugin == "reminder":
            self.s.set("reminder_template", "test")
        with patch("pilot.store.time.time", return_value=self.now - 90000):
            self.s.put_event("delivered:" + order, "delivered", {"order_id": order})
        self.s.queue(plugin + ":" + order, plugin, self.now - 5, "test")

    def test_permission_required(self):
        self.task("reminder")
        with patch.dict(os.environ, self.flags | {"PILOT_BUYER_MESSAGES_ALLOWED": "0"}):
            self.assertFalse(allowed("reminder"))
            with patch("pilot.external_orders.read_order") as read:
                self.assertFalse(process_one(self.s, self.client, "fixture", 0, self.now))
                read.assert_not_called()

    def test_successful_reminder_deduplicated(self):
        self.task("reminder")
        with (
            patch.dict(os.environ, self.flags),
            patch("pilot.external_orders.read_order", return_value=("paid", "users-42-10")),
            patch("pilot.external_orders.send_reminder", return_value=True) as send,
        ):
            self.assertTrue(process_one(self.s, self.client, "fixture", 0, self.now))
            self.assertFalse(process_one(self.s, self.client, "fixture", 0, self.now))
            send.assert_called_once_with(self.client, "users-42-10", "Заказ #A1\ntest")
        self.assertEqual(self.s.tasks()[0]["state"], "done")
        self.assertEqual(self.s.stats("reminder", self.now), (1, 1))

    def test_ambiguous_result_never_retried(self):
        self.task("support")
        with (
            patch.dict(os.environ, self.flags),
            patch("pilot.external_orders.read_order", return_value=("paid", "users-42-10")),
            patch("pilot.external_orders.send_ticket", side_effect=PilotError("fixture")) as send,
        ):
            with self.assertRaises(PilotError):
                process_one(self.s, self.client, "fixture", 0, self.now)
            self.assertFalse(process_one(self.s, self.client, "fixture", 0, self.now))
            send.assert_called_once()
        self.assertEqual(self.s.tasks()[0]["state"], "unknown")

    def test_closed_order_not_contacted(self):
        self.task("support")
        with (
            patch.dict(os.environ, self.flags),
            patch("pilot.external_orders.read_order", return_value=("closed", "users-42-10")),
            patch("pilot.external_orders.send_ticket") as send,
        ):
            self.assertFalse(process_one(self.s, self.client, "fixture", 0, self.now))
            send.assert_not_called()
        self.assertEqual(self.s.tasks()[0]["state"], "cancelled")

    def test_order_and_chat_must_match_seller(self):
        import json

        item = {"order_uid": "A1", "seller": {"user_id": 42}, "buyer": {"user_id": 10},
                "chat": {"node_name": "users-42-10"}, "status": "paid"}
        with patch("pilot.external_orders.request") as request:
            request.return_value = json.dumps({"status": "SUCCESS", "data": {"A1": item}})
            self.assertEqual(read_order(self.client, "A1"), ("paid", "users-42-10"))
            item["chat"]["node_name"] = "users-42-11"
            request.return_value = json.dumps({"status": "SUCCESS", "data": {"A1": item}})
            with self.assertRaises(PilotError):
                read_order(self.client, "A1")

    def test_support_success_has_real_ticket_id(self):
        self.task("support")
        with (
            patch.dict(os.environ, self.flags),
            patch("pilot.external_orders.read_order", return_value=("paid", "users-42-10")),
            patch("pilot.external_orders.send_ticket", return_value="1234") as send,
        ):
            self.assertTrue(process_one(self.s, self.client, "fixture", 0, self.now))
            self.assertFalse(process_one(self.s, self.client, "fixture", 0, self.now))
            send.assert_called_once()
            self.assertIn("#A1", send.call_args.args[-1])
        self.assertEqual(self.s.tickets()[0]["external_id"], "1234")
        self.assertEqual(self.s.tickets()[0]["status"], "open")
