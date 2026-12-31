import json
import os
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from cryptography.fernet import Fernet

from pilot import connection, market, support, ui
from pilot.funpay import FunPayClient, PilotError, RateLimited, TemporaryError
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

    def test_current_seller_markup_and_ownership(self):
        from pilot import lots
        from pilot.funpay import ProfileError, parse_account

        header = """<body><a class="user-link-dropdown" href="https://funpay.com/users/42/">
                    <div class="user-link-name">Seller</div></a>"""
        group = """<div class="offer"><div class="offer-list-title-container">
          <div class="offer-list-title"><h3><a href="https://funpay.com/lots/7/">Test</a></h3></div>
          <a class="btn btn-default btn-plus" href="https://funpay.com/lots/7/trade">Продажи</a></div>
          <div class="tc showcase-table">
          <a class="tc-item" href="https://funpay.com/lots/offer?id=123"></a>
          <a class="tc-item" data-user="17" href="/lots/offer?id=999"></a>
          <a class="tc-item warning" href="/lots/offer?id=125"></a></div></div>"""
        self.assertEqual(parse_account(header)[0]["id"], 42)
        with self.assertRaises(ProfileError):
            parse_account(header.replace("<body>", """<body data-app-data='{"userId":41}'>"""))
        self.assertFalse(lots.profile_lots(group.replace("7/trade", "2/trade"), 42))
        self.assertFalse(lots.profile_lots(group.replace("btn-plus", "btn-none"), 42))
        self.assertEqual(lots.profile_lots(group, 42), {"123": "7"})
        self.client.account = {"id": 42}
        trade = (
            header
            + """<button class="js-lot-raise" data-game="8" data-node="7"></button>
            <div class="tc showcase-table"><a class="tc-item" data-offer="123"
                href="https://funpay.com/lots/offerEdit?node=7&amp;offer=123"></a></div>"""
        )
        with patch.object(self.client, "_request", side_effect=[header + group, trade, trade]):
            self.client.rating()
            self.assertEqual(lots.raise_target(self.client, "7", self.client.listed), "8")
            self.assertIsNone(lots.raise_target(self.client, "7", {"456": "7"}))

    def test_localized_session_review_count_and_lot_links(self):
        account = json.loads(ACCOUNT)
        account["data"].update(locale="en", is_seller=True)
        del account["data"]["review_count"]
        html = """<body><a class="user-link-dropdown" href="/en/users/42/">
            <div class="user-link-name">Seller</div></a>"""
        profile = (
            html
            + """<div class="profile-header"><h1 class="online mb40"><span class="mr4">Seller</span></h1>
              <div class="profile-header-col-rating"><div class="rating-value"><span class="big">4.97</span> / 5</div>
              <div class="rating-full-count">1 234 reviews</div></div></div>
              <div class="offer"><div class="offer-list-title"><a href="/en/lots/7/">Test</a>
              <a class="btn-plus" href="/en/lots/7/trade">Offers</a></div>
              <a class="tc-item" href="/en/lots/offer?id=123"></a></div>"""
        )
        replies = {
            "https://funpay.com/api/account/get": json.dumps(account),
            "https://funpay.com/en/runner/": '{"objects":[]}',
            "https://funpay.com/en/orders/trade": html + '<h1 class="page-header">My sales</h1>',
            "https://funpay.com/en/users/42/": profile,
            "https://funpay.com/api/catalog/get": '{"status":"SUCCESS","data":{"games":[]}}',
        }
        with (
            patch.object(
                self.client.opener,
                "open",
                side_effect=lambda req, timeout: BytesIO(replies[req.full_url].encode()),
            ),
            patch("pilot.funpay.time.sleep"),
        ):
            snap = connection.fetch(KEY, client=self.client, include_events=True)
        self.assertEqual(snap["rating"], "4.97")
        self.assertTrue(snap["_online"])
        self.assertEqual(snap["review_count"], 1234)
        self.assertEqual(snap["_lots"], {"123": "7"})

    def test_login_redirect_stops_without_following(self):
        from pilot.funpay import SessionMissing, parse_api_account

        with self.assertRaises(SessionMissing):
            parse_api_account('{"status":"UNAUTHORIZED"}')
        with patch.object(
            self.client.opener,
            "open",
            side_effect=HTTPError(
                "https://funpay.com/api/account/get",
                302,
                "",
                {"Location": "https://funpay.com/en/account/login"},
                None,
            ),
        ) as opener:
            with self.assertRaises(SessionMissing):
                self.client.profile()
            opener.assert_called_once()

    def test_support_readback_is_read_only_and_linked(self):
        page = '<div data-ticket-id="77" data-order-id="O1" data-status="pending">closed</div>'
        with patch("pilot.support.request", return_value=page):
            self.assertEqual(support.ticket_state(KEY, "77", "O1"), "pending")
            for number, oid in (("78", "O1"), ("77", "O2"), ("77/../88", "O1")):
                with self.assertRaises(PilotError):
                    support.ticket_state(KEY, number, oid)
        with self.assertRaises(PilotError):
            support.request(None, support.SUPPORT, "/tickets/77", payload=b"change")
        with self.assertRaises(PilotError):
            support.request(None, "https://other.invalid", "/tickets/77")

    def test_only_explicitly_available_money_and_singular_dates(self):
        from pilot.funpay import parse_account_details
        from pilot.profile_stats import age

        account = json.loads(ACCOUNT)
        for value, expected in (("20.50", {"RUB": "20.50"}), (0, {"RUB": "0"}), (-1, None), (True, None)):
            account["data"]["balances"]["RUB"]["available"] = value
            result = parse_account_details(json.dumps(account), 42)
            self.assertEqual(result.get("available_balances"), expected)
            self.assertEqual(result["balances"], {"RUB": "100.20"})
        for value, seconds in (("час назад", 3600), ("неделю назад", 604800), ("минуту назад", 60)):
            self.assertEqual(age(value), (seconds, seconds * 2))

    def test_api_allows_negative_balance_but_never_turns_it_into_available_funds(self):
        from pilot.funpay import parse_account_details

        account = json.loads(ACCOUNT)
        account["data"]["balances"]["RUB"].update(amount="-9.20", available="-1")
        entry = parse_account_details(json.dumps(account), 42)
        self.assertEqual(entry["balances"], {"RUB": "-9.20"})
        self.assertNotIn("available_balances", entry)
        self.assertIn("-9.20 ₽", ui.render("home", entry)[0])

    def test_api_cookie_updates_and_identification_survive_a_profile_refresh(self):
        from email.message import Message
        from urllib.request import BaseHandler
        from urllib.response import addinfourl

        from pilot import __version__

        seen = []

        class FakeHTTPS(BaseHandler):
            handler_order = 50

            def https_open(self, req):
                seen.append(dict((k.lower(), v) for k, v in req.header_items()))
                headers = Message()
                headers.add_header("Set-Cookie", f"session=number-{len(seen)}; Path=/; Secure")
                response = addinfourl(BytesIO(ACCOUNT.encode()), headers, req.full_url, 200)
                response.msg = "OK"
                return response

        client = FunPayClient(KEY)
        client.opener.add_handler(FakeHTTPS())
        with patch("pilot.funpay.time.sleep"):
            for _ in range(3):
                client.profile()
        self.assertEqual(len(seen), 3)
        self.assertEqual(len({entry["user-agent"] for entry in seen}), 1)
        for entry in seen:
            self.assertEqual(entry["funpay-client"], f"FunPay-Pilot/{__version__}")
            self.assertNotIn("Pilot", entry["user-agent"])
            self.assertIn("golden_key=" + KEY, entry["cookie"])
        self.assertIn("session=number-1", seen[1]["cookie"])
        self.assertIn("session=number-2", seen[2]["cookie"])
        self.assertNotIn("session=number-1", seen[2]["cookie"])

    def test_mismatched_account_stops_before_reading_other_sources(self):
        with patch.object(self.client, "_request", return_value=ACCOUNT) as get:
            with self.assertRaises(PilotError):
                connection.fetch(KEY, client=self.client, include_events=True, previous={"id": 12})
            get.assert_called_once_with("/api/account/get")

    def test_api_rejects_malformed_or_non_successful_envelopes_and_paces_next_call(self):
        responses = [
            BytesIO(b'{"status":"UNSUPPORTED","data":{}}'),
            BytesIO(b"<!doctype html>"),
            BytesIO(ACCOUNT.encode()),
            BytesIO(ACCOUNT.encode()),
        ]
        with (
            patch.object(self.client.opener, "open", side_effect=responses) as network,
            patch("pilot.funpay.time.monotonic", return_value=100),
            patch("pilot.funpay.time.sleep") as wait,
            patch("pilot.funpay.random.uniform", return_value=0),
        ):
            for _ in range(2):
                with self.assertRaises(PilotError):
                    self.client.profile()
            self.client.profile()
            self.client.profile()
            self.assertEqual([x.args[0] for x in wait.call_args_list], [5, 10, 1])
            self.assertEqual(network.call_count, 4)

    def test_marketplace_never_retries_an_ambiguous_post_or_accepts_unscoped_visibility(self):
        self.client.account = {"id": 42}
        self.client.csrf = "fresh"
        path = "/trade/tradeLockSettings"
        form = {"userId": 42, "mode": 1, "csrf_token": "fresh"}
        invalid = (
            {**form, "userId": 9},
            {**form, "mode": 2},
            {**form, "mode": True},
            {**form, "csrf_token": "stale"},
            {**form, "extra": 1},
            {"userId": 42, "mode": 1},
        )
        with patch.object(self.client.opener, "open", side_effect=TimeoutError()) as send:
            for payload in invalid:
                with self.assertRaises(PermissionError):
                    self.client._request(path, payload, permission="sleep")
            send.assert_not_called()
            with self.assertRaises(TemporaryError):
                self.client._request(path, form, permission="sleep")
            send.assert_called_once()

    def test_fresh_profile_discards_stale_capabilities_and_private_fields(self):
        info = json.loads(ACCOUNT)
        info["data"].update(is_seller=True, locale="uk")
        with patch.object(self.client, "_request", side_effect=[json.dumps(info), ACCOUNT]):
            self.client.profile()
            self.client.listed = {"123": "1"}
            self.client.online = True
            self.client.orders_confirmed = True
            self.client.review_count = 2
            self.client.profile()
            self.assertIsNone(self.client.listed)
            self.assertIsNone(self.client.is_seller)
            self.assertIsNone(self.client.online)
            self.assertFalse(self.client.orders_confirmed)
            self.assertIsNone(self.client.review_count)
            self.assertEqual(self.client.locale, "")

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
        self.client.csrf = "token"
        for payload in ("{}", '{"error":false}', '{"error":false,"wait":7200,"url":"/verify"}'):
            with patch.object(self.client, "_request", return_value=payload), self.assertRaises(PilotError):
                market.raise_group(self.client, "1", ["2"])
