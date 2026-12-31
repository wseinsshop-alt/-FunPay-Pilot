import asyncio
import hashlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet

from pilot import branding, ui
from pilot import plugin_ui as pu
from pilot import settings as cfg
from pilot.bot import Bot
from pilot.funpay import AccessDenied, RateLimited
from pilot.permissions import FLAGS
from pilot.store import Store
from pilot.telegram import Telegram, TelegramError, multipart_photo

SECRET = "synthetic" * 4
SNAP = {"id": 42, "account": "Seller", "observed_at": 1800000000, "_orders": {}}


class DialogTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        env = patch.dict(os.environ, {**{k: "1" for k in FLAGS.values()}, "PILOT_KEY_CHAT": "1"})
        env.start()
        self.addCleanup(env.stop)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.s = Store(self.root / "db", Fernet.generate_key())
        self.api = AsyncMock()
        self.api.call.return_value = True
        self.api.send.side_effect = ({"message_id": i} for i in range(500, 700))
        self.b = Bot(self.api, self.s, [1, 2])
        self.sequence = 0

    def connect(self):
        self.s.connect(0, SECRET, SNAP)
        self.b.connected = True

    async def press(self, text, uid=1, num=None, **message):
        self.sequence += 1
        await self.b.handle(
            {
                "update_id": num or self.sequence,
                "message": {
                    "from": {"id": uid},
                    "chat": {"id": uid, "type": "private"},
                    "message_id": self.sequence,
                    "text": text,
                    **message,
                },
            }
        )
        return self.api.send.call_args.args[1] if self.api.send.called else ""

    async def test_every_plugin_round_trip_and_restart(self):
        snap = dict(SNAP, _lots={"123": "7"}, available_balances={"RUB": "120"})
        self.s.connect(0, SECRET, snap)
        self.b.connected = True
        config = {
            "online": [],
            "raise": [pu.INTERVAL, "4ч"],
            "review": ["5 ⭐", "Спасибо за отзыв о заказе {order_id}!"],
            "reminder": [pu.INTERVAL, "2ч", pu.LIMIT, "3", pu.TEMPLATE, "Проверьте заказ #{order_id}"],
            "support": [pu.INTERVAL, "2д", pu.TEMPLATE, "Подробности по #{order_id}"],
            "payout": [pu.THRESHOLD, "100 RUB", pu.BALANCE_LOT, "https://funpay.com/lots/offer?id=123"],
            "delivery": [pu.WAREHOUSES, pu.ADD_DEPOT, "Коды", pu.UPLOAD, "1"],
        }
        for name, (label, group) in ui.PLUGINS.items():
            with self.subTest(plugin=name):
                for key in ("/start", ui.MENU, ui.SALES if group == "sales" else ui.ACCOUNT, label):
                    await self.press(key)
                self.assertIn(pu.ENABLE, ui.values(self.b.render(1)[1]))
                for key in config[name]:
                    await self.press(key)
                if name == "delivery":
                    self.api.download_txt.return_value = b"demo-good\n"
                    await self.press(None, document={"file_id": "id"})
                    await self.press(pu.BIND)
                    await self.press("1 https://funpay.com/lots/offerEdit?node=7&offer=123")
                    await self.press(ui.BACK)
                if name in {"review", "support", "reminder"}:
                    self.assertIn("DEMO123", await self.press(pu.PREVIEW))
                if name in {"delivery", "raise"}:
                    self.assertIn("#123", await self.press(pu.MY_LOTS))
                    await self.press(ui.BACK)
                    self.assertEqual(self.b.pages[1], name)
                await self.press(pu.ENABLE)
                self.assertFalse(self.s.enabled(name))
                await self.press(ui.CONFIRM)
                self.assertTrue(self.s.enabled(name))
                if name == "online":
                    self.assertIn("ожидание ответа", self.b.render(1)[0])
                    self.assertNotIn("online", self.b.options(1)["active"])
                else:
                    self.assertIn("🟢 Работает", self.b.render(1)[0])
                if name != "online":
                    await self.press(pu.HISTORY)
                    self.assertEqual(self.b.pages[1], "history")
                    await self.press(ui.BACK)
                self.assertEqual(self.b.pages[1], name)
                await self.press(pu.DISABLE)
                self.assertFalse(self.s.enabled(name))
                await self.press(pu.ENABLE)
                await self.press(ui.CONFIRM)
        self.assertIn("Активные плагины: 6", await self.press("/start"))
        self.s.pset("online_last", int(time.time()))
        self.assertIn("Активные плагины: 7", await self.press("/start"))
        reopened = Store(self.root / "db", self.s.key)
        bot = Bot(self.api, reopened, [1])
        bot.connected = True
        self.assertEqual(bot.options(1)["active"], set(ui.PLUGINS))
        self.assertEqual(reopened.pget("reminder_interval"), 120)
        self.assertEqual(reopened.pget("support_interval"), 2880)
        self.assertEqual(reopened.pget("balance_lot"), "123")
        self.assertEqual(reopened.bindings(), {"123": 1})
        self.assertNotIn("demo-good", str(self.api.send.call_args_list))
        await self.press(ui.MENU)
        self.assertIn(pu.STOP_ALL, ui.values(self.b.render(1)[1]))
        await self.press(pu.STOP_ALL)
        self.assertFalse(any(self.s.enabled(name) for name in ui.PLUGINS))
        self.assertEqual(self.s.bindings(), {"123": 1})
        self.assertEqual(self.s.pget("reminder_limit"), 3)
        self.assertNotIn(pu.STOP_ALL, ui.values(self.b.render(1)[1]))

    async def test_paused_plugin_can_be_stopped_and_checked(self):
        self.connect()
        self.b.pages[1] = "payout"
        self.assertIn("Порог", await self.press(pu.ENABLE))
        self.assertNotIn(1, self.b.dialogs)
        await self.press(pu.THRESHOLD)
        await self.press("10 USD")
        await self.press(pu.ENABLE)
        self.assertIn("На паузе", await self.press(ui.CONFIRM))
        self.s.refresh(1, dict(SNAP, _blocked_sources=["order_details", "chats"], _chat_blocked=True))
        good = dict(SNAP, available_balances={"USD": "0"})
        with (
            patch("pilot.connection.fetch", return_value=good) as fetch,
            patch("pilot.plugins.Engine.run") as run,
        ):
            self.assertIn("Работает", await self.press(pu.CHECK))
            self.assertFalse(fetch.call_args.kwargs["blocked"])
            self.assertFalse(fetch.call_args.kwargs["chat_blocked"])
            run.assert_not_called()
        self.b.connected = False
        self.assertIn("Выключен", await self.press(pu.DISABLE))
        self.assertFalse(self.s.enabled("payout"))

    async def test_starter_template_requires_confirmation(self):
        self.connect()
        for name, field in (("review", "review:5"), ("reminder", "reminder_template")):
            self.b.pages[1] = name
            await self.press(pu.ENABLE)
            self.assertFalse(self.s.pget(field))
            await self.press(ui.CANCEL)
            self.assertFalse(self.s.enabled(name))
            await self.press(pu.ENABLE)
            await self.press(ui.CONFIRM)
            self.assertTrue(self.s.pget(field))
            self.assertTrue(self.s.enabled(name))

    async def test_sleep_modes_and_schedule(self):
        self.connect()
        for key in (
            ui.SETTINGS,
            ui.SLEEP,
            cfg.PAUSE_ONLY,
            cfg.SCHEDULE,
            cfg.EDIT_SCHEDULE,
            "23:00 08:00 будни",
        ):
            await self.press(key)
        self.assertFalse(self.s.pget("sleep_manage"))
        self.assertTrue(self.s.get("schedule")["enabled"])
        await self.press(cfg.SCHEDULE_OFF)
        self.assertFalse(self.s.get("schedule")["enabled"])
        await self.press(cfg.SCHEDULE_ON)
        self.assertTrue(self.s.get("schedule")["enabled"])
        for key in (cfg.SCHEDULE_OFF, ui.BACK, cfg.SLEEP_ON, ui.CONFIRM):
            await self.press(key)
        self.assertTrue(self.b.options(1)["sleep"])
        self.assertNotIn(cfg.MANAGE_LOTS, ui.values(self.b.render(1)[1]))
        for key in (cfg.SLEEP_OFF, ui.CONFIRM, cfg.MANAGE_LOTS):
            await self.press(key)
        self.assertTrue(self.s.pget("sleep_manage"))
        self.assertFalse(self.b.options(1)["sleep"])

    async def test_manual_reconciliation_never_replays_a_write(self):
        from pilot import lots, plugins

        self.connect()
        with self.s.tx() as c:
            c.execute("""INSERT INTO operations (account,plugin,subject,started,state,updated)
                         VALUES('42','raise','7',10,'unknown',10)""")
        self.s.pset("raise_due:7", 9999999999)
        lots.record_lot(self.s, "123", "conflict")
        self.b.pages[1] = "sleep"
        self.assertIn("#123", await self.press(pu.CHECK_SLEEP))
        await self.press(ui.CANCEL)
        self.assertEqual(self.s.pending_lots(), 1)
        await self.press(pu.CHECK_SLEEP)
        await self.press(ui.CONFIRM)
        self.assertEqual(self.s.pending_lots(), 0)
        self.b.pages[1] = "raise"
        self.assertIn("#7", await self.press(pu.CHECK_RAISE))
        await self.press(ui.CONFIRM)
        self.assertFalse(plugins.unresolved(self.s, "raise"))
        self.assertEqual(self.s.pget("raise_due:7"), 9999999999)
        self.assertEqual(self.s.history("raise")[0]["state"], "retired")
        self.assertNotIn("raise", self.s.counters())
        self.assertNotIn(pu.CHECK_RAISE, ui.values(self.b.render(1)[1]))

    async def test_sleep_prompt_rejects_another_admins_mode_change(self):
        self.connect()
        self.b.pages = {1: "sleep", 2: "sleep"}
        self.assertIn("все предложения", await self.press(cfg.SLEEP_ON))
        await self.press(cfg.PAUSE_ONLY, uid=2)
        self.assertIn("изменились", await self.press(ui.CONFIRM))
        self.assertFalse(self.b.options(1)["sleep"])
        self.assertFalse(self.b.sleep_wakeup.is_set())
        self.assertIn("пауза", await self.press(cfg.SLEEP_ON))
        await self.press(ui.CONFIRM)
        with patch("pilot.bot.FunPayClient") as factory:
            await self.b.apply_sleep()
            factory.assert_not_called()
        self.assertTrue(self.b.options(1)["sleep"])

    async def test_sleep_confirmation_stops_raises_while_a_sync_is_busy(self):
        self.connect()
        self.b.pages[1] = "sleep"
        await self.press(cfg.SLEEP_ON)
        async with self.b.refresh_lock:
            await asyncio.wait_for(self.press(ui.CONFIRM), 2)
        self.assertTrue(self.b.sleep_wakeup.is_set())
        self.assertIn("не подтверждено", self.b.render(1)[0])

    async def test_visibility_choice_and_reconciliation(self):
        from pilot import lots

        self.connect()
        for key in (ui.MENU, ui.ACCOUNT, ui.SLEEP, cfg.MANAGE_LOTS, cfg.HIDE_SHOWCASE):
            await self.press(key)
        self.assertTrue(self.s.pget("sleep_showcase"))
        self.assertIn("все предложения", self.b.render(1)[0])
        lots.record_lot(self.s, lots.SHOWCASE, "unknown")
        self.assertNotIn(cfg.MANAGE_LOTS, ui.values(self.b.render(1)[1]))
        self.assertIn("account/settings", await self.press(pu.CHECK_SLEEP))
        await self.press(ui.CONFIRM)
        self.assertFalse(self.s.pending_lots())
        await self.press(cfg.MANAGE_LOTS)
        self.assertFalse(self.s.pget("sleep_showcase"))

    async def test_private_and_admin_only(self):
        await self.press("/start", uid=3)
        await self.press("/start", chat={"id": 1, "type": "group"})
        await self.press("/start", chat={"id": 2, "type": "private"})
        self.api.send.assert_not_called()
        self.api.call.assert_not_called()

    async def test_refresh_only_saved_ticket_and_dedupe_updates(self):
        self.connect()
        with self.s.tx() as c:
            c.execute("""INSERT INTO operations (account,plugin,subject,started,state,updated,ref)
                         VALUES('42','support','ORDER',10,'done',10,'789')""")
        self.b.pages[1] = "support"
        self.assertIn("support.funpay.com/tickets/789", await self.press(pu.HISTORY))
        page = '<div data-ticket-id="789" data-order-id="ORDER" data-status="closed"></div>'
        with patch("pilot.support.request", return_value=page) as read:
            await self.press(pu.TICKET_CHECK + "777")
            read.assert_not_called()
            self.assertIn("закрыто", await self.press(pu.TICKET_CHECK + "789"))
            self.assertEqual(self.s.pget("ticket:ORDER"), "closed")
            self.assertEqual(read.call_args.args[2], "/tickets/789")
            self.assertNotIn("payload", read.call_args.kwargs)
            self.assertEqual(self.s.claim()[:2], (2, "plugins"))
            await self.press(pu.TICKET_CHECK + "789")
            read.assert_called_once()
            self.s.set("next:ticket", 0)
            await self.press(pu.TICKET_CHECK + "789")
            self.assertIsNone(self.s.claim())
            self.s.set("next:ticket", 0)
            read.return_value = page.replace("ORDER", "OTHER").replace("closed", "open")
            self.assertIn("не подтверждён", await self.press(pu.TICKET_CHECK + "789"))
            self.assertEqual(self.s.pget("ticket:ORDER"), "closed")
            self.assertEqual(len(self.s.history("support")), 1)

    async def test_key_rotation_check_and_disconnect(self):
        self.connect()
        for key in (ui.SETTINGS, ui.GOLD, ui.REPLACE):
            await self.press(key)
        with patch("pilot.connection.fetch", side_effect=AccessDenied(SECRET)):
            result = await self.press("replacement" * 3)
        self.assertNotIn(SECRET, result)
        self.assertNotIn("replacement", result)
        self.assertEqual(self.s.read()[1], SECRET)
        self.s.set("next:candidate", 0)
        await self.press(ui.REPLACE)
        with patch("pilot.connection.fetch", return_value=SNAP):
            await self.press("replacement" * 3)
        self.assertEqual(self.s.read()[1], "replacement" * 3)
        self.assertEqual(self.b.pages[1], "home")
        await self.press(ui.SETTINGS)
        await self.press(ui.GOLD)
        self.s.set("next:poll", 0)
        with patch("pilot.connection.fetch", return_value=SNAP) as fetch:
            self.assertIn("подтверждено", await self.press(ui.CHECK_KEY))
            self.assertIn("через", await self.press(ui.CHECK_KEY))
            fetch.assert_called_once()
        await self.press(ui.DISCONNECT)
        self.assertTrue(self.s.configured())
        await self.press(ui.CONFIRM)
        self.assertFalse(self.s.configured())

    async def test_delete_fail_does_not_consume_key(self):
        await self.press(ui.SETTINGS)
        await self.press(ui.GOLD)
        await self.press(ui.ADD)
        self.api.call.return_value = False
        with patch("pilot.connection.fetch") as fetch:
            result = await self.press(SECRET)
        self.assertNotIn(SECRET, result)
        fetch.assert_not_called()
        self.assertFalse(self.s.configured())

    async def test_rate_limit_survives_restart(self):
        self.connect()
        with patch("pilot.connection.fetch", side_effect=RateLimited("800")) as fetch:
            await self.press(ui.REFRESH)
            b = Bot(self.api, self.s, [1])
            self.assertGreater(b.cooldown(), 700)
            await b.refresh_account(manual=True)
            fetch.assert_called_once()

    async def test_blocked_auth_can_be_rechecked(self):
        self.connect()
        with patch("pilot.connection.fetch", side_effect=AccessDenied("denied")) as fetch:
            await self.b.refresh_account()
            self.s.set("next:poll", 0)
            await self.b.refresh_account()
            fetch.assert_called_once()
        self.assertFalse(self.b.connected)
        with patch("pilot.connection.fetch", return_value=SNAP):
            await self.b.refresh_account(check=True)
        self.assertTrue(self.b.connected)
        self.assertIsNone(self.s.get("blocked"))

    async def test_warehouse_end_to_end_and_stale_dialog(self):
        self.connect()
        for key in (
            ui.MENU,
            ui.SALES,
            ui.PLUGINS["delivery"][0],
            pu.WAREHOUSES,
            pu.ADD_DEPOT,
            "Товары",
            pu.UPLOAD,
            "1",
        ):
            await self.press(key)
        self.api.download_txt.return_value = b"test-good-1\ntest-good-2\n"
        note = await self.press(None, document={"file_id": "fixture"})
        self.assertIn("Добавлено товаров · 2", note)
        self.assertNotIn("test-good", str(self.api.send.call_args_list))
        await self.press(pu.BIND)
        await self.press("1 987")
        self.assertEqual(self.s.bindings(), {"987": 1})
        await self.press(ui.BACK)
        await self.press(pu.ENABLE)
        await self.press(ui.CONFIRM)
        self.assertTrue(self.s.enabled("delivery"))
        self.assertIn("Активные плагины: 1", await self.press("/start"))
        self.b.pages[1] = "warehouses"
        await self.press(pu.DELETE)
        await self.press("1")
        self.s.connect(1, SECRET, SNAP)
        await self.press(ui.CONFIRM)
        self.assertEqual(self.s.warehouses()[0]["available"], 2)

    async def test_warehouse_switch_and_guard(self):
        self.connect()
        self.b.pages[1] = "warehouses"
        self.assertIn(pu.ENABLE, ui.values(self.b.render(1)[1]))
        self.assertIn("привяжите", await self.press(pu.ENABLE))
        self.s.bind("123", self.s.warehouse("Digits"))
        await self.press(pu.ENABLE)
        await self.press(ui.CONFIRM)
        self.assertTrue(self.s.enabled("delivery"))
        await self.press(pu.DISABLE)
        self.assertFalse(self.s.enabled("delivery"))

    async def test_notice_retry_isolated_and_durable(self):
        self.connect()
        self.s.observe(1, dict(SNAP, _orders={"A": "active"}), [1, 2])
        self.api.send.side_effect = [
            TelegramError(code=429, retry_after=5),
            {"message_id": 12},
            {"message_id": 13},
        ]
        await self.b.send_notice()
        self.assertEqual(self.s.notice_count(), 0)
        await self.b.send_notice()
        self.assertEqual(self.s.notice_count(), 1)
        self.assertEqual(self.api.send.call_args.args[0], 2)
        restarted = Bot(self.api, Store(self.s.path, self.s.key), [1, 2])
        await restarted.send_notice()
        self.assertEqual(self.s.notice_count(), 1)
        with patch("pilot.store.time.time", return_value=time.time() + 10):
            await restarted.send_notice()
        self.assertEqual(self.s.notice_count(), 2)
        self.assertIsNone(self.s.next_notice())

    async def test_notice_ambiguous_is_visible_no_replay(self):
        self.connect()
        self.s.enqueue([("message", "Строка <скрыто>")], [1])
        self.api.send.side_effect = TelegramError()
        await self.b.send_notice()
        self.assertIsNone(self.s.next_notice())
        self.b.pages[1] = "notices"
        self.assertIn("Доставка не подтверждена", self.b.render(1)[0])
        self.assertIn("&lt;скрыто&gt;", self.b.render(1)[0])
        self.b.pages[2] = "notices"
        self.assertNotIn("скрыто", self.b.render(2)[0])
        self.s.disconnect()
        self.assertEqual(self.s.notice_status(1), [])

    async def test_notice_reservation_single_and_server_failure(self):
        self.connect()
        self.s.enqueue([("plugins", "Событие")], [1])
        ident, *_ = self.s.next_notice()
        self.assertIsNone(Store(self.s.path, self.s.key).next_notice())
        self.s.defer_notice(ident, 503)
        self.assertIsNone(self.s.next_notice())
        self.assertEqual(self.s.next_notice(now=time.time() + 30)[0], ident)
        self.s.set_notices(1, ["plugins"], False)
        self.assertEqual(self.s.notice_status(1), [])

    async def test_notification_delivery_button_is_private(self):
        self.b.pages[1] = "notices"
        await self.press(cfg.TEST_NOTICE)
        self.assertEqual(self.api.send.call_count, 2)
        self.assertEqual(self.api.send.call_args_list[0].args[0], 1)
        self.assertIn("Проверка доставки", self.api.send.call_args_list[0].args[1])
        self.assertEqual(len(self.api.send.call_args_list[0].args), 2)
        self.assertEqual(self.s.menu(1), 501)

    async def test_sleep_from_account(self):
        self.connect()
        for key in (ui.MENU, ui.ACCOUNT, ui.SLEEP, cfg.SLEEP_ON, ui.CONFIRM):
            await self.press(key)
        self.assertTrue(self.s.get("sleep_state"))
        await self.press(ui.BACK)
        self.assertEqual(self.b.pages[1], "account")

    async def test_templates_and_threshold(self):
        self.connect()
        self.b.pages[1] = "review"
        for stars, field in pu.STARS.items():
            await self.press(stars)
            await self.press("Текст " + stars)
            self.assertEqual(self.s.pget(field), "Текст " + stars)
        self.b.pages[1] = "reminder"
        for name, value in ((pu.TEMPLATE, "Заказ {order_id}"), (pu.LIMIT, "2"), (pu.INTERVAL, "150")):
            await self.press(name)
            await self.press(value)
        self.assertEqual(self.s.pget("reminder_limit"), 2)
        self.b.pages[1] = "payout"
        await self.press(pu.THRESHOLD)
        await self.press("15 USD")
        self.assertEqual(self.s.pget("payout_threshold"), {"currency": "USD", "amount": "15"})

    async def test_navigation_does_not_delete_notices(self):
        await self.press("/start")
        await self.api.send(1, "notification")
        await self.press(ui.SETTINGS)
        deleted = [
            c.kwargs["message_id"] for c in self.api.call.call_args_list if c.args[0] == "deleteMessage"
        ]
        self.assertIn(500, deleted)
        self.assertNotIn(501, deleted)

    async def test_per_admin_replay(self):
        self.b.pages[1] = "notices"
        await self.press(cfg.NOTICES["balance"], num=10)
        await self.press(cfg.NOTICES["balance"], num=10)
        self.assertFalse(self.s.notice(1, "balance"))
        self.assertTrue(self.s.notice(2, "balance"))
        self.b = Bot(self.api, self.s, [1, 2])
        self.b.pages[1] = "notices"
        await self.press(cfg.NOTICES["balance"], num=10)
        self.assertFalse(self.s.notice(1, "balance"))

    async def test_factory_and_remove_have_distinct_confirmation(self):
        self.connect()
        self.b.pages[1] = "reset"
        await self.press(cfg.FACTORY)
        await self.press(ui.CONFIRM)
        self.assertTrue(self.s.configured())
        await self.press("СБРОС")
        self.assertTrue(self.s.configured())
        await self.press(cfg.FACTORY)
        await self.press(ui.CONFIRM)
        await self.press(self.b.dialogs[1].value)
        self.assertFalse(self.s.configured())
        root = self.root / "requests"
        root.mkdir()
        with patch.dict(os.environ, {"PILOT_MAINTENANCE_DIR": str(root)}):
            self.b.pages[1] = "reset"
            await self.press(cfg.REMOVE)
            await self.press(ui.CONFIRM)
            self.assertFalse((root / "request.json").exists())
            await self.press(self.b.dialogs[1].value)
            self.assertEqual(json.loads((root / "request.json").read_text())["action"], "remove")

    async def test_update_requires_confirmation(self):
        self.b.pages[1] = "update"
        result = {"newer": True, "latest": "3.0.0", "sha": "d" * 40, "checked": int(time.time())}
        root = self.root / "requests"
        root.mkdir()
        with (
            patch.dict(os.environ, {"PILOT_MAINTENANCE_DIR": str(root)}),
            patch("pilot.update_check.check", return_value=result),
        ):
            await self.press(cfg.CHECK_UPDATE)
            await self.press(cfg.INSTALL_UPDATE)
            self.assertFalse((root / "request.json").exists())
            await self.press(ui.CONFIRM)
            self.assertEqual(json.loads((root / "request.json").read_text())["sha"], "d" * 40)

    async def test_verified_telegram_and_poll_before_ready(self):
        self.api.verify.return_value = {"id": 777}
        self.api.call.side_effect = TelegramError(code=409)
        with patch("pilot.bot.ready") as ready:
            with self.assertRaises(TelegramError):
                await self.b.run()
            ready.assert_not_called()
        self.api.call.side_effect = [[], TelegramError(code=409)]
        with patch("pilot.bot.ready") as ready:
            with self.assertRaises(TelegramError):
                await self.b.run()
            ready.assert_called_once()

    async def test_branding_reads_back_all_fields(self):
        desc = "Панель управления и автоматизации FunPay пользователя Seller.\n\n🔑 Управление аккаунтом\n🧩 Система плагинов\n⚙️ Гибкие настройки\n🟢 Круглосуточная работа"
        self.assertEqual(branding.description("Seller"), desc)
        sample = b"\xff\xd8test\xff\xd9"
        self.api.call.side_effect = [
            {"name": "old"},
            {"description": "old"},
            True,
            {"name": branding.NAME},
            True,
            {"description": desc},
            {"id": 42, "is_bot": True},
            {"photos": [], "total_count": 0},
            True,
            {"photos": [[{"file_unique_id": "new"}]], "total_count": 1},
        ]
        with patch("pilot.branding.avatar", return_value=sample):
            result = await branding.apply(self.api, self.s, "Seller")
        self.assertEqual(result.count("✅"), 3)
        methods = [c.args[0] for c in self.api.call.call_args_list]
        self.assertNotIn("setMyShortDescription", methods)
        self.assertIn(b"attach://avatar", multipart_photo(sample)[0])

    async def test_new_avatar_replaces_old_photo_only_once(self):
        image = b"new JPEG"
        me = {"id": 42, "is_bot": True}
        old = {"photos": [[{"file_unique_id": "old"}]]}
        new = {"photos": [[{"file_unique_id": "new"}]]}
        self.s.set("photo_ids:42", ["old"])
        self.s.set("photo_digest:42", hashlib.sha256(b"old JPEG").hexdigest())
        self.api.call.side_effect = [me, old, True, new, me, new]
        await branding._set_photo(self.api, self.s, image)
        await branding._set_photo(self.api, self.s, image)
        writes = [c.kwargs["jpeg"] for c in self.api.call.call_args_list if c.args[0] == "setMyProfilePhoto"]
        self.assertEqual(writes, [image])

    async def test_avatar_hash_and_mismatch(self):
        file = self.root / "avatar.jpg"
        file.write_bytes(b"synthetic-image")
        with patch.dict(os.environ, {"PILOT_AVATAR_FILE": str(file)}):
            self.assertIsNone(branding.avatar())
            with patch.object(branding, "AVATAR_SHA256", hashlib.sha256(file.read_bytes()).hexdigest()):
                self.assertEqual(branding.avatar(), file.read_bytes())
        self.api.call.side_effect = [{"name": "old"}, {"description": "old"}, True, {"name": "wrong"}, False]
        with patch("pilot.branding.avatar", return_value=None):
            note = await branding.apply(self.api, self.s, "Seller")
        self.assertNotIn("✅", note)

    async def test_telegram_document_url_is_fixed_and_size_checked(self):
        api = Telegram("11:" + SECRET)
        api.call = AsyncMock(return_value={"file_path": "documents/file_5.txt"})
        with patch.object(api.opener, "open") as opener:
            opener.return_value.__enter__.return_value.read.return_value = b"abc"
            document = {"file_id": "ok", "file_size": 3, "file_name": "codes.txt"}
            self.assertEqual(await api.download_txt(document), b"abc")
            api.call.return_value = {"file_path": "../bad.txt"}
            with self.assertRaises(ValueError):
                await api.download_txt(document)
            opener.assert_called_once()

    async def test_owner_supplies_original_as_document(self):
        self.connect()
        self.b.pages[1] = "branding"
        self.b.pages[2] = "branding"
        self.assertNotIn(branding.UPLOAD, ui.values(self.b.render(2)[1]))
        self.api.download_document.return_value = b"\xff\xd8\xfffixture\xff\xd9"
        with patch.dict(os.environ, {"PILOT_AVATAR_FILE": str(self.root / "avatar.jpg")}):
            await self.press(branding.UPLOAD)
            await self.press(None, document={"file_id": "attachment"})
            self.assertIsNone(branding.avatar(self.s))
            await self.press(ui.CONFIRM)
            self.assertEqual(branding.avatar(self.s), self.api.download_document.return_value)
            self.assertNotIn(branding.UPLOAD, ui.values(self.b.render(1)[1]))
            (self.root / "avatar.jpg").write_bytes(b"replacement")
            self.assertIsNone(branding.avatar(self.s))
