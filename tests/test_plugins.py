import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet

from pilot import lots, market, plugins
from pilot.errors import InputError
from pilot.funpay import PilotError, RateLimited
from pilot.inventory import codes
from pilot.orders import parse_order
from pilot.permissions import FLAGS
from pilot.store import Store

NOW = 1800000000
FIXTURE = "synthetic" * 4


def order(oid="A", **kw):
    data = {
        "order_uid": oid,
        "role": "seller",
        "seller": {"user_id": 42},
        "buyer": {"user_id": 9},
        "chat": {"node_name": "users-9-42"},
        "status": "paid",
        "disputed": False,
        "paid_at": datetime.fromtimestamp(NOW - 1, timezone.utc).isoformat(),
        "type_data": {"offer_id": 123, "amount": 1, "auto_delivery": False},
        "section": {"type_id": "lot"},
        "review": None,
    }
    data.update(kw)
    return parse_order(data, oid, 42)


def snapshot(*orders, **other):
    return {
        "id": 42,
        "account": "Seller",
        "observed_at": NOW,
        "_orders": {o.oid: o.state for o in orders},
        "_facts": {o.oid: o.facts() for o in orders},
        **other,
    }


class PluginTest(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {k: "1" for k in FLAGS.values()})
        env.start()
        self.addCleanup(env.stop)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.key = Fernet.generate_key()
        self.s = Store(Path(d.name) / "db", self.key)
        self.s.connect(0, FIXTURE, snapshot())
        self.w = self.s.warehouse("Digital")
        self.s.bind("123", self.w)
        self.s.import_codes(self.w, b"first-synthetic-unit\nsecond-synthetic-unit")
        self.client = Mock(account={"id": 42, "username": "Seller"}, csrf="fixture", listed={"123": "7"})
        self.clock = NOW
        self.enable("delivery")

    def engine(self):
        return plugins.Engine(self.s, self.client, FIXTURE, 1, [7], lambda: self.clock)

    def enable(self, which):
        plugins.toggle(self.s, which, True, self.s.snapshot()[2], NOW - 10)

    def fresh(self, *orders):
        self.s.observe(1, snapshot(*orders), [7])

    def perform(self, which="delivery", target=None, receipt="12"):
        target = target or order()
        with (
            patch("pilot.plugins.read_one", return_value=target),
            patch("pilot.market.prepare_message", return_value=8),
            patch("pilot.market.send_message", return_value=receipt) as send,
        ):
            ok = self.engine().perform(which, target.oid)
            return ok, send

    def test_disabled_plugin_and_source_cancel_inflight_work(self):
        self.fresh(order())
        engine = self.engine()
        plugins.toggle(self.s, "delivery", False, snapshot())
        self.enable("delivery")
        self.assertFalse(engine.allowed("delivery"))
        self.assertFalse(self.perform()[0])  # the previous order is outside the opt-in window
        self.fresh(order("B"))
        with patch.dict(os.environ, {"PILOT_ORDER_DETAILS_ALLOWED": "0"}):
            self.assertFalse(self.engine().allowed("delivery"))
            self.assertTrue(plugins.options(self.s, self.s.snapshot()[2], True)["reasons"]["delivery"])
            self.engine().run()
            self.client._request.assert_not_called()

    def test_sleep_pause_only_and_rotation_after_unsafe_form(self):
        self.s.set("sleep_override", {"baseline": False, "active": True})
        self.s.pset("sleep_manage", False)
        self.assertFalse(self.engine().allowed("sleep"))
        self.s.pset("sleep_manage", True)
        self.engine()
        listed = {"123": "7", "124": "9"}
        first = lots.LotForm("124", True, (("version", "1"),), "9")
        paused = replace(first, active=False)
        with (
            patch("pilot.lots.inspect_lot", side_effect=[PilotError("unsafe"), first, paused]) as read,
            patch("pilot.lots.set_active", side_effect=[paused, first]),
        ):
            with self.assertRaises(PilotError):
                lots.sleep_step(self.s, self.client, [7], True, listed)
            self.assertTrue(lots.sleep_step(self.s, self.client, [7], True, listed))
            self.s.set("sleep_override", None)
            self.engine()
            self.assertTrue(lots.sleep_step(self.s, self.client, [7], False, {}))
            read.assert_called_with(self.client, "124", "9")
            self.assertEqual(self.s.pending_lots(), 0)

    def test_explicit_individual_mode_skips_unsafe_lots_but_stops_on_a_rate_limit(self):
        self.s.pset("sleep_showcase", False)
        self.s.set("sleep_override", {"baseline": False, "active": True})
        self.client.listed = {str(i): "7" for i in range(10, 19)}

        def form(_, lot, section):
            if lot == "10":
                raise PilotError("no version")
            return lots.LotForm(lot, True, (("version", "1"),), section)

        with (
            patch("pilot.lots.inspect_lot", side_effect=form) as inspect,
            patch(
                "pilot.lots.set_active", side_effect=lambda _, item, active: replace(item, active=active)
            ) as change,
        ):
            self.engine()._run("sleep")
            self.assertEqual(inspect.call_count, lots.LOT_BATCH_SIZE)
            self.assertEqual(change.call_count, lots.LOT_BATCH_SIZE - 1)
            inspect.side_effect = RateLimited("120")
            with self.assertRaises(RateLimited):
                self.engine()._run("sleep")
            self.assertEqual(inspect.call_count, lots.LOT_BATCH_SIZE + 1)
            self.assertEqual(change.call_count, lots.LOT_BATCH_SIZE - 1)

    def test_duration_limits_links_and_templates(self):
        self.assertEqual(plugins.parse_option("raise_interval", "2 ч"), 120)
        self.assertEqual(plugins.parse_option("support_interval", "1д"), 1440)
        self.assertEqual(plugins.lot_number("https://funpay.com/lots/offer?id=123"), "123")
        for value in ("https://other.invalid/lots/offer?id=123", "0", "123&x=1", "-123"):
            with self.assertRaises(InputError):
                plugins.lot_number(value)
        for name, value in (
            ("reminder_limit", "1ч"),
            ("support_interval", "1ч"),
            ("raise_interval", "8д"),
            ("unknown_interval", "100"),
            ("review:5", "{unknown}"),
            ("support_template", "x" * 901),
        ):
            with self.assertRaises(InputError):
                plugins.parse_option(name, value)
        plugins.configure(self.s, "support_template", "По заказу #{order_id}")
        self.assertEqual(plugins.message_for(self.s, "support", "ABC"), "По заказу #ABC")
        plugins.configure(self.s, "support_template", "-")
        self.assertEqual(plugins.message_for(self.s, "support", "ABC"), "")

    def test_rebinding_during_chat_check_cannot_change_the_goods(self):
        self.fresh(order())
        replacement = self.s.warehouse("Replacement")
        self.s.import_codes(replacement, b"different-product")

        def move_lot(*args):
            self.s.unbind("123", self.w)
            self.s.bind("123", replacement)
            return 0

        with (
            patch("pilot.plugins.read_one", return_value=order()),
            patch("pilot.market.prepare_message", side_effect=move_lot),
            patch("pilot.market.send_message") as send,
        ):
            self.assertFalse(self.engine().perform("delivery", "A"))
            send.assert_not_called()
        self.assertFalse(self.s.history("delivery"))
        self.assertEqual(sum(d["available"] for d in self.s.warehouses()), 3)

    def test_delivery_receipt_and_dedupe(self):
        self.fresh(order())
        ok, send = self.perform()
        self.assertTrue(ok)
        self.assertEqual(send.call_args.args[3], "Заказ #A\nfirst-synthetic-unit")
        self.assertEqual(self.s.warehouses()[0]["available"], 1)
        self.assertFalse(self.perform()[0])
        self.assertNotIn(b"first-synthetic-unit", self.s.path.read_bytes())
        self.assertEqual(self.s.history("delivery")[0]["ref"], "12")
        self.s.reset_stats()
        self.assertFalse(self.s.counters())
        self.assertFalse(self.perform()[0])
        self.s.delete_warehouse(self.w)
        w = self.s.warehouse("Replacement")
        self.assertEqual(self.s.import_codes(w, b"first-synthetic-unit"), (0, 1))

    def test_parallel_claim_is_atomic(self):
        target = order()
        self.fresh(target)
        engines = [self.engine(), self.engine()]
        with ThreadPoolExecutor(2) as pool:
            result = list(pool.map(lambda e: e._claim("delivery", target), engines))
        self.assertEqual(sum(r is not None for r in result), 1)
        self.assertEqual(self.s.warehouses()[0]["reserved"], 1)
        self.s = Store(self.s.path, self.key)
        self.assertEqual(self.s.recover(), 1)
        self.assertFalse(self.perform()[0])
        self.s.settle_delivery("A", True)
        self.assertEqual(self.s.history("delivery")[0]["state"], "done")
        with self.assertRaises(InputError):
            self.s.settle_delivery("A", True)

    def test_parallel_distinct_orders_take_distinct_units(self):
        orders = [order("A"), order("B")]
        self.fresh(*orders)
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda item: self.engine()._claim("delivery", item), orders))
        self.assertEqual(len({r[1].splitlines()[-1] for r in results}), 2)
        self.assertEqual(self.s.warehouses()[0]["available"], 0)

    def test_ambiguous_never_released(self):
        self.fresh(order())
        with self.assertRaises(PilotError):
            self.perform(receipt=None)
        self.assertEqual(self.s.history("delivery")[0]["state"], "unknown")
        with self.assertRaises(InputError):
            self.s.delete_warehouse(self.w)
        self.assertFalse(self.perform()[0])
        self.s.settle_delivery("A", False)
        self.assertEqual(self.s.warehouses()[0]["available"], 1)
        self.assertFalse(self.perform()[0])

    def test_chat_read_restriction_stops_message_plugins(self):
        self.fresh(order())
        with patch.dict(os.environ, {"PILOT_CHAT_READ_ALLOWED": "0"}):
            self.assertFalse(self.engine().allowed("delivery"))
            self.assertFalse(self.perform()[0])
            self.assertIn("Чтение чата", plugins.pause_reason(self.s, "delivery", self.s.snapshot()[2], True))
        self.assertEqual(self.s.warehouses()[0]["available"], 2)

    def test_deny_unsafe_orders(self):
        self.fresh(order())
        for change in (
            {"state": "cancelled"},
            {"state": "completed"},
            {"disputed": True},
            {"disputed": None},
            {"manual_lot": False},
            {"qty": 2},
            {"seller": "7"},
            {"buyer": "8"},
            {"node": None},
            {"paid_at": NOW - 1000},
            {"lot": "456"},
            {"native_delivery": True},
        ):
            with self.subTest(change=change):
                self.assertFalse(self.perform(target=replace(order(), **change))[0])
        self.assertEqual(self.s.warehouses()[0]["available"], 2)
        self.assertEqual(self.s.history("delivery"), [])

    def test_unavailable_dispute_marker_and_ownership(self):
        self.assertFalse(order(disputed=None).safe_paid)
        self.assertFalse(order(chat={"node_name": "users-9-17"}).safe_paid)
        self.assertFalse(order(status="partially_refunded").safe_paid)
        with self.assertRaises(PilotError):
            order(role="buyer")
        with self.assertRaises(PilotError):
            order(seller={"user_id": 43})
        self.assertFalse(order(disputed=False, dispute={"status": "open"}).safe_paid)

    def test_key_rotation_cancels_claim(self):
        self.fresh(order())
        e = self.engine()
        self.assertTrue(self.s.connect(1, "another", {"id": 99}))
        self.assertFalse(e.perform("delivery", "A"))
        self.assertFalse(self.s.enabled("delivery"))
        self.assertEqual(self.s.warehouses(), [])
        with self.assertRaises(InputError):
            self.s.import_codes(self.w, b"item")
        self.assertTrue(self.s.connect(2, FIXTURE, snapshot(order())))
        self.assertTrue(self.s.enabled("delivery"))
        self.assertEqual(self.s.warehouses()[0]["available"], 2)

    def test_invalid_upload_is_atomic(self):
        for raw in (b"", b"bad\n\nrow", b"\xff\x01", b"password=x", b"x" * 513, b"one\n two", b"x\n" * 5001):
            with self.assertRaises(InputError):
                codes(raw)
        self.assertEqual(self.s.import_codes(self.w, b"\xef\xbb\xbfsku3\r\nsku3\r\n"), (1, 1))
        self.assertEqual(self.s.warehouses()[0]["available"], 3)

    def test_order_changes_while_preparing(self):
        self.fresh(order())
        with (
            patch("pilot.plugins.read_one", side_effect=[order(), order(status="closed")]),
            patch("pilot.market.prepare_message", return_value=9),
            patch("pilot.market.send_message") as send,
        ):
            self.assertFalse(self.engine().perform("delivery", "A"))
            send.assert_not_called()
        self.assertEqual(self.s.warehouses()[0]["reserved"], 0)

    def test_no_permissions_no_network(self):
        self.fresh(order())
        with patch.dict(os.environ, {"PILOT_DELIVERY_ALLOWED": "0"}):
            self.assertFalse(self.engine().perform("delivery", "A"))
            self.client._request.assert_not_called()
            with self.assertRaises(PermissionError):
                market.prepare_message(self.client, order(), "delivery")

    def test_preexisting_order_not_issued(self):
        plugins.toggle(self.s, "delivery", False, snapshot())
        self.fresh(order())
        self.enable("delivery")
        self.assertFalse(self.perform()[0])

    def test_reminder_uses_proven_buyer_after_delivery(self):
        self.fresh(order())
        plugins.configure(self.s, "reminder_template", "Проверьте товар в заказе #{order_id}.")
        plugins.configure(self.s, "reminder_interval", "60")
        plugins.configure(self.s, "reminder_limit", "2")
        self.enable("reminder")
        self.assertFalse(self.perform("reminder")[0])
        plugins.record_manual_delivery(self.s, "A", NOW)
        self.assertFalse(self.perform("reminder")[0])
        self.clock += 3601
        self.assertFalse(self.perform("reminder", replace(order(), disputed=True))[0])
        ok, send = self.perform("reminder")
        self.assertTrue(ok)
        self.assertEqual(send.call_args.args[1].node, "users-9-42")
        self.assertIn("#A", send.call_args.args[3])
        self.assertFalse(self.perform("reminder")[0])
        self.clock += 3601
        self.assertTrue(self.perform("reminder")[0])
        self.clock += 3601
        self.assertFalse(self.perform("reminder")[0])

    def test_support_issued_once(self):
        self.fresh(order())
        self.enable("support")
        self.assertTrue(self.perform()[0])
        with (
            patch("pilot.plugins.read_one", return_value=order()),
            patch("pilot.support.prepare_ticket"),
            patch("pilot.support.send_ticket", return_value="55") as send,
        ):
            self.assertFalse(self.engine().perform("support", "A"))
            self.clock += 172801
            self.assertTrue(self.engine().perform("support", "A"))
            self.assertFalse(self.engine().perform("support", "A"))
            send.assert_called_once()
            self.assertEqual(self.s.history("support")[0]["ref"], "55")
            self.assertEqual(self.s.pget("ticket:A"), "open")

    def test_review_only_new_and_unanswered(self):
        self.fresh(order())
        plugins.configure(self.s, "review:4", "Спасибо за отзыв!")
        self.enable("review")
        review = order(status="closed", review={"rating": 4, "reply": None, "hidden": False})
        self.fresh(review)
        with (
            patch("pilot.plugins.read_one", return_value=review) as read,
            patch("pilot.market.reply", return_value="A") as post,
        ):
            read.return_value = replace(review, replied=True)
            self.assertFalse(self.engine().perform("review", "A"))
            read.return_value = review
            self.assertTrue(self.engine().perform("review", "A"))
            self.assertFalse(self.engine().perform("review", "A"))
            post.assert_called_once_with(self.client, review, "Спасибо за отзыв!")

    def test_threshold_uses_only_available_and_rearms(self):
        plugins.configure(self.s, "payout_threshold", "123,45 RUB")
        plugins.toggle(self.s, "payout", True, snapshot(available_balances={"RUB": "0"}))
        for value in (None, "1", "123.45", "150", "150", "0", "125"):
            other = {"available_balances": {"RUB": value}} if value is not None else {}
            self.s.observe(1, snapshot(balances={"RUB": "900"}, **other), [7])
        self.assertEqual(self.s.counters(), {"payout": 2})
        self.assertEqual(self.s.claim()[1], "available")
        self.assertEqual(self.s.claim()[1], "available")
        self.assertIsNone(self.s.claim())

    def test_review_receipt_must_be_the_sellers_exact_reply(self):
        plugins.configure(self.s, "review:5", "Спасибо!")
        self.enable("review")
        self.engine()
        original = order(status="closed", review={"rating": 5, "hidden": False, "reply": None})
        self.client._request.return_value = json.dumps({"content": "<p>Спасибо!</p>"})
        other = replace(original, replied=True, reply_text="Другой ответ")
        with patch("pilot.market.read_one", return_value=other) as read:
            with self.assertRaises(PilotError):
                market.reply(self.client, original, "Спасибо!")
            read.return_value = replace(other, reply_text="Спасибо!")
            self.assertEqual(market.reply(self.client, original, "Спасибо!"), "A")
            self.assertNotIn("Спасибо!", str(read.return_value))
            self.assertNotIn("Спасибо!", str(read.return_value.facts()))

    def test_sales_flags_and_quantity(self):
        for value in (0, False, {"status": "closed"}):
            self.assertTrue(order(disputed=value).safe_paid)
        for value in (None, "unknown", {"status": "pending"}, -1, True):
            self.assertFalse(order(disputed=value).safe_paid)
        for value, expected in (("2.00", 2), ("3.5", None), ("00", None), ("-1", None)):
            self.assertEqual(order(type_data={"amount": value}).qty, expected)

    def test_runner_flood_response_pauses_without_retry(self):
        self.engine()
        self.client._request.return_value = json.dumps(
            {"response": {"error": "Нельзя отправлять сообщения слишком часто.", "retry_after": 600}}
        )
        with self.assertRaises(RateLimited) as error:
            market.send_message(self.client, order(), "delivery", "unit", 11)
        self.assertEqual(error.exception.retry_after, 600)
        self.client._request.assert_called_once()

    def test_only_new_outbound_receipt_counts(self):
        self.engine()
        msg = {"id": 11, "author": 42, "html": '<div class="chat-msg-text">Заказ #A<br>value</div>'}
        body = {
            "response": {"success": True},
            "objects": [
                {
                    "type": "chat_node",
                    "id": "users-9-42",
                    "data": {"node": {"name": "users-9-42"}, "messages": [msg]},
                }
            ],
        }
        self.client._request.return_value = json.dumps(body)
        self.assertEqual(market.send_message(self.client, order(), "delivery", "Заказ #A\nvalue", 10), "11")
        request = self.client._request.call_args.args[1]
        self.assertEqual(json.loads(request["objects"])[0]["data"], {"last_message": 10})
        self.assertEqual(json.loads(request["request"])["data"]["last_message"], 10)
        self.client._request.return_value = json.dumps(body).replace(
            '"id": "users-9-42"', '"id": "users-7-42"'
        )
        with self.assertRaises(PilotError):
            market.send_message(self.client, order(), "delivery", "Заказ #A\nvalue", 10)
        for change in ({"author": 9}, {"id": 9}, {"html": "other"}):
            self.client._request.return_value = json.dumps(body).replace(
                json.dumps(msg), json.dumps({**msg, **change})
            )
            with self.assertRaises(PilotError):
                market.send_message(self.client, order(), "delivery", "Заказ #A\nvalue", 10)

    def test_raise_wait_and_sleep(self):
        self.enable("raise")
        self.s.set("sleep_override", {"baseline": False, "active": True})
        self.assertFalse(self.engine().raise_one())
        self.s.set("sleep_override", None)
        with (
            patch("pilot.lots.raise_target", return_value="2"),
            patch("pilot.market.raise_group", return_value=(True, 30000, NOW + 36000)) as send,
        ):
            self.assertTrue(self.engine().raise_one())
            self.clock += 31000
            self.assertFalse(self.engine().raise_one())
            self.assertEqual(self.s.counters(), {"raise": 1})
            self.assertEqual(send.call_count, 1)
            self.clock += 6000
            send.return_value = (False, 1200, None)
            self.assertFalse(self.engine().raise_one())
            self.assertEqual(self.s.counters(), {"raise": 1})

    def test_sleep_restores_only_unchanged(self):
        form = lots.LotForm("123", True, (("version", "1"),))
        paused = lots.LotForm("123", False, (("version", "2"),))
        self.s.set("sleep_override", {"baseline": False, "active": True})
        self.engine()
        with (
            patch("pilot.lots.inspect_lot", return_value=paused) as read,
            patch("pilot.lots.set_active") as change,
        ):
            self.assertFalse(lots.sleep_step(self.s, self.client, [7], True, {"123": "7"}))
            change.assert_not_called()
            read.return_value = form
            change.return_value = paused
            self.assertTrue(lots.sleep_step(self.s, self.client, [7], True, {"123": "7"}))
            self.s.set("sleep_override", None)
            self.engine()
            read.return_value = replace(paused, fields=(("version", "3"),))
            lots.sleep_step(self.s, self.client, [7], False, {})
            self.assertEqual(change.call_count, 1)
            self.assertEqual(self.s.pending_lots(), 1)

    def test_unversioned_form_is_rejected(self):
        html = """<body data-app-data='{"userId":42}'><div class="user-link-name">Seller</div>
            <form method="post" action="/lots/offerSave"><input name="csrf_token" value="x">
            <input name="offer_id" value="123"><input type="checkbox" name="active" checked></form>"""
        self.client._request.return_value = html
        with self.assertRaises(PilotError):
            lots.inspect_lot(self.client, "123")
        self.client._request.return_value = html.replace("</form>", '<input name="version" value="1"></form>')
        self.assertTrue(lots.inspect_lot(self.client, "123").active)
