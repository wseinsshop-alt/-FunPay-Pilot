"""Exercise the Telegram poller's real sync path through a local HTTP double."""

import asyncio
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

from pilot import __version__, lots, plugins, settings, ui
from pilot.bot import Bot
from pilot.errors import InputError
from pilot.funpay import AccessDenied, RateLimited, TemporaryError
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
        self.reads = []
        self.listed = True
        self.version = 1
        self.hidden = False
        self.settings_box = True
        self.account_token = "csrf"
        self.page_token = "settings-token"
        self.language = "ru"
        self.seller = True
        self.visibility_error = False
        self.sales_access = True
        self.order_header = ""
        self.page_status = "Оплачен"

    def open(self, request, timeout):
        url = urlsplit(request.full_url)
        if url.scheme != "https" or url.hostname not in {"funpay.com", "support.funpay.com"}:
            raise AssertionError("Unexpected origin")
        assert request.get_header("Funpay-client") == f"FunPay-Pilot/{__version__}"
        assert "Pilot" not in request.get_header("User-agent")
        if url.path.startswith("/api/"):
            assert request.get_header("Accept-language") == "ru"
        self.reads.append(url.path)
        path = url.path
        if self.language != "ru" and not path.startswith("/api/") and url.hostname == "funpay.com":
            assert path.startswith("/" + self.language + "/")
            path = path.removeprefix("/" + self.language)
        if path == "/trade/tradeLockSettings":
            assert request.get_method() == "POST"
            assert request.get_header("X-requested-with") == "XMLHttpRequest"
            assert request.get_header("Referer") == request.full_url.replace(path, "/account/settings")
        body = (request.data or b"").decode()
        if request.get_header("Content-type") == "application/json":
            form = json.loads(body)
        else:
            form = {k: v[0] for k, v in parse_qs(body, keep_blank_values=True).items()}
        reply = self.response(url.hostname, path + ("?" + url.query if url.query else ""), form)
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
                    "is_seller": self.seller,
                    "locale": self.language,
                    "session": {"csrf_token": self.account_token},
                    "balances": {"RUB": {"amount": 90, "available": 40}},
                },
            }
        if path == "/users/42/":
            return PROFILE if self.listed else HEADER
        if path == "/api/catalog/get":
            sections = [
                {"type_id": "lot", "local_id": 7, "name": "Предметы"},
                {"type_id": "chip", "local_id": 7, "name": "Монеты"},
            ]
            return {
                "status": "SUCCESS",
                "data": {"locale": "ru", "games": [{"game_id": 77, "name": "Игра", "sections": sections}]},
            }
        if path == "/account/settings":
            if self.settings_box:
                # The actual trade lock is unrelated to the position of notification settings.
                body = HEADER.replace('"userId":42', f'"userId":42,"csrf-token":"{self.page_token}"')
                return (
                    body
                    + f"""
                <div class="megaswitch"><div class="megaswitch-radio active" data-value="1"></div></div>
                <div class="trade-lock-setting-box" data-user="42">
                  <div class="megaswitch">
                    <div class="megaswitch-radio {"" if self.hidden else "active"}" data-value="0"></div>
                    <div class="megaswitch-radio {"active" if self.hidden else ""}" data-value="1"></div>
                  </div>
                </div>"""
                )
            menu = '<a class="menu-item-trade"><span class="badge">0</span></a>' if self.sales_access else ""
            return (
                HEADER
                + menu
                + f"""
                <div class="setting-list"><div class="setting-group">
                <li class="megaswitch-radio {"" if self.hidden else "active"}" data-value="0"></li>
                <li class="megaswitch-radio {"active" if self.hidden else ""}" data-value="1"></li>
                </div><div class="setting-group"><button class="btn-notice-channel"></button></div></div>"""
            )
        if path == "/trade/tradeLockSettings":
            if form["userId"] != "42" or form["mode"] not in {"0", "1"}:
                raise AssertionError("Wrong scope")
            token = self.page_token if self.settings_box and self.page_token else self.account_token
            assert form == {"userId": "42", "mode": form["mode"], "csrf_token": token}
            self.writes.append(("visibility", form["mode"]))
            if not self.visibility_error:
                self.hidden = form["mode"] == "1"
            return {"success": True}
        if path == "/orders/trade":
            return (
                HEADER
                + '<h1 class="page-header">Мои продажи</h1>'
                + "".join(
                    f'<a class="tc-item" href="/orders/{oid}/"><div class="tc-status">{self.page_status}</div></a>'
                    for oid in self.sales
                )
            )
        if path == "/orders/SALE1234/":
            return HEADER + self.order_header
        if path == "/api/orders/get":
            return {"status": "SUCCESS", "data": {oid: self.sales[oid] for oid in form["order_uids"]}}
        if path == "/lots/7/trade":
            return TRADE
        if path == "/lots/raise":
            assert form["csrf_token"] == self.account_token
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
                obj["data"] = {"seller": 0, "buyer": 0}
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
            return {"objects": [obj], "response": {"success": True}}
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
        self.s.set("next:check" if check else "next:poll", 0)
        self.assertEqual(await self.bot.refresh_account(check=check), "")

    async def test_diagnostics_do_not_delay_plugin_run(self):
        due = int(time.time()) + 85
        self.s.set("next:poll", due)
        await self.sync(check=True)
        self.assertEqual(self.s.get("next:poll"), due)
        self.assertGreater(self.bot.cooldown("check"), 0)
        self.assertFalse(self.market.writes)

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
        # Both the persisted cooldown and the HTTP session honor Retry-After.
        self.bot = Bot(AsyncMock(), self.s, [11])
        await self.sync(check=True)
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
        self.assertIn("закрыть заказ без дополнительных уточнений", ticket[2])
        self.assertEqual(s.warehouses()[0]["delivered"], 1)
        self.assertEqual(s.history("support")[0]["ref"], "12345")
        self.assertEqual(len(self.market.writes), 5)
        self.bot = Bot(AsyncMock(), Store(s.path, s.key), [11])
        await self.sync()
        self.assertEqual(len(self.market.writes), 5)
        self.assertEqual(s.counters()["payout"], 1)
        self.assertNotIn("synthetic-unit", str(s.snapshot()))

    async def test_dispute_on_sales_page_overrides_conflicting_payment(self):
        self.market.sales["D"] = sale("D", 9, int(time.time()))
        self.market.page_status = "Спор"
        await self.sync()
        snap = self.s.snapshot()[2]
        self.assertEqual(snap["_orders"]["D"], "disputed")
        self.assertTrue(snap["_facts"]["D"]["disputed"])
        self.assertEqual(snap["active"], 0)
        self.assertFalse(self.market.writes)

    async def test_missing_dispute_requires_exact_seller_header_before_delivery(self):
        now = int(time.time())
        w = self.s.warehouse("W")
        self.s.import_codes(w, b"synthetic-unit")
        self.s.bind("123", w)
        plugins.toggle(self.s, "delivery", True, self.s.snapshot()[2], now - 60)
        item = sale("SALE1234", 9, now - 1)
        del item["disputed"]
        self.market.sales["SALE1234"] = item
        line = '<h1 class="page-header" data-disputed="0">Заказ #SALE1234 <span>Оплачен</span></h1>'
        for unsafe in (
            line.replace("SALE1234", "OTH12345"),
            line.replace('data-disputed="0"', "") + '<div data-disputed="0">paid</div>',
            line.replace("Оплачен", "Закрыт"),
            line.replace('data-disputed="0"', 'data-disputed="0" data-in-dispute="unknown"'),
        ):
            self.market.order_header = unsafe
            await self.sync()
            self.assertFalse(self.market.writes)
        self.market.order_header = line
        await self.sync()
        await self.sync()
        self.assertEqual(self.market.writes, [("message", "users-9-42", "Заказ #SALE1234\nsynthetic-unit")])

    async def test_sleep_wake_and_read_only_check(self):
        self.s.pset("sleep_showcase", False)  # opt into versioned, per-lot management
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

    async def test_visibility_mode_survives_restart_and_preserves_manual_lot(self):
        self.assertTrue(self.bot.options(11)["showcase"])
        self.s.set("sleep_override", {"baseline": False, "active": True})
        self.market.listed = False
        await self.sync(check=True)
        self.assertFalse(self.market.writes)
        await self.sync()
        self.assertEqual(lots.visibility_state(self.s), "disabled")
        self.s = Store(self.s.path, self.s.key)
        self.bot = Bot(AsyncMock(), self.s, [11])
        await self.sync()
        self.s.set("sleep_override", None)
        await self.sync()
        self.assertEqual(self.s.pending_lots(), 0)
        self.assertFalse(self.market.listed)
        self.assertEqual(self.market.writes, [("visibility", "1"), ("visibility", "0")])

    async def test_pre_hidden_storefront_never_restored(self):
        self.s.pset("sleep_showcase", True)
        self.s.set("sleep_override", {"baseline": False, "active": True})
        self.market.hidden = True
        await self.sync()
        await self.sync()
        self.assertEqual(lots.visibility_state(self.s), "manual")
        self.s.set("sleep_override", None)
        await self.sync()
        self.assertTrue(self.market.hidden)
        self.assertFalse(self.market.writes)
        self.assertFalse(self.s.pending_lots())

    async def test_manual_visibility_change_stops_automatic_writes(self):
        self.s.pset("sleep_showcase", True)
        self.s.set("sleep_override", {"baseline": False, "active": True})
        await self.sync()
        self.market.hidden = False
        await self.sync()
        self.market.hidden = True
        self.s.set("sleep_override", None)
        await self.sync()
        self.assertTrue(self.market.hidden)
        self.assertEqual(self.market.writes, [("visibility", "1")])

    async def test_visibility_requires_seller_and_readback(self):
        self.s.pset("sleep_showcase", True)
        self.s.set("sleep_override", {"baseline": False, "active": True})
        self.market.settings_box = False
        self.market.sales_access = False
        await self.sync()
        self.assertFalse(self.market.writes)
        self.market.sales_access = True
        self.market.visibility_error = True
        await self.sync()
        self.assertEqual(lots.visibility_state(self.s), "unknown")
        self.s.set("sleep_override", None)
        await self.sync()
        self.assertEqual(self.market.writes, [("visibility", "1")])
        self.assertEqual(self.s.pending_lots(), 1)

    async def press(self, text):
        self.bot.api.send.return_value = {"message_id": 100}
        self.bot.api.call.return_value = True
        await self.bot.handle(
            {
                "message": {
                    "from": {"id": 11},
                    "chat": {"id": 11, "type": "private"},
                    "message_id": 7,
                    "text": text,
                }
            }
        )
        return self.bot.api.send.call_args.args[1]

    async def test_telegram_sleep_interrupts_poll_cooldown_and_hides_every_section(self):
        self.market.language = "uk"
        self.bot.connected = True
        self.s.set("sleep_state", False)
        self.s.set("next:poll", int(time.time()) + 600)
        offers = {str(i): str(7 + i % 8) for i in range(1, 352)}
        self.s.refresh(1, {**self.s.snapshot()[2], "_lots": offers})
        plugins.toggle(self.s, "raise", True, self.s.snapshot()[2])
        before = self.s.get("next:poll")
        initial = asyncio.Event()
        settled = asyncio.Event()
        original = self.bot.apply_sleep
        refresh = self.bot.refresh_account

        async def transition():
            await original()
            settled.set()

        async def poll():
            result = await refresh()
            initial.set()
            return result

        with (
            patch.object(self.bot, "apply_sleep", transition),
            patch.object(self.bot, "refresh_account", poll),
        ):
            task = asyncio.create_task(self.bot.monitor())
            try:
                await asyncio.wait_for(initial.wait(), 3)
                await self.press(ui.SETTINGS)
                self.assertIn("все предложения", await self.press(ui.SLEEP))
                self.assertIn("все предложения", await self.press(settings.SLEEP_ON))
                self.assertFalse(self.market.writes)
                await self.press(ui.CONFIRM)
                await asyncio.wait_for(settled.wait(), 5)
                self.assertTrue(self.market.hidden)
                self.assertEqual(self.market.writes, [("visibility", "1")])
                self.assertEqual(self.s.snapshot()[2]["_lots"], offers)
                self.assertNotIn("raise", self.bot.options(11)["active"])
                self.assertIn("Все предложения скрыты", await self.press(settings.SLEEP_STATUS))
                settled.clear()
                await self.press(settings.SLEEP_OFF)
                await self.press(ui.CONFIRM)
                await asyncio.wait_for(settled.wait(), 5)
                self.assertFalse(self.market.hidden)
                self.assertEqual(self.s.pending_lots(), 0)
                self.assertEqual(self.s.get("next:poll"), before)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(
            self.market.reads,
            [
                "/api/account/get",
                "/uk/account/settings",
                "/uk/trade/tradeLockSettings",
                "/uk/account/settings",
            ]
            * 2,
        )
        self.assertEqual(self.market.writes, [("visibility", "1"), ("visibility", "0")])

    async def test_schedule_honors_rate_and_maintenance_even_during_normal_poll_cooldown(self):
        self.s.set("schedule", settings.parse_schedule("23:00 08:00 Пн,Ср"))
        self.s.set("sleep_state", False)
        self.s.set("next:poll", int(time.time()) + 120)
        with patch("pilot.settings.scheduled", return_value=True):
            self.bot.sync_sleep()
            self.assertTrue(self.bot.sleep_wakeup.is_set())
            self.s.set("maintenance_pending", {"time": time.time()})
            await self.bot.apply_sleep()
            self.s.set("maintenance_pending", None)
            self.bot.limit(RateLimited("900"))
            await self.bot.apply_sleep()
            self.assertFalse(self.market.reads)
            self.assertTrue(self.bot.sleep_wakeup.is_set())
            self.s.set("rate_until", 0)
            with patch.dict(os.environ, {"PILOT_PROFILE_ALLOWED": "0"}):
                await self.bot.apply_sleep()
                self.assertTrue(self.market.hidden)
                self.assertFalse(self.bot.sleep_wakeup.is_set())
        with patch("pilot.settings.scheduled", return_value=False):
            self.bot.sync_sleep()
            self.assertTrue(self.bot.sleep_wakeup.is_set())
            await self.bot.apply_sleep()
            self.assertFalse(self.market.hidden)
        self.assertNotIn("/users/42/", self.market.reads)
        self.assertNotIn("/orders/trade", self.market.reads)

    async def test_sleep_rejects_missing_token_non_seller_and_disabled_server(self):
        self.s.set("sleep_override", {"baseline": False, "active": True})
        with patch.dict(os.environ, {"PILOT_SLEEP_LOTS_ALLOWED": "0"}):
            await self.bot.apply_sleep()
            self.assertFalse(self.market.reads)
            self.bot.pages[11] = "sleep"
            self.assertIn("PILOT_SLEEP_LOTS_ALLOWED", self.bot.render(11)[0])
        self.market.seller = False
        await self.bot.apply_sleep()
        self.assertEqual(self.market.reads, ["/api/account/get"])
        self.market.seller = True
        self.market.account_token = self.market.page_token = ""
        await self.bot.apply_sleep()
        self.assertEqual(self.s.pending_lots(), 0)
        self.assertFalse(self.market.writes)
        self.market.account_token = "renewed"
        await self.bot.apply_sleep()
        self.assertTrue(self.market.hidden)

    async def test_read_only_visibility_check_never_claims_an_already_hidden_storefront(self):
        self.bot.pages[11] = "sleep"
        self.market.hidden = True
        self.assertIn("витрина скрыта", await self.press(settings.SLEEP_STATUS))
        await self.press(settings.SLEEP_STATUS)
        self.assertEqual(self.market.reads, ["/api/account/get", "/account/settings"])
        self.assertFalse(self.market.writes)
        self.assertFalse(self.s.pending_lots())
        self.s.set("sleep_override", {"baseline": False, "active": True})
        await self.bot.apply_sleep()
        self.assertEqual(lots.visibility_state(self.s), "manual")
        self.s.set("sleep_override", None)
        await self.bot.apply_sleep()
        self.assertTrue(self.market.hidden)
        self.assertFalse(self.market.writes)

    async def test_sleep_ignores_wrong_owner_ambiguous_disabled_or_locked_controls(self):
        self.s.set("sleep_override", {"baseline": False, "active": True})
        original = self.market.response
        valid = original("funpay.com", "/account/settings", {})
        for html in (
            valid.replace('data-user="42"', 'data-user="17"'),
            valid.replace('"userId":42', '"userId":17'),
            valid.replace("megaswitch-radio active", "megaswitch-radio"),
            valid.replace('class="megaswitch"', 'class="megaswitch megaswitch-disabled"'),
            valid.replace('class="megaswitch"', 'class="megaswitch megaswitch-locked"'),
            valid.replace('data-value="0"', 'data-value="2"'),
            valid + '<div data-user="42" class="trade-lock-setting-box"></div>',
        ):

            def response(host, path, form, settings_html=html):
                return settings_html if path == "/account/settings" else original(host, path, form)

            with patch.object(self.market, "response", side_effect=response):
                await self.bot.apply_sleep()
                self.assertFalse(self.market.writes)
                self.assertFalse(self.s.pending_lots())
        self.assertNotIn("/trade/tradeLockSettings", self.market.reads)

    async def test_sleep_cancelled_between_read_and_post_does_not_create_unknown_result(self):
        self.s.set("sleep_override", {"baseline": False, "active": True})
        original = self.market.response

        def cancel_before_send(host, path, form):
            if path == "/account/settings":
                self.s.set("sleep_override", None)
            return original(host, path, form)

        with patch.object(self.market, "response", side_effect=cancel_before_send):
            await self.bot.apply_sleep()
        self.assertFalse(self.market.writes)
        self.assertFalse(self.s.pending_lots())

    async def test_wake_arriving_during_hide_is_applied_after_verified_response(self):
        self.s.set("sleep_override", {"baseline": False, "active": True})
        self.bot.sync_sleep()
        original = self.market.response

        def wake_during_send(host, path, form):
            if path == "/trade/tradeLockSettings":
                self.s.set("sleep_override", None)
            return original(host, path, form)

        with patch.object(self.market, "response", side_effect=wake_during_send):
            await self.bot.apply_sleep()
        self.bot.sync_sleep()
        self.assertTrue(self.bot.sleep_wakeup.is_set())
        await self.bot.apply_sleep()
        self.assertEqual(self.market.writes, [("visibility", "1"), ("visibility", "0")])
        self.assertFalse(self.s.pending_lots())

    async def test_visibility_ambiguous_request_survives_restart_no_blind_retry(self):
        self.s.set("sleep_override", {"baseline": False, "active": True})
        original = self.market.response

        def disconnected(host, path, form):
            result = original(host, path, form)
            if path == "/trade/tradeLockSettings":
                raise TemporaryError()
            return result

        with patch.object(self.market, "response", side_effect=disconnected):
            await self.bot.apply_sleep()
        self.assertTrue(self.market.hidden)
        self.assertEqual(lots.visibility_state(self.s), "unknown")
        self.s = Store(self.s.path, self.s.key)
        self.bot = Bot(AsyncMock(), self.s, [11])
        await self.sync()
        self.s.set("sleep_override", None)
        await self.bot.apply_sleep()
        self.assertEqual(self.market.writes, [("visibility", "1")])
        self.assertIn(lots.SHOWCASE, plugins.unresolved(self.s, "sleep"))
        with self.assertRaises(InputError):
            self.s.connect(1, "other" * 7, {"id": 91})

    async def test_update_does_not_strand_legacy_lots(self):
        self.s.pset("sleep_showcase", False)
        self.s.set("sleep_override", {"baseline": False, "active": True})
        await self.sync()
        self.assertFalse(self.market.listed)
        # A previous installation using the implicit per-lot default had no preference.
        with self.s.tx() as c:
            c.execute("DELETE FROM preferences WHERE k='fp:42:sleep_showcase'")
        self.bot = Bot(AsyncMock(), Store(self.s.path, self.s.key), [11])
        await self.bot.apply_sleep()
        self.assertTrue(self.market.hidden)
        self.assertEqual(self.s.pending_lots(), 2)
        self.s.set("sleep_override", None)
        await self.bot.apply_sleep()
        self.assertFalse(self.market.hidden)
        self.assertTrue(self.market.listed)
        self.assertEqual(self.s.pending_lots(), 0)
        self.assertEqual(
            self.market.writes,
            [("sleep", "123", False), ("visibility", "1"), ("visibility", "0"), ("sleep", "123", True)],
        )

    async def test_new_sale_still_delivered_while_storefront_hidden(self):
        warehouse = self.s.warehouse("W")
        self.s.import_codes(warehouse, b"one-item")
        self.s.bind("123", warehouse)
        now = int(time.time())
        for plugin in ("raise", "delivery"):
            plugins.toggle(self.s, plugin, True, self.s.snapshot()[2], now - 60)
        self.market.sales["D"] = sale("D", 10, now - 1)
        self.s.set("sleep_override", {"baseline": False, "active": True})
        await self.sync()
        await self.sync()
        self.assertEqual(
            self.market.writes, [("visibility", "1"), ("message", "users-10-42", "Заказ #D\none-item")]
        )
        self.assertEqual(self.s.warehouses()[0]["delivered"], 1)

    async def test_official_unpaid_status_never_triggers_fulfilment_until_first_payment(self):
        warehouse = self.s.warehouse("W")
        self.s.import_codes(warehouse, b"one-item")
        self.s.bind("123", warehouse)
        now = int(time.time())
        plugins.toggle(self.s, "delivery", True, self.s.snapshot()[2], now - 60)
        paid = sale("D", 10, now - 1)
        self.market.sales["D"] = {**paid, "status": "unpaid", "paid_at": None}
        await self.sync()
        self.assertEqual(self.s.snapshot()[2]["_orders"]["D"], "unpaid")
        self.assertFalse(self.market.writes)
        self.market.sales["D"] = paid
        await self.sync()
        await self.sync()
        self.assertEqual(self.market.writes, [("message", "users-10-42", "Заказ #D\none-item")])
        self.assertEqual([x[1] for x in iter(self.s.claim, None)].count("new_order"), 1)

    async def test_catalog_cache_does_not_confuse_lot_with_chip_or_session_with_snapshot(self):
        await self.sync(check=True)
        _, client = self.bot.market_session
        for _ in range(2):
            await self.sync()
            self.assertIs(client, self.bot.market_session[1])
        self.assertEqual(self.market.reads.count("/api/catalog/get"), 1)
        self.bot.pages[11] = "listed"
        self.assertIn("Игра · Предметы", self.bot.render(11)[0])
        self.assertNotIn("Монеты", self.bot.render(11)[0])
        self.assertNotIn(self.market.page_token, str(self.s.snapshot()))
