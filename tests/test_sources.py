import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from cryptography.fernet import Fernet

from pilot import connection, market, support, ui
from pilot.funpay import FunPayClient, PilotError, RateLimited
from pilot.permissions import FLAGS
from pilot.store import Store

KEY = "synthetic" * 4
BODY = """<body data-app-data='{"userId":42}'><div class="user-link-name">Seller</div>"""
ACCOUNT = json.dumps(
    {
        "status": "SUCCESS",
        "data": {
            "user_id": 42,
            "username": "Seller",
            "balances": {"RUB": {"amount": "100.20"}},
            "currency": "RUB",
            "review_count": 3,
            "deal": {"balances": {"RUB": {"amount": 0}}},
            "session": {"csrf_token": "test"},
        },
    }
)
DETAIL = {
    "order_uid": "AX",
    "role": "seller",
    "buyer": {"user_id": 9},
    "seller": {"user_id": 42},
    "chat": {"node_name": "users-9-42"},
    "status": "closed",
    "disputed": False,
    "type_data": {"amount": 1, "offer_id": 123, "auto_delivery": False},
    "section": {"type_id": "lot"},
    "created_at": "2026-12-29T11:00:00Z",
    "review": {"rating": 5, "hidden": False, "reply": None},
}


class Sources(unittest.TestCase):
    def setUp(self):
        grant = patch.dict(
            os.environ,
            {
                **{flag: "1" for flag in FLAGS.values()},
                "PILOT_ORDER_DETAILS_ALLOWED": "1",
                "PILOT_PROFILE_ALLOWED": "1",
                "PILOT_CHAT_READ_ALLOWED": "1",
                "PILOT_BALANCE_LOT_ID": "",
            },
        )
        grant.start()
        self.addCleanup(grant.stop)
        self.client = FunPayClient(KEY, "pilot")
        self.client.write_guard = lambda name: True

    def test_account_full_read(self):
        orders = (
            BODY
            + """<h1 class="page-header">Мои продажи</h1>
          <a class="tc-item"><div class="tc-order">#AX</div><div class="tc-price">14 ₽</div>
          <div class="tc-status text-success">Закрыт</div></a><input type="hidden" name="continue" value="B">"""
        )
        chats = json.dumps(
            {
                "objects": [
                    {
                        "type": "chat_bookmarks",
                        "id": "42",
                        "data": {
                            "html": '<a class="unread contact-item" data-id="99" data-node-msg="37"><div class="contact-item-message">private</div></a>'
                        },
                    }
                ]
            }
        )
        replies = {
            "/api/account/get": ACCOUNT,
            "/orders/trade": orders,
            "/api/orders/get": json.dumps({"status": "SUCCESS", "data": {"AX": DETAIL}}),
            "/users/42/": BODY + '<div class="rating-value">4.8</div>',
            "/runner/": chats,
        }
        with patch.object(self.client, "_request", side_effect=lambda path, *a, **kw: replies[path]):
            snap = connection.fetch(KEY, client=self.client, include_events=True)
        self.assertEqual(snap["_facts"]["AX"]["review"], 5)
        self.assertEqual(snap["completed"], 1)
        self.assertEqual(snap["deal_balances"], {"RUB": "0"})
        self.assertEqual(snap["rating"], "4.8")
        self.assertNotIn("private", json.dumps(snap))
        self.assertNotIn(KEY, json.dumps(snap))
        text, _ = ui.render("home", snap, connected=True, options={"active": {"review", "payout"}})
        self.assertIn("В сделках: 0 ₽", text)
        self.assertIn("Активные плагины: 2", text)
        self.assertIn("Охват статистики", text)
        self.assertEqual(text.count("FunPay:"), 1)
        self.assertNotIn("На странице", text)

    def test_confirmed_empty_sales_and_unrecognized_page(self):
        for html, known in ((BODY + '<h1 class="page-header">Мои продажи</h1>', True), (BODY, False)):
            with patch.object(self.client, "_request", side_effect=[ACCOUNT, html]):
                snap = connection.fetch(KEY, client=self.client)
                if known:
                    self.assertEqual(snap["total"], 0)
                    self.assertEqual(snap["active"], 0)
                else:
                    self.assertNotIn("total", snap)

    def test_event_baseline_gaps_and_dedupe(self):
        with tempfile.TemporaryDirectory() as d:
            s = Store(Path(d) / "db", Fernet.generate_key())
            a = {
                "id": 42,
                "_orders": {"A": "active"},
                "_facts": {"A": {"disputed": False, "review": 0}},
                "_chats": {},
                "rating": "4.0",
                "review_count": 0,
            }
            s.connect(0, KEY, a)
            self.assertIsNone(s.claim())
            s.observe(1, {"id": 42}, [1])
            b = {
                "id": 42,
                "_orders": {"A": "completed", "B": "disputed"},
                "_facts": {"A": {"review": 5}, "B": {"disputed": True}},
                "_chats": {"47": {"unread": True, "fingerprint": "new"}},
                "rating": "4.5",
                "review_count": 1,
            }
            for _ in range(2):
                s.observe(1, b, [1])
            events = []
            while entry := s.claim():
                events.append(entry[1])
            self.assertCountEqual(events, ["closed_order", "dispute", "message", "rating", "review"])

    def test_account_network_limit_and_no_unlisted_routes(self):
        with patch.object(
            self.client.opener, "open", side_effect=HTTPError("test", 429, "", {"Retry-After": "900"}, None)
        ) as op:
            with self.assertRaises(RateLimited) as error:
                self.client.profile()
            self.assertEqual(error.exception.retry_after, 900)
            with self.assertRaises(PilotError):
                self.client._request("/payment")
            self.assertEqual(op.call_count, 1)

    def test_support_ticket_id_and_failure(self):
        from pilot.orders import parse_order

        self.client.account = {"id": 42, "username": "Seller"}
        sale = parse_order({**DETAIL, "status": "paid"}, "AX", 42)
        with patch("pilot.support.request", return_value='{"action":{"url":"/tickets/789"}}') as post:
            self.assertEqual(support.send_ticket(self.client, sale, 10, (None, "token")), "789")
            self.assertIn(b"AX", post.call_args.kwargs["payload"])
        with patch(
            "pilot.support.request", return_value='{"action":{"url":"https://other.invalid/tickets/789"}}'
        ):
            with self.assertRaises(PilotError):
                support.send_ticket(self.client, sale, 10, (None, "token"))

    def test_raise_does_not_infer_success(self):
        self.client.account = {"id": 42}
        for payload in ("{}", '{"error":false}', '{"error":false,"wait":7200,"url":"/verify"}'):
            with patch.object(self.client, "_request", return_value=payload), self.assertRaises(PilotError):
                market.raise_group(self.client, "1", ["2"])
