import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet

from pilot import connection, ui
from pilot.funpay import parse_account
from pilot.store import Store
from pilot.telegram import keyboard


class Core(unittest.TestCase):
    def test_normalize_single_cookie_only(self):
        key = "test" * 8
        self.assertEqual(connection.normalize(f'Golden_Key = "{key}";'), key)
        with self.assertRaises(ValueError):
            connection.normalize(f"golden_key={key}; another=123")

    def test_rotation_reaches_late_orders_without_losing_events(self):
        sales = [str(i) for i in range(320)]
        seen, prev = set(), {}
        for _ in range(8):
            snap = {}
            batch = connection.detail_batch({"new": 0}, {"new": ["active"]}, sales, prev, snap)
            self.assertEqual(batch[0], "new")
            self.assertEqual(len(set(batch)), 100)
            seen.update(batch)
            prev = snap
        self.assertTrue(set(sales) <= seen)

    def test_session_fallback_checks_owner(self):
        from pilot.funpay import FunPayClient, SessionMissing

        client = FunPayClient("fixture" * 4)
        client.account = {"id": 42}
        html = """<body data-app-data='{"userId":42,"csrf-token":"fixture"}'><a class="user-link-name">Fixture</a></body>"""
        with patch.object(client, "_request", return_value=html):
            client.ensure_session()
            self.assertEqual(client.csrf, "fixture")
            client.csrf = ""
            client.account = {"id": 43}
            with self.assertRaises(SessionMissing):
                client.ensure_session()
            self.assertFalse(client.csrf)

    def test_home(self):
        text, rows = ui.render("home")
        self.assertEqual(
            keyboard(rows)["keyboard"],
            [
                [{"text": ui.MENU, "style": "primary"}, {"text": ui.SETTINGS, "style": "primary"}],
                [{"text": ui.REFRESH, "style": "primary"}],
            ],
        )
        self.assertNotIn("Баланс:", text)
        self.assertNotIn("Рейтинг:", text)
        self.assertNotIn("📦 Заказы", text)
        self.assertIn("FunPay: 🔴 Неактивен", text)

    def test_zero_and_escape(self):
        text, _ = ui.render("home", {"balance": 0, "account": "<x>"})
        self.assertIn("Баланс: 0", text)
        self.assertIn("&lt;x&gt;", text)

    def test_categories(self):
        self.assertEqual(len(ui.PLUGINS), 7)
        self.assertEqual(sum(g == "account" for _, g in ui.PLUGINS.values()), 6)

    def test_permission_no_network(self):
        with patch.dict(os.environ, {"PILOT_READ_ALLOWED": "0"}), patch("pilot.connection.FunPayClient") as c:
            with self.assertRaises(PermissionError):
                connection.fetch("synthetic" * 4)
            c.assert_not_called()

    def test_vault(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "db"
            secret = "synthetic" * 4
            s = Store(p, Fernet.generate_key())
            self.assertTrue(s.connect(0, secret, {"id": 42}))
            self.assertFalse(s.connect(0, "other", {"id": 43}))
            self.assertEqual(s.read()[1], secret)
            self.assertNotIn(secret.encode(), p.read_bytes())
            self.assertTrue(s.refresh(1, {"id": 42, "balance": 0}))
            s.disconnect()
            self.assertFalse(s.refresh(1, {"id": 42}))
            self.assertFalse(s.configured())

    def test_profile_fixture(self):
        data = '<body data-app-data=\'{"userId":42,"csrf-token":"fixture"}\'><a class="user-link-name">Fixture</a></body>'
        p, _ = parse_account(data)
        self.assertEqual(p["id"], 42)

    def test_independent_optional_reads(self):
        from pilot.funpay import PilotError

        with (
            patch.dict(os.environ, {"PILOT_READ_ALLOWED": "1"}),
            patch("pilot.connection.FunPayClient") as factory,
        ):
            client = factory.return_value
            client.profile.return_value = {"id": 42, "username": "Fixture", "balance": "0 ₽"}
            client.details.side_effect = PilotError("fixture")
            client.orders.return_value = []
            snap = connection.fetch("synthetic" * 4)
            self.assertNotIn("rating", snap)
            client.rating.assert_not_called()
            self.assertEqual(snap["balance"], "0 ₽")
            client.orders.assert_called_once()
            self.assertNotIn("total", snap)

    def test_api_profile_and_currency_zero(self):
        import json

        from pilot.funpay import FunPayClient

        client = FunPayClient("synthetic" * 4, "fixture")
        data = {
            "status": "SUCCESS",
            "data": {
                "user_id": 42,
                "username": "Fixture",
                "currency": "RUB",
                "balances": {"RUB": {"amount": 0}, "USD": {"amount": "12.50"}},
                "session": {"csrf_token": "fixture"},
            },
        }
        with patch.object(client, "_request", return_value=json.dumps(data)) as read:
            self.assertEqual(client.profile(), {"id": 42, "username": "Fixture"})
            result = client.details()
            self.assertEqual(result["balances"], {"RUB": "0", "USD": "12.50"})
            self.assertNotIn("available_balances", result)
            read.assert_called_once_with("/api/account/get")
        text, _ = ui.render("home", result)
        self.assertIn("Баланс: 0 ₽, 12.50 $", text)

    def test_no_fallback_after_access_denied(self):
        from pilot.funpay import AccessDenied, FunPayClient

        client = FunPayClient("synthetic" * 4, "fixture")
        with patch.object(client, "_request", side_effect=AccessDenied("fixture")) as read:
            with self.assertRaises(AccessDenied):
                client.profile()
            read.assert_called_once_with("/api/account/get")

    def test_offer_balance_is_not_total(self):
        from pilot.funpay import parse_lot_balance

        data = '<body data-app-data=\'{"userId":42}\'><div class="user-link-name">Fixture</div><select name="method" data-balance-total-rub="100" data-balance-rub="0"></select></body>'
        self.assertEqual(
            parse_lot_balance(data, 42), {"balances": {"RUB": "100"}, "available_balances": {"RUB": "0"}}
        )

    def test_dashboard_only_confirmed_fields(self):
        text, rows = ui.render(
            "home",
            {
                "id": 42,
                "account": "Fixture",
                "rating": "",
                "active": 0,
                "balances": {"RUB": "0", "USD": None},
                "currency": "RUB",
                "scope": "page",
            },
            connected=True,
        )
        self.assertIn("🆔 ID: 42", text)
        self.assertIn("Баланс: 0 ₽", text)
        self.assertIn("Активные: 0", text)
        self.assertNotIn("Доступно к выводу:", text)
        self.assertNotIn("Рейтинг:", text)
        self.assertNotIn("Завершённые:", text)
        self.assertNotIn("(нет данных)", text)
        self.assertEqual(rows, [[ui.MENU, ui.SETTINGS], [ui.nav(ui.REFRESH)]])
        self.assertNotIn("Рейтинг", ui.connection_success({"id": 42, "account": "Fixture"}))

    def test_page_statistics_and_missing_fields(self):
        from pilot.profile_stats import page_stats

        rows = [
            {"id": "A", "status": "closed", "date": "2 часа назад", "price": "25 ₽"},
            {"id": "B", "status": "closed", "date": "1 day ago", "price": "5 $"},
            {"id": "C", "status": "refunded", "date": "unknown", "price": ""},
        ]
        stats = page_stats(rows + rows)
        self.assertEqual(stats["completed"]["day"], {"count": 1, "amounts": {"RUB": "25"}})
        self.assertEqual(stats["completed"]["page"]["count"], 2)
        self.assertEqual(stats["cancelled"], {"page": {"count": 1}})
        text, _ = ui.render("home", {"sales_stats": stats}, connected=True)
        self.assertIn("За 24 часа: 1 · 25 ₽", text)
        self.assertIn("Учтено: 2 · 25 ₽, 5 $", text)
        self.assertNotIn("За всё время", text)
