"""The original reader, including its parsers, runs only against in-memory fixtures here."""

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from cryptography.fernet import Fernet

from pilot import adapter
from pilot.funpay import AccessDenied, EventPlugins, FunPayClient, PilotError, TemporaryError
from pilot.store import Store

ACCOUNT = """<body data-app-data='{"userId":42,"csrf-token":"fixture"}'>
<a class="user-link-name">Fixture</a><span class="badge-balance"></span></body>"""
RESULT = ({"id": 42, "username": "Fixture", "balance": ""}, [], [], {})
FAKE = "synthetic" * 4


class AdapterTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.s = Store(Path(tmp.name) / "db", Fernet.generate_key())
        options = patch.dict(os.environ, {"PILOT_READ_ALLOWED": "1", "PILOT_GOLDEN_KEY": ""})
        options.start()
        self.addCleanup(options.stop)

    def test_key_input_and_response_diagnostics(self):
        client = FunPayClient(FAKE, "Offline")
        with patch.object(adapter, "FunPayClient", return_value=client) as factory:
            client.opener.open = Mock(return_value=io.BytesIO(ACCOUNT.encode()))
            adapter.replace_key(self.s, "  golden_key=" + FAKE + ";  ")
            self.assertEqual(factory.call_args.args[0], FAKE)
            self.assertEqual(adapter.load_key(self.s), FAKE)
            for raw, expected in [
                (b"<body></body>", "распознать"),
                (b"""<body data-app-data='{"userId":0}'>""", "сеанс"),
            ]:
                client.opener.open = Mock(return_value=io.BytesIO(raw))
                with self.assertRaises(PilotError) as err:
                    adapter.replace_key(self.s, "x" * 32)
                self.assertIn(expected, adapter.key_failure(err.exception))
                self.assertEqual(adapter.load_key(self.s), FAKE)
            for status in (302, 401, 403, 429):
                client.opener.open = Mock(side_effect=HTTPError(FAKE, status, FAKE, {}, None))
                with self.assertRaises(PilotError) as err:
                    adapter.replace_key(self.s, "x" * 32)
                self.assertIn(str(status), adapter.key_failure(err.exception))
                self.assertNotIn(FAKE, adapter.key_failure(err.exception))
                self.assertEqual(adapter.load_key(self.s), FAKE)
            with self.assertRaises(ValueError):
                adapter.replace_key(self.s, "golden_key=" + FAKE + "; other=x")
            self.assertEqual(adapter.load_key(self.s), FAKE)

    def test_existing_paths_full_data_flow_no_network(self):
        client = FunPayClient(FAKE, "Offline")
        bodies = [
            ACCOUNT,
            '<a class="tc-item info"><div class="tc-order">#A</div></a>',
            json.dumps({"objects": [{"data": {"html": ""}}]}),
            json.dumps(
                {
                    "status": "SUCCESS",
                    "data": {"user_id": 42, "currency": "₽", "balances": {"RUB": {"amount": 0}}},
                }
            ),
            '<span class="rating-value">4,9</span>',
        ]
        client.opener.open = Mock(side_effect=[io.BytesIO(b.encode()) for b in bodies])
        result = adapter.fetch(client, set())
        self.assertEqual(
            [x.args[0].selector for x in client.opener.open.call_args_list],
            ["/", "/orders/trade", "/runner/", "/api/account/get", "/users/42/"],
        )
        self.assertTrue(adapter.observe(self.s, EventPlugins(), result, 0))
        data = self.s.get("funpay_live")["snapshot"]
        self.assertEqual(data["account"], "Fixture")
        self.assertEqual(data["balance"], "0.00 RUB")
        self.assertEqual(data["currency"], "RUB")
        self.assertEqual(data["rating"], "4.9")
        self.assertEqual((data["total"], data["active"], data["scope"]), (1, 1, "page"))
        self.assertNotIn("available", data)

    def test_no_false_zero(self):
        snap = adapter.profile_snapshot(RESULT[0], [], {"rating": None, "balance": ""}, 0)
        self.assertFalse({"total", "balance", "available", "rating"} & snap.keys())
        snap = adapter.profile_snapshot({**RESULT[0], "balance": "0 ₽"}, [], {}, 0)
        self.assertEqual(snap["currency"], "RUB")
        self.assertNotIn("available", snap)

    def test_lost_permission_stops_before_request_or_storage(self):
        with (
            patch.dict(os.environ, {"PILOT_READ_ALLOWED": "0"}),
            patch.object(adapter, "FunPayClient") as client,
        ):
            with self.assertRaises(PilotError):
                adapter.replace_key(self.s, FAKE)
            client.assert_not_called()
        self.assertFalse(adapter.key_configured(self.s))

    def test_staged_key_and_stale_generation(self):
        with patch.object(FunPayClient, "profile", return_value=RESULT[0]):
            adapter.replace_key(self.s, FAKE)
        live = self.s.get("funpay_live")
        self.assertTrue(adapter.active(live))
        with patch.object(FunPayClient, "profile", side_effect=PilotError("no")):
            with self.assertRaises(PilotError):
                adapter.replace_key(self.s, "z" * 32)
        self.assertEqual(adapter.load_key(self.s), FAKE)
        self.assertEqual(self.s.get("funpay_live"), live)
        generation = self.s.get("generation")
        adapter.disconnect(self.s)
        self.assertFalse(adapter.observe(self.s, EventPlugins(), RESULT, generation))
        self.assertFalse(adapter.active(self.s.get("funpay_live")))
        self.assertFalse(adapter.key_configured(self.s))
        with patch.object(FunPayClient, "profile", return_value=RESULT[0]), self.assertRaises(ValueError):
            adapter.replace_key(self.s, "x" * 32, generation)
        self.assertFalse(adapter.key_configured(self.s))
        self.assertNotIn(FAKE.encode(), self.s.path.read_bytes())

    def test_account_isolation_roundtrip(self):
        a, b = RESULT[0], {"id": 21, "username": "Second"}
        with patch.object(FunPayClient, "profile", side_effect=[a, b, a]):
            adapter.replace_key(self.s, FAKE)
            w = self.s.warehouse("Первый")
            self.s.import_codes(w, b"DEMO-TEST")
            self.s.bind("11", w)
            self.s.set("review:positive", "test")
            self.s.toggle("review")
            self.s.queue("r:1", "review", 1, "draft")
            adapter.replace_key(self.s, "b" * 32)
            self.assertFalse(
                self.s.warehouses() or self.s.tasks() or self.s.bindings() or self.s.enabled("review")
            )
            self.assertIsNone(self.s.get("review:positive"))
            self.s.warehouse("Второй")
            self.s = Store(self.s.path, self.s.key)
            adapter.replace_key(self.s, FAKE)
            self.assertTrue(self.s.enabled("review"))
            self.assertEqual(len(self.s.tasks()), 1)
            self.assertEqual(len(self.s.warehouses()), 1)
            self.assertTrue(self.s.reserve("ORDER1", "11", 1))
            self.assertEqual(self.s.get_reserved_codes("ORDER1"), ["DEMO-TEST"])

    def test_invalid_key_paused_once(self):
        adapter.observe(self.s, EventPlugins(), RESULT, 0)
        for _ in range(3):
            adapter.paused(self.s, "Доступ отклонён.", "key")
        self.assertFalse(adapter.active(self.s.get("funpay_live")))
        self.assertEqual(len(self.s.tasks()), 1)
        self.assertEqual(self.s.get("funpay_live")["snapshot"]["account"], "Fixture")

    def test_limit_no_followup_and_optional_failure(self):
        client = FunPayClient(FAKE, "test")
        for code, error in [
            (401, AccessDenied),
            (403, AccessDenied),
            (429, AccessDenied),
            (500, TemporaryError),
        ]:
            client.opener.open = Mock(side_effect=HTTPError("private", code, "err", {}, None))
            with self.assertRaises(error):
                adapter.fetch(client, set())
            self.assertEqual(client.opener.open.call_count, 1)
        client = Mock()
        client.details.side_effect = PilotError()
        client.rating.return_value = "4.3"
        blocked = set()
        self.assertEqual(adapter.fetch(client, blocked)[3], {"rating": "4.3"})
        adapter.fetch(client, blocked)
        self.assertEqual(client.details.call_count, 1)
        client.details.side_effect = AccessDenied()
        with self.assertRaises(AccessDenied):
            adapter.fetch(client, set())
        self.assertEqual(client.rating.call_count, 2)

    def test_chat_dedup_never_stores_content(self):
        plugins = EventPlugins()
        adapter.observe(self.s, plugins, RESULT, 0)
        chat = {"id": "1", "message": "private fixture text", "unread": True, "time": "10:00"}
        for _ in range(2):
            adapter.observe(self.s, plugins, (RESULT[0], [], [chat], {}), self.s.get("generation"))
        self.assertEqual(len(self.s.tasks()), 1)
        self.assertNotIn("private fixture text", str(self.s.tasks()))
