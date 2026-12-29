"""Exercise the Telegram poller's real sync path through a local HTTP double."""

import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from html import escape
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from cryptography.fernet import Fernet

from pilot import plugins
from pilot.bot import Bot
from pilot.funpay import AccessDenied, RateLimited
from pilot.permissions import FLAGS
from pilot.store import Store

HEADER = """<body data-app-data='{"userId":42}'>
<a class="user-link-dropdown" href="/users/42/"><div class="user-link-name">Seller</div></a>"""
PROFILE = (
    HEADER
    + """
<div class="offer"><div class="offer-list-title-container">
<h3 class="offer-list-title"><a href="/lots/7/">Test</a></h3>
<a class="btn btn-plus" href="/lots/7/trade">Мои предложения</a></div>
<a class="tc-item" href="/lots/offer?id=123">Test</a></div>"""
)
TRADE = (
    HEADER
    + """
<button class="js-lot-raise" data-node="7" data-game="77"></button>
<div class="showcase-table"><a class="tc-item" data-offer="123"></a></div>"""
)


def sale(oid, buyer, paid):
    return {
        "order_uid": oid,
        "role": "seller",
        "seller": {"user_id": 42},
        "buyer": {"user_id": buyer},
        "chat": {"node_name": f"users-{buyer}-42"},
        "status": "paid",
        "disputed": False,
        "type_data": {"offer_id": 123, "amount": 1, "auto_delivery": False},
        "section": {"type_id": "lot"},
        "review": None,
        "paid_at": datetime.fromtimestamp(paid, timezone.utc).isoformat(),
    }


class Marketplace:
    """No socket or credentials. Every request must use a known method and URL."""

    def __init__(self):
        self.sales = {}
        self.writes = []
        self.listed = True
        self.version = 1

    def open(self, request, timeout):
        url = urlsplit(request.full_url)
        if url.scheme != "https" or url.hostname not in {"funpay.com", "support.funpay.com"}:
            raise AssertionError("Unexpected origin")
        body = (request.data or b"").decode()
        if request.get_header("Content-type") == "application/json":
            form = json.loads(body)
        else:
            form = {k: v[0] for k, v in parse_qs(body, keep_blank_values=True).items()}
        reply = self.response(url.hostname, url.path + ("?" + url.query if url.query else ""), form)
        return BytesIO((reply if isinstance(reply, str) else json.dumps(reply)).encode())

    def response(self, host, path, form):
        if host == "support.funpay.com":
            if path == "/":
                return """<body data-app-config='{"csrfToken":"csrf"}'>"""
            if path == "/tickets/new/1":
                return '<input name="ticket[_token]" value="ticket">'
            if path == "/tickets/create/1":
                self.writes.append(("support", form["ticket[fields][2]"], form["ticket[comment][body_html]"]))
                return {"action": {"url": "/tickets/12345"}}
            raise AssertionError(path)
        if path == "/api/account/get":
            return {
                "status": "SUCCESS",
                "data": {
                    "user_id": 42,
                    "username": "Seller",
                    "session": {"csrf_token": "csrf"},
                    "balances": {"RUB": {"amount": 90, "available": 40}},
                },
            }
        if path == "/users/42/":
            return PROFILE if self.listed else HEADER
        if path == "/orders/trade":
            return (
                HEADER
                + '<h1 class="page-header">Мои продажи</h1>'
                + "".join(
                    f'<a class="tc-item" href="/orders/{oid}/"><div class="tc-status">Оплачен</div></a>'
                    for oid in self.sales
                )
            )
        if path == "/api/orders/get":
            return {"status": "SUCCESS", "data": {oid: self.sales[oid] for oid in form["order_uids"]}}
        if path == "/lots/7/trade":
            return TRADE
        if path == "/lots/raise":
            self.writes.append(("raise", form["node_id"], form["game_id"]))
            return {"error": False, "wait": 14400}
        if path == "/orders/review":
            oid = form["orderId"]
            self.writes.append(("review", oid, form["text"]))
            self.sales[oid]["review"]["reply"] = form["text"]
            return {"content": "<p>" + escape(form["text"]) + "</p>"}
        if path == "/runner/":
            obj = json.loads(form["objects"])[0]
            if obj["type"] == "orders_counters":
                assert form["request"] == "false"
                return {"objects": [obj]}
            if obj["type"] == "chat_bookmarks":
                obj["data"] = {"html": ""}
                return {"objects": [obj]}
            node = obj["id"]
            action = json.loads(form["request"])
            messages = []
            if action:
                content = action["data"]["content"]
                self.writes.append(("message", node, content))
                messages.append(
                    {
                        "author": 42,
                        "id": 9,
                        "html": '<div class="chat-msg-text">'
                        + escape(content).replace("\n", "<br>")
                        + "</div>",
                    }
                )
            obj["data"] = {"node": {"name": node}, "messages": messages}
            return {"objects": [obj], "response": {}}
        if path == "/lots/offerEdit?node=7&offer=123":
            return (
                HEADER
                + f"""
                <form method="post" action="/lots/offerSave">
                <input name="offer_id" value="123"><input name="node_id" value="7">
                <input name="version" value="{self.version}"><input name="csrf_token" value="test">
                <input name="active" type="checkbox" {"checked" if self.listed else ""}>
                <input name="price" value="50"></form>"""
            )
        if path == "/lots/offerSave":
            self.listed = form["active"] == "on"
            self.version += 1
            self.writes.append(("sleep", form["offer_id"], self.listed))
            return {"error": False}
        raise AssertionError(path)


class FullSync(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.market = Marketplace()
        for context in (
            patch.dict(
                os.environ,
                {
                    **dict.fromkeys(FLAGS.values(), "1"),
                    "PILOT_BALANCE_LOT_ID": "",
                    "PILOT_ORDER_DETAILS_ALLOWED": "1",
                    "PILOT_PROFILE_ALLOWED": "1",
                    "PILOT_CHAT_READ_ALLOWED": "1",
                },
            ),
            patch("pilot.funpay.build_opener", return_value=self.market),
            patch("pilot.support.build_opener", return_value=self.market),
            patch("pilot.funpay.time.sleep"),
        ):
            context.start()
            self.addCleanup(context.stop)
        self.s = Store(Path(directory.name) / "db", Fernet.generate_key())
        self.s.connect(0, "test" * 7, {"id": 42, "account": "Seller", "_orders": {}})
        self.bot = Bot(AsyncMock(), self.s, [11])

    async def sync(self, check=False):
        self.s.set("next:poll", 0)
        self.assertEqual(await self.bot.refresh_account(check=check), "")

    async def test_online_sleep_interval_and_stop(self):
        await self.sync(check=True)
        self.s.set("sleep_override", {"baseline": False, "active": True})
        plugins.toggle(self.s, "online", True, self.s.snapshot()[2])
        await self.bot.online_tick()
        self.assertTrue(self.s.pget("online_last"))
        with patch.object(self.market, "open") as network:
            await self.bot.online_tick()
            self.s.pset("online_due", 0)
            plugins.toggle(self.s, "online", False, self.s.snapshot()[2])
            await self.bot.online_tick()
            network.assert_not_called()
        self.assertFalse(self.market.writes)

    async def test_online_respects_retry_after_and_denial(self):
        await self.sync(check=True)
        plugins.toggle(self.s, "online", True, self.s.snapshot()[2])
        with patch.object(self.market, "open", side_effect=RateLimited("600")) as network:
            await self.bot.online_tick()
            self.assertGreater(self.s.get("rate_until"), time.time() + 590)
            self.s.pset("online_due", 0)
            await self.bot.online_tick()
            network.assert_called_once()
        self.s.set("rate_until", 0)
        with patch.object(self.market, "open", side_effect=AccessDenied()) as network:
            await self.bot.online_tick()
            self.assertTrue(self.s.pget("denied:online"))
            self.s.pset("online_due", 0)
            await self.bot.online_tick()
            network.assert_called_once()

    async def test_online_rejects_mismatched_response(self):
        await self.sync(check=True)
        plugins.toggle(self.s, "online", True, self.s.snapshot()[2])
        with patch.object(self.market, "response", wraps=self.market.response) as response:
            await self.bot.online_tick()
            self.assertTrue(self.s.pget("online_last"))
            self.s.pset("online_due", 0)
            response.return_value = {"objects": [{"type": "orders_counters", "id": "900"}]}
            await self.bot.online_tick()
            self.assertTrue(self.s.pget("online_error"))
            self.assertNotIn("online", self.bot.options(11)["active"])
        self.s.pset("online_due", 0)
        await self.bot.online_tick()
        self.assertIn("online", self.bot.options(11)["active"])

    async def test_complete_cycle_is_idempotent(self):
        now = int(time.time())
        orders = self.market.sales
        orders.update(R=sale("R", 9, now - 240000), S=sale("S", 8, now - 240000), M=sale("M", 7, now - 8000))
        await self.sync(check=True)
        self.assertFalse(self.market.writes)
        s = self.s
        plugins.record_manual_delivery(s, "S", now - 200000)
        plugins.record_manual_delivery(s, "M", now - 5000)
        w = s.warehouse("Digital")
        s.import_codes(w, b"synthetic-unit\n")
        s.bind("123", w)
        for option, value in {
            "review:5": "Спасибо, {order_id}!",
            "reminder_template": "Проверьте #{order_id}",
            "reminder_interval": "1ч",
            "payout_threshold": "40 RUB",
            "support_template": "Пример <{order_id}>",
        }.items():
            plugins.configure(s, option, value)
        for name in plugins.PLUGINS:
            plugins.toggle(s, name, True, s.snapshot()[2], now - 60)
        orders["R"].update(status="closed", review={"rating": 5, "reply": None, "hidden": False})
        orders["D"] = sale("D", 10, now - 1)
        await self.sync()
        self.assertEqual(s.counters(), {**dict.fromkeys(plugins.PLUGINS.keys() - {"online"}, 1), "manual": 2})
        self.assertIn(("message", "users-10-42", "Заказ #D\nsynthetic-unit"), self.market.writes)
        self.assertIn(("message", "users-7-42", "Проверьте #M"), self.market.writes)
        self.assertIn(("review", "R", "Спасибо, R!"), self.market.writes)
        self.assertIn(("raise", "7", "77"), self.market.writes)
        ticket = next(write for write in self.market.writes if write[0] == "support")
        self.assertEqual(ticket[1], "S")
        self.assertIn("&lt;S&gt;", ticket[2])
        self.assertEqual(s.warehouses()[0]["delivered"], 1)
        self.assertEqual(s.history("support")[0]["ref"], "12345")
        self.assertEqual(len(self.market.writes), 5)
        self.bot = Bot(AsyncMock(), Store(s.path, s.key), [11])
        await self.sync()
        self.assertEqual(len(self.market.writes), 5)
        self.assertEqual(s.counters()["payout"], 1)
        self.assertNotIn("synthetic-unit", str(s.snapshot()))

    async def test_sleep_wake_and_read_only_check(self):
        self.s.set("sleep_override", {"baseline": False, "active": True})
        await self.sync(check=True)
        self.assertFalse(self.market.writes)
        await self.sync()
        self.assertEqual(self.s.pending_lots(), 1)
        await self.sync()
        self.s.set("sleep_override", None)
        await self.sync()
        self.assertEqual(self.s.pending_lots(), 0)
        self.assertEqual(self.market.writes, [("sleep", "123", False), ("sleep", "123", True)])
