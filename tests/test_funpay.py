import unittest

from pilot.funpay import (
    EventPlugins,
    FunPayClient,
    PilotError,
    parse_account,
    parse_chats,
    parse_orders,
)


class ParsersTest(unittest.TestCase):
    def test_account(self):
        html = """<body data-app-data='{"userId":42,"csrf-token":"fixture"}'>
        <a class="user-link-name"><span>Seller</span></a>
        <span class="badge-balance">100 ₽</span></body>"""
        account, csrf = parse_account(html)
        self.assertEqual(account["id"], 42)
        self.assertEqual(account["username"], "Seller")
        self.assertEqual(csrf, "fixture")

    def test_guest(self):
        with self.assertRaises(PilotError):
            parse_account("<body data-app-data='{}'></body>")

    def test_orders(self):
        html = """<a class="tc-item"><div class="tc-order">#ABC</div>
        <div class="order-desc"><div>Test item</div></div>
        <div class="media-user-name">Buyer</div><div class="tc-status">Paid</div>
        <div class="tc-price">20<span>₽</span></div></a>"""
        self.assertEqual(
            parse_orders(html)[0],
            {
                "id": "ABC",
                "title": "Test item",
                "buyer": "Buyer",
                "status": "Paid",
                "price": "20 ₽",
            },
        )

    def test_chats(self):
        html = """<a data-id="10" class="contact-item unread">
        <span class="media-user-name">Buyer</span>
        <span class="contact-item-message">Hello</span>
        <span class="contact-item-time">12:00</span></a>"""
        self.assertEqual(parse_chats(html)[0]["message"], "Hello")
        self.assertTrue(parse_chats(html)[0]["unread"])

    def test_unsafe_key(self):
        with self.assertRaises(PilotError):
            FunPayClient("a;b", "test")

    def test_deduplication(self):
        p = EventPlugins({"reply_templates": {"hello": "Hi"}})
        self.assertEqual(p.update([], []), [])
        chats = [{"id": "10", "message": "Hello", "time": "12:00", "unread": True}]
        orders = [{"id": "ABC", "title": "Test", "status": "Paid"}]
        result = p.update(orders, chats)
        self.assertEqual([x["type"] for x in result], ["new_order", "unread_chat"])
        self.assertEqual(result[1]["reply_draft"], "Hi")
        self.assertEqual(p.update(orders, chats), [])
        orders[0]["status"] = "Closed"
        self.assertEqual(p.update(orders, chats)[0]["type"], "order_status")


if __name__ == "__main__":
    unittest.main()
