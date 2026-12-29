import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet

from pilot.adapter import key_configured, save_key
from pilot.bot import display_time, render
from pilot.funpay import order_counts, parse_account_details, parse_orders, parse_rating
from pilot.store import Store


class DashboardTests(unittest.TestCase):
    def test_explicit_zero(self):
        data = {
            "status": "SUCCESS",
            "data": {"user_id": 42, "currency": "RUB", "balances": {"RUB": {"amount": 0}}},
        }
        self.assertEqual(
            parse_account_details(json.dumps(data), 42), {"balance": "0.00 RUB", "currency": "RUB"}
        )
        self.assertEqual(parse_account_details(json.dumps(data), 43), {})
        del data["data"]["balances"]["RUB"]["amount"]
        self.assertNotIn("balance", parse_account_details(json.dumps(data), 42))

    def test_order_counts(self):
        html = """
        <a class="tc-item info"><div class="tc-order">#A</div></a>
        <a class="tc-item warning"><div class="tc-order">#B</div></a>
        <a class="tc-item"><div class="tc-order">#C</div><div class="tc-status">Закрыт</div></a>
        <a class="tc-item"><div class="tc-order">#D</div><div class="tc-status">Unknown</div></a>
        """
        rows = parse_orders(html)
        self.assertEqual(
            order_counts(rows + rows),
            {
                "active": 1,
                "completed": 1,
                "cancelled": 1,
                "unknown": 1,
                "total": 4,
            },
        )

    def test_rating_and_time(self):
        self.assertEqual(parse_rating('<span class="rating-value">4,9</span>'), "4.9")
        self.assertEqual(parse_rating('<span class="rating-value">6</span>'), "")
        self.assertEqual(display_time("2026-12-29T00:52:12+00:00"), "29.12.2026 03:52:12 МСК")

    def test_key_buttons(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"PILOT_GOLDEN_KEY": ""}):
            s = Store(Path(tmp) / "db", Fernet.generate_key())
            self.assertFalse(key_configured(s))
            self.assertEqual(render(s, "gold")[1][0][0][0], "➕ Добавить ключ")
            save_key(s, "a" * 32)
            self.assertEqual(render(s, "gold")[1][0][0][0], "🔑 Заменить ключ")
            s.set("funpay_key_cipher", "")
            self.assertEqual(render(s, "gold")[1][0][0][0], "➕ Добавить ключ")
