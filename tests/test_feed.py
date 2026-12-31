"""Offline transcript tests for the seller event feed, independent reads and deduplication."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet

from pilot import connection, ui
from pilot.funpay import AccessDenied, PilotError, RateLimited
from pilot.store import Store


def event(oid, kind="paid", role="seller"):
    return {"type": "order." + kind, "order": {"role": role, "order_uid": oid}}


def signal(tag, uid=42):
    return {"type": "events", "id": uid, "data": True, "tag": tag}


def chat(tag, message_id):
    return {
        "type": "chat_bookmarks",
        "id": 42,
        "tag": tag,
        "data": {
            "html": f'<a class="contact-item unread" data-id="7" data-node-msg="{message_id}">'
            '<div class="contact-item-message">private words</div></a>'
        },
    }


class Seller:
    account = {"id": 42, "username": "Seller"}
    csrf = "secret-not-for-snapshot"
    orders_confirmed = True
    more_sales = False
    listed = {}

    def __init__(self):
        self.rows = []
        self.runner = []
        self.objects = []
        self.pages = []
        self.paths = []
        self.batches = []
        self.missing = set()

    def profile(self):
        return self.account

    def orders(self):
        return list(self.rows)

    def rating(self):
        return None

    def details(self):
        return {"available_balances": {"RUB": "0"}}

    def page(self, after, events=(), more=False, expired=False):
        self.pages.append(
            {
                "status": "SUCCESS",
                "data": {
                    "events": list(events),
                    "next_cursor": after,
                    "has_more": more,
                    "cursor_expired": expired,
                },
            }
        )

    def _request(self, path, form=None, *, json_body=None):
        self.paths.append(path)
        if path == "/runner/":
            assert form["csrf_token"] == self.csrf and form["request"] == "false"
            self.objects = json.loads(form["objects"])
            return json.dumps({"objects": self.runner})
        if path.startswith("/api/events/get"):
            item = self.pages.pop(0)
            if isinstance(item, Exception):
                raise item
            return json.dumps(item)
        if path == "/api/orders/get":
            batch = json_body["order_uids"]
            self.batches.append(batch)
            return json.dumps(
                {
                    "status": "SUCCESS",
                    "data": {
                        oid: {
                            "role": "seller",
                            "order_uid": oid,
                            "seller": {"user_id": 42},
                            "buyer": {"user_id": 9},
                            "chat": {"node_name": "users-42-9"},
                            "status": "paid",
                            "is_disputed": 0,
                            "type_data": {"offer_id": 123, "amount": 1, "auto_delivery": False},
                            "section": {"type_id": "lot"},
                            "review": None,
                        }
                        for oid in batch
                        if oid not in self.missing
                    },
                }
            )
        raise AssertionError(path)


class Feed(unittest.TestCase):
    def setUp(self):
        env = patch.dict(
            os.environ,
            {
                "PILOT_READ_ALLOWED": "1",
                "PILOT_CHAT_READ_ALLOWED": "1",
                "PILOT_EVENTS_ALLOWED": "1",
                "PILOT_PROFILE_ALLOWED": "1",
                "PILOT_ORDER_DETAILS_ALLOWED": "1",
                "PILOT_BALANCE_LOT_ID": "",
            },
        )
        env.start()
        self.addCleanup(env.stop)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.store = Store(Path(d.name) / "db", Fernet.generate_key())
        self.c = Seller()

    def poll(self, *signals):
        self.c.runner = list(signals)
        rev, exists, previous = self.store.snapshot()
        snap = connection.fetch(
            "synthetic" * 4,
            client=self.c,
            include_events=True,
            previous=previous,
            blocked=previous.get("_blocked_sources", []),
        )
        if exists:
            self.assertTrue(self.store.observe(rev, snap, [7]))
        else:
            self.assertTrue(self.store.connect(rev, "synthetic" * 4, snap))
        return snap

    def start(self):
        self.c.page("a/+?=", [event("OLD")])
        snap = self.poll(signal("first"), chat("c1", 1))
        self.assertEqual(snap["_orders"], {})
        self.assertEqual(snap["_runner"]["pending"], "first")
        if self.c.orders_confirmed:
            self.c.page("a/+?=")
            snap = self.poll()
            self.assertEqual(snap["_runner"]["events"], "first")
        self.assertIsNone(self.store.claim())
        return snap

    def kinds(self):
        return [r[1] for r in iter(self.store.claim, None)]

    def test_tags_and_cursors_survive_restart_and_chats_are_private(self):
        snap = self.start()
        self.assertNotIn("private words", json.dumps(snap))
        self.assertNotIn(self.c.csrf, json.dumps(snap))
        self.assertEqual(self.c.objects, [{"type": "chat_bookmarks", "id": 42, "tag": "c1"}])
        self.store = Store(self.store.path, self.store.key)
        unchanged = self.poll()
        self.assertEqual(unchanged["_chats"], snap["_chats"])
        self.assertEqual([o["tag"] for o in self.c.objects], ["c1", "first"])
        self.assertEqual(self.c.paths.count("/api/events/get"), 1)
        self.c.page("b", [event("A"), event("B", role="buyer"), event("../X")])
        self.c.rows = [{"id": "A", "status": "active"}]
        active = self.poll(signal("second"), chat("c2", 2))
        self.assertIn("/api/events/get?after=a%2F%2B%3F%3D", self.c.paths)
        self.assertEqual(active["_orders"], {"A": "active"})
        self.assertEqual(active["_facts"]["A"]["disputed"], False)
        self.assertCountEqual(self.kinds(), ["new_order", "message"])
        self.poll(chat("c3", 2))
        self.assertEqual(self.kinds(), [])

    def test_ignore_wrong_account_and_resume_failed_page(self):
        before = self.start()
        self.poll(signal("alien", 123))
        self.c.pages.append(PilotError())
        failed = self.poll(signal("second"))
        self.assertEqual(failed["_runner"]["cursor"], before["_runner"]["cursor"])
        self.assertEqual(failed["_runner"]["pending"], "second")
        self.c.page("b", [event("A")], more=True)
        mid = self.poll(signal("third"))
        self.assertEqual(mid["_runner"]["events"], "first")
        self.assertEqual(self.kinds(), ["new_order"])
        self.c.page("c", [event("A", "closed")])
        done = self.poll()
        self.assertEqual(self.kinds(), ["closed_order"])
        self.assertEqual(done["_runner"]["events"], "second")
        self.assertNotIn("pending", done["_runner"])

    def test_expired_cursor_is_not_a_backlog(self):
        self.start()
        self.c.page("now", [event("OLD")], expired=True)
        snap = self.poll(signal("second"))
        self.assertNotIn("OLD", snap["_orders"])
        self.assertIn("прерывалась", ui.source_report(snap))
        self.assertEqual(self.kinds(), ["system"])
        self.c.page("after-sync", [event("DURING")])
        self.assertEqual(self.poll()["_orders"], {"DURING": "active"})
        self.assertIn("/api/events/get?after=now", self.c.paths)
        self.assertEqual(self.kinds(), ["new_order"])

    def test_restart_discards_event_tag_but_preserves_the_account_cursor(self):
        self.start()
        self.c = Seller()
        self.c.page("b", [event("NEW")])
        snap = self.poll(signal("second"))
        self.assertEqual(self.c.objects[-1], {"type": "events", "id": 42, "tag": ""})
        self.assertIn("/api/events/get?after=a%2F%2B%3F%3D", self.c.paths)
        self.assertEqual(snap["_runner"]["events"], "second")
        self.assertEqual(self.kinds(), ["new_order"])

    def test_rejected_runner_objects_forget_tags_and_require_new_profile(self):
        self.start()
        first = self.poll({**signal("not-a-tag"), "data": False}, {**chat("bad", 1), "data": False})
        self.assertTrue(first["_runner_recheck"])
        self.assertEqual(first["_runner"], {"cursor": "a/+?="})
        self.assertNotIn("_chats", first)
        self.c.page("b")
        with patch.object(self.c, "profile", wraps=self.c.profile) as profile:
            snap = self.poll(signal("clean"), chat("c2", 7))
            profile.assert_called_once()
        self.assertNotIn("_runner_recheck", snap)
        self.assertEqual([x["tag"] for x in self.c.objects], ["", ""])
        self.assertTrue(all("data" not in o for o in self.c.objects))

    def test_pagination_needs_no_runner_signal_and_ignores_unknown_events(self):
        self.start()
        self.c.page("b", [{"type": "future", "order": "not-an-order"}, event("P")], more=True)
        self.poll(signal("second"))
        self.c.page("c", [event("P", "closed")])
        with patch.dict(os.environ, {"PILOT_CHAT_READ_ALLOWED": "0"}):
            self.c.paths.clear()
            snap = self.poll()
        self.assertNotIn("/runner/", self.c.paths)
        self.assertEqual(snap["_runner"], {"events": "second", "cursor": "c", "chats": "c1"})
        self.assertEqual(self.kinds(), ["new_order", "closed_order"])

    def test_chat_bookmarks_use_name_without_numeric_id(self):
        obj = chat("c", 1)
        obj["data"]["html"] = obj["data"]["html"].replace('data-id="7"', 'data-name="users-42-9"')
        snap = self.poll(obj)
        self.assertIn("users-42-9", snap["_chats"])
        self.assertNotIn("private words", str(snap))

    def test_fast_closure_and_refund_not_deliverable(self):
        self.start()
        self.c.page(
            "2",
            [
                event("A"),
                event("A", "closed"),
                event("B", "refunded"),
                event("C", "disputed"),
                event("D", "reopened"),
            ],
        )
        snap = self.poll(signal("next"))
        self.assertEqual(
            snap["_orders"], {"A": "completed", "B": "cancelled", "C": "disputed", "D": "reopened"}
        )
        self.assertNotIn("OLD", snap["_orders"])
        self.assertEqual(snap["total"], 0)
        self.assertCountEqual(self.kinds(), ["new_order", "closed_order", "cancelled_order", "dispute"])
        with self.store.tx(False) as db:
            self.assertEqual(db.execute("SELECT sum(fresh) FROM buyers_orders").fetchone()[0], 0)
        self.store.observe(1, snap, [7])
        self.assertEqual(self.kinds(), [])

    def test_failed_details_and_large_batch_retry(self):
        self.start()
        self.c.page("b", [event(str(n)) for n in range(110)])
        self.c.missing = {"12"}
        first = self.poll(signal("second"))
        self.assertEqual(len(first["_pending_details"]), 11)
        self.assertEqual(len(self.kinds()), 110)
        self.c.missing.clear()
        second = self.poll()
        self.assertEqual(list(map(len, self.c.batches)), [100, 11])
        self.assertEqual(second["_facts"]["12"]["lot"], "123")
        self.assertNotIn("_pending_details", second)
        self.assertEqual(self.kinds(), [])

    def test_rejects_limited_and_denied_without_bypass(self):
        self.start()
        self.c.pages.append(RateLimited("30"))
        with self.assertRaises(RateLimited):
            self.poll(signal("second"))
        forbidden = AccessDenied()
        forbidden.status = 403
        self.c.pages.append(forbidden)
        snap = self.poll(signal("second"))
        self.assertIn("events", snap["_blocked_sources"])
        self.poll(signal("second"))
        self.assertEqual([o["type"] for o in self.c.objects], ["chat_bookmarks"])

    def test_missing_sales_do_not_turn_old_orders_into_new_sales(self):
        self.c.orders_confirmed = False
        self.start()
        self.c.orders_confirmed = True
        self.c.rows = [{"id": "OLD", "status": "active"}]
        self.poll()
        self.assertEqual(self.kinds(), [])
        self.c.rows.append({"id": "NEW", "status": "active"})
        self.c.page("b")
        self.poll()
        self.assertEqual(self.kinds(), ["new_order"])
        self.store.observe(1, {"id": 42, "_orders": {"NEW": "unknown"}}, [7])
        self.poll()
        self.assertEqual(self.kinds(), [])

    def test_key_check_reports_only_observed_sources(self):
        snap = self.start()
        text, _ = ui.render("gold", snap, configured=True, connected=True, read_allowed=True)
        self.assertIn("Лента заказов", text)
        self.assertIn("Доступно к выводу", text.split("⚪")[0])
        self.assertIn("Детали заказов", text.split("⚪")[1])
        self.assertNotIn("c1", text)
        self.assertNotIn("synthetic", text)
