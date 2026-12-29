import unittest
from decimal import Decimal

from pilot.funpay import parse_orders
from pilot.profile_stats import age_range, page_summary, price_value
from pilot.views import sales_summary


class ProfileStatsTests(unittest.TestCase):
    def test_explicit_dates_and_currency(self):
        self.assertEqual(age_range("2 часа назад"), (7200, 10800))
        self.assertEqual(age_range("1 day ago"), (86400, 172800))
        self.assertIsNone(age_range("вчера"))
        self.assertEqual(price_value("1 200,50 ₽"), ("RUB", Decimal("1200.50")))
        self.assertIsNone(price_value("10"))

    def test_summary_deduplicates_and_marks_unknown(self):
        rows = [
            {"id": "A", "status": "Closed", "date": "2 часа назад", "price": "25 ₽"},
            {"id": "B", "status": "Closed", "date": "1 day ago", "price": "2 $"},
            {"id": "C", "status": "refunded", "date": "unknown", "price": ""},
            {"id": "D", "status": "paid", "date": "1 hour ago", "price": "99 ₽"},
        ]
        result = page_summary(rows + rows)
        self.assertEqual(result["completed"]["total"], 2)
        self.assertEqual(result["completed"]["amounts"], {"RUB": "25", "USD": "2"})
        self.assertEqual(result["completed"]["day"], {"count": 1, "uncertain": 0})
        self.assertEqual(result["completed"]["week"]["count"], 2)
        self.assertEqual(result["cancelled"]["day"]["uncertain"], 1)
        self.assertEqual(result["cancelled"]["unknown_prices"], 1)
        text = sales_summary({"sales_summary": result})
        self.assertIn("загруженная страница", text)
        self.assertIn("25 ₽", text)
        self.assertIn("неполные данные", text)

    def test_date_read_only_when_present(self):
        html = '<a class="tc-item"><div class="tc-order">#A</div><div class="tc-date-left">2 hours ago</div></a>'
        self.assertEqual(parse_orders(html)[0]["date"], "2 hours ago")
