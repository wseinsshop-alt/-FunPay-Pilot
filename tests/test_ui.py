import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet

from pilot import adapter, branding, updater
from pilot import views as v
from pilot.bot import Bot, buttons
from pilot.catalog import GROUPS, METHODS, NOTICES, PLUGINS
from pilot.demo import LocalTelegram, seed
from pilot.dialogs import CLEAR
from pilot.funpay import PilotError
from pilot.release import Release, ReleaseError
from pilot.store import Store
from pilot.telegram import TelegramError, keyboard
from tests.test_transport import BrandingAPI


class Recorder(LocalTelegram):
    def __init__(self):
        super().__init__()
        self.sent = []
        self.deleted = []
        self.edits = []
        self.failed_deletes = False
        self.brand = BrandingAPI()

    async def send(self, chat, text, rows=None):
        msg = await super().send(chat, text, rows)
        self.sent.append((chat, text, rows, msg["message_id"]))
        return msg

    async def call(self, method, **kwargs):
        if method == "deleteMessage":
            if self.failed_deletes:
                raise TelegramError(code=400)
            self.deleted.append((kwargs["chat_id"], kwargs["message_id"]))
        elif method == "editMessageText":
            self.edits.append(kwargs)
        else:
            return await self.brand.call(method, **kwargs)
        return await super().call(method, **kwargs)


class UITests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.s = Store(Path(tmp.name) / "db", Fernet.generate_key())
        self.api = Recorder()
        self.bot = Bot(self.s, self.api, {1, 2})
        self.mid = 1000
        env = patch.dict(
            os.environ,
            {
                "PILOT_DATA": tmp.name,
                "PILOT_READ_ALLOWED": "0",
                "PILOT_KEY_CHAT": "0",
                "PILOT_GOLDEN_KEY": "",
            },
        )
        env.start()
        self.addCleanup(env.stop)
        status = patch.object(updater, "STATUS", Path(tmp.name) / "status")
        status.start()
        self.addCleanup(status.stop)

    def update(self, t, uid=1, chat=None, mid=None):
        self.mid += 1
        m = {
            "chat": chat or {"type": "private", "id": uid},
            "from": {"id": uid},
            "message_id": mid or self.mid,
        }
        if isinstance(t, dict):
            m["document"] = t
        else:
            m["text"] = t
        return {"message": m}

    async def go(self, *steps, uid=1):
        for t in steps:
            await self.bot.handle(self.update(t, uid))
        return self.api.screens[uid]

    def choices(self, uid=1):
        return buttons(self.api.screens[uid][1])

    async def test_exact_home_html_and_no_review_vs_unknown(self):
        text, rows = await self.go("/start")
        self.assertEqual(keyboard(rows)["keyboard"], [[{"text": v.MENU}, {"text": v.SETTINGS}]])
        self.assertIn("<b>✈️ FunPay • Pilot</b>", text)
        self.assertIn("Баланс: (нет данных)", text)
        self.assertIn("Рейтинг: (нет данных)", text)
        self.assertRegex(text, r"Обновлено: \d\d\.\d\d\.\d{4} \d\d:\d\d:\d\d МСК")
        self.s.set(
            "snapshot",
            {
                "account": "<b>a&b</b>",
                "rating": 4.9,
                "balance": 0,
                "currency": "RUB",
                "available": "",
                "observed_at": "2026-12-29T00:00:00Z",
            },
        )
        text, _ = await self.go("/start")
        self.assertIn("&lt;b&gt;a&amp;b&lt;/b&gt;", text)
        self.assertIn("Баланс: 0 ₽", text)
        self.assertIn("Доступно к выводу: (нет данных)", text)
        self.assertIn("4.9/5 · ★★★★★", text)
        self.assertEqual(v.rating({"rating": 0, "reviews": 0}), "(нет отзывов)")
        self.assertIn("29.12.2026 03:00:00 МСК", text)
        self.s.set(
            "funpay_live",
            {"connected": True, "checked_at": time.time() - 800, "snapshot": {"account": "Old"}},
        )
        text, _ = await self.go("/start")
        self.assertIn("сохранённый снимок", text)
        self.assertIn("загруженная страница", text)
        self.assertIn("🔴 Неактивен", text)

    async def test_navigation_all_plugins_and_styles(self):
        for plugin, (name, category) in PLUGINS.items():
            step = v.ACCOUNT if category == "account" else v.SALES
            text, rows = await self.go("/start", v.MENU, step)
            self.assertIn((name, "danger"), [row[0] for row in rows])
            text, rows = await self.go(name)
            self.assertEqual(self.bot.pages[1], plugin)
            self.assertIn(v.ON, self.choices())
            self.assertNotIn(v.OFF, self.choices())
            self.assertNotIn("Шаблон обращения", text + str(rows))
            if plugin == "payout":
                self.assertNotIn(v.SCHEDULE, self.choices())
            for row in rows[1:-1]:
                for label, _ in row:
                    await self.go(label)
                    self.assertTrue(self.bot.pages[1] != plugin or 1 in self.bot.pending, label)
                    await self.go(v.BACK)
                    self.assertEqual(self.bot.pages[1], plugin, label)
            await self.go(v.BACK, v.BACK, v.BACK)
            self.assertEqual(self.bot.pages[1], "home")
        self.assertEqual(len(PLUGINS), 6)

    async def test_all_settings_and_return(self):
        self.s.demo = True
        _, rows = await self.go("/start", v.SETTINGS)
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(b[1] == "primary" for row in rows for b in row))
        for label in (v.GOLD, v.UPDATE, v.NOTIFY, v.SLEEP, v.RESET, v.BRAND):
            await self.go(label)
            self.assertEqual(self.bot.pages[1], v.PAGES[label])
            if label == v.BRAND:
                self.assertNotIn(v.APPLY, self.choices())
                await self.go(v.GOLD, v.BACK)
                self.assertEqual(self.bot.pages[1], "branding")
            await self.go(v.BACK)
            self.assertEqual(self.bot.pages[1], "settings")

    async def test_unauthorized_stale_and_replayed(self):
        for update in (
            self.update("/start", 9),
            self.update("/start", 1, {"id": 2, "type": "private"}),
            self.update("/start", 1, {"id": 1, "type": "group"}),
        ):
            await self.bot.handle(update)
        self.assertFalse(self.api.sent or self.api.deleted)
        await self.go("/start", v.SETTINGS, v.GOLD)
        await self.go(v.ON, v.FACTORY, v.CONFIRM)
        self.assertEqual(self.bot.pages[1], "gold")
        self.assertFalse(self.bot.pending)
        await self.go(v.BACK, v.NOTIFY)
        update = self.update(NOTICES["balance"])
        await self.bot.handle(update)
        await self.bot.handle(update)
        self.assertFalse(self.s.notice(1, "balance"))

    async def test_persistent_menus_and_notifications(self):
        await self.go("/start", v.SETTINGS, v.NOTIFY)
        message = await self.api.send(1, "Important notification")
        await self.go(NOTICES["new_order"], "🔕 Выключить всё", v.BACK)
        self.assertTrue(all(not self.s.notice(1, k) for k in NOTICES))
        self.assertTrue(all(self.s.notice(2, k) for k in NOTICES))
        last = self.bot.messages[1]
        self.bot = Bot(Store(self.s.path, self.s.key), self.api, {1, 2})
        await self.go("/start")
        self.assertIn((1, last), self.api.deleted)
        self.assertNotIn((1, message["message_id"]), self.api.deleted)
        self.assertTrue(any(mid >= 1000 for _, mid in self.api.deleted))
        self.api.failed_deletes = True
        await self.go(v.SETTINGS, v.NOTIFY)
        old = self.bot.messages[1]
        await self.go("🔔 Включить всё")
        self.assertNotEqual(old, self.bot.messages[1])  # Different button colors require a new keyboard.
        self.assertTrue(all(self.s.notice(1, k) for k in NOTICES))
        await self.go("🔔 Включить всё")  # Same keyboard can use editMessageText.
        self.assertGreaterEqual(len(self.api.edits), 1)

    async def test_gold_without_permission(self):
        with patch.object(adapter, "reader") as reader:
            text, _ = await self.go("/start", v.SETTINGS, v.GOLD, v.ADD)
            self.assertIn("Ввод ключа через Telegram отключён", text)
            self.assertFalse(self.bot.pending)
            reader.assert_not_called()

    async def test_local_key_storage_without_network_permission(self):
        key = "synthetic" * 4
        with (
            patch.dict(os.environ, {"PILOT_READ_ALLOWED": "0", "PILOT_KEY_CHAT": "1"}),
            patch.object(adapter, "reader") as reader,
        ):
            text, _ = await self.go("/start", v.SETTINGS, v.GOLD, v.ADD, key)
            self.assertIn("Ключ сохранён на VPS", text)
            self.assertTrue(adapter.local_key_pending(self.s))
            self.assertEqual(adapter.pending_key(self.s), key)
            self.assertFalse(adapter.active(self.s.get("funpay_live")))
            self.assertIsNone(self.s.get("account_id"))
            self.assertIn(v.REPLACE, self.choices())
            self.assertIn((1, self.mid), self.api.deleted)
            self.assertNotIn(key, str(self.api.sent))
            reader.assert_not_called()
            await self.go(v.DISCONNECT, v.CONFIRM)
            self.assertFalse(adapter.key_configured(self.s))

    async def test_key_deleted_before_check_and_failure_stops_input(self):
        key = "synthetic" * 4

        def profile():
            self.assertIn((1, self.mid), self.api.deleted)
            return {"id": 123, "username": "Fixture"}

        with (
            patch.dict(os.environ, {"PILOT_READ_ALLOWED": "1", "PILOT_KEY_CHAT": "1"}),
            patch.object(adapter.FunPayClient, "profile", side_effect=profile) as check,
        ):
            await self.go("/start", v.SETTINGS, v.GOLD, v.ADD, key)
            self.assertEqual(adapter.load_key(self.s), key)
            await self.go(v.REPLACE)
            self.api.failed_deletes = True
            await self.go("x" * 32)
            check.assert_called_once()
            self.assertNotIn(1, self.bot.pending)
            self.assertEqual(adapter.load_key(self.s), key)
            self.assertIn("Удалите его вручную", self.api.sent[-1][1])
            self.assertNotIn(key, str(self.api.sent))

    async def test_key_fsm_rejection_retry_disconnect(self):
        key = "offline" * 5
        with (
            patch.dict(os.environ, {"PILOT_READ_ALLOWED": "1", "PILOT_KEY_CHAT": "1"}),
            patch.object(
                adapter.FunPayClient,
                "profile",
                side_effect=[{"id": 1, "username": "Fixture"}, PilotError("private")],
            ),
        ):
            await self.go("/start", v.SETTINGS, v.GOLD, v.ADD, v.CANCEL)
            self.assertNotIn(1, self.bot.pending)
            await self.go(v.ADD, "bad", key)
            self.assertEqual(self.choices(), {v.REPLACE, v.DISCONNECT, v.BACK})
            self.assertEqual(adapter.load_key(self.s), key)
            await self.go(v.REPLACE, "x" * 32)
            self.assertIn(1, self.bot.pending)
            self.assertEqual(adapter.load_key(self.s), key)
            await self.go(v.BACK, v.DISCONNECT, v.CONFIRM)
            self.assertEqual(self.choices(), {v.ADD, v.BACK})
            self.assertNotIn(key, str(self.api.sent))
            self.assertNotIn(key, str(self.api.edits))
            self.assertFalse(adapter.key_configured(self.s))

    async def test_branding_connection_and_retry(self):
        self.s.set(
            "funpay_live",
            {"connected": True, "checked_at": time.time(), "snapshot": {"account": "Synthetic"}},
        )
        self.api.brand.failure = "setMyDescription"
        with patch.object(branding, "jpeg", return_value=b"demo"):
            text, _ = await self.go("/start", v.SETTINGS, v.BRAND, v.APPLY)
            self.assertIn("не полностью", text)
            self.assertIn(v.RETRY, self.choices())
            self.api.brand.failure = None
            self.api.brand.calls.clear()
            await self.go(v.RETRY)
            self.assertNotIn("setMyProfilePhoto", self.api.brand.calls)
            self.assertNotIn("setMyName", self.api.brand.calls)
            self.assertEqual(self.api.brand.description, branding.description("Synthetic"))
            self.assertEqual(self.bot.pages[1], "settings")
        self.s.set("funpay_live", {"connected": False})
        await self.go(v.BRAND, v.APPLY)
        self.assertNotIn(v.APPLY, self.choices())

    async def test_same_version_different_commit_is_not_current(self):
        with (
            patch.object(updater, "COMMIT", "b" * 40),
            patch.object(updater, "installed", return_value=True),
            patch.object(updater, "latest_release", return_value=Release("a" * 40, updater.__version__)),
        ):
            text, _ = await self.go("/start", v.SETTINGS, v.UPDATE)
            self.assertIn("коммит main отличается", text)
            self.assertNotIn("Установлена последняя версия", text)
            self.assertNotIn(v.INSTALL, self.choices())

    async def test_failed_version_does_not_reuse_cache(self):
        self.s.set("remote_version", "9.9.9")
        target = Release("d" * 40, "9.0.0")
        with (
            patch.object(updater, "COMMIT", "a" * 40),
            patch.object(updater, "installed", return_value=True),
            patch.object(
                updater,
                "latest_release",
                side_effect=[target, ReleaseError(), Release("a" * 40, updater.__version__), target],
            ),
        ):
            await self.go("/start", v.SETTINGS, v.UPDATE)
            self.assertIn(v.INSTALL, self.choices())
            text, _ = await self.go(v.CHECK)
            self.assertNotIn(v.INSTALL, self.choices())
            self.assertIn("Не удалось", text)
            text, _ = await self.go(v.CHECK)
            self.assertIn("Установлена последняя версия", text)
            self.assertNotIn(v.INSTALL, self.choices())
            await self.go(v.CHECK, v.INSTALL)
            path = self.s.path.parent / "update.request"
            self.assertFalse(path.exists())
            await self.go(v.CONFIRM)
            self.assertTrue(path.exists())
            self.assertNotIn(v.INSTALL, self.choices())

    async def test_templates_lifecycle_and_settings(self):
        await self.go("/start", v.MENU, v.ACCOUNT, PLUGINS["review"][0], v.ON)
        self.assertFalse(self.s.enabled("review"))
        await self.go("📝 Настроить ответы")
        for key, label in GROUPS:
            text, _ = await self.go(label, "Шаблон <b>текст</b>")
            self.assertIn("&lt;b&gt;", text)
            self.assertFalse(self.s.get("review:" + key))
            await self.go(v.CONFIRM)
            self.assertEqual(self.s.get("review:" + key), "Шаблон <b>текст</b>")
            await self.go(label, CLEAR, v.CONFIRM)
            self.assertFalse(self.s.get("review:" + key))
        await self.go(GROUPS[0][1], "x" * 1501)
        self.assertEqual(self.bot.pending[1].kind, "template")
        await self.go("Пример", v.CONFIRM, v.BACK, v.ON)
        self.assertIn(v.OFF, self.choices())
        _, rows = await self.go(v.BACK)
        self.assertIn((PLUGINS["review"][0], "success"), [row[0] for row in rows])
        await self.go(
            PLUGINS["reminder"][0],
            "🕒 Настроить интервал",
            "35",
            "📝 Шаблон напоминания",
            "Тест",
            v.CONFIRM,
            v.ON,
        )
        self.assertTrue(self.s.enabled("reminder"))
        self.assertEqual(self.s.get("reminder_interval"), 35)
        await self.go(v.BACK, PLUGINS["support"][0], "🕒 Время ожидания", "60", v.ON)
        self.assertEqual(self.s.get("support_interval"), 60)
        self.assertTrue(self.s.enabled("support"))

    async def test_warehouse_import_cancel_rename_bind_and_reserve(self):
        await self.go("/start", v.MENU, v.SALES, PLUGINS["delivery"][0], v.STOCK)
        text, _ = await self.go("➕ Создать склад", "Один", {"file_id": "fixture"})
        self.assertIn("дубликатов: 1", text)
        self.assertNotIn("LICENSE", str(self.api.sent))
        self.assertFalse(self.s.warehouses())
        await self.go(v.CANCEL)
        self.assertFalse(self.s.warehouses())
        await self.go("➕ Создать склад", "Один", {"file_id": "fixture"}, v.CONFIRM, "📋 Мои склады")
        await self.go("📦 №1 · Один", "✏️ Переименовать склад", "Один & два")
        self.assertEqual(self.s.get_warehouse(1)["name"], "Один & два")
        self.api.download_txt = AsyncMock(return_value=b"NEXT-CODE")
        await self.go("➕ Пополнить TXT", {"file_id": "demo"}, v.CONFIRM)
        self.assertEqual(self.s.get_warehouse(1)["available"], 3)
        await self.go(
            v.BACK, v.BACK, v.BACK, v.BIND, "➕ Добавить привязку", "📦 №1 · Один & два", "123", v.CONFIRM
        )
        self.assertEqual(self.s.bindings()[0]["lot"], "123")
        await self.go(v.BACK, "📝 Шаблон выдачи", "{product.__class__}")
        self.assertNotIn(v.CONFIRM, self.choices())
        text, _ = await self.go("Заказ {order_id} · {quantity}\n{product}")
        self.assertIn("LICENSE-DEMO-001", text)
        self.assertNotIn("NEXT-CODE", text)
        await self.go(v.CONFIRM, v.ON, "📋 Резервы", "➕ Создать резерв", "DEMO1 123 3", v.CONFIRM)
        self.assertTrue(self.s.enabled("delivery"))
        self.assertEqual(self.s.get_warehouse(1)["reserved"], 3)
        await self.go("🧾 #DEMO1", "✅ Отметить выдачу", v.CONFIRM)
        self.assertEqual(self.s.get_warehouse(1)["delivered"], 3)
        self.assertNotIn("NEXT-CODE", str(self.api.sent))

    async def test_pagination_edit_unbind_delete(self):
        for _ in range(8):
            self.s.warehouse("Название")
        self.s.bind("2", 1)
        await self.go(
            "/start",
            v.MENU,
            v.SALES,
            PLUGINS["delivery"][0],
            v.BIND,
            "✏️ Изменить привязку",
            "2",
            v.NEXT,
            "📦 №7 · Название",
            v.CONFIRM,
        )
        self.assertEqual(self.s.bindings()[0]["id"], 7)
        await self.go("🗑 Удалить привязку", "2", v.CONFIRM)
        self.assertEqual(self.s.bindings(), [])
        await self.go(v.BACK, v.STOCK, "📋 Мои склады", v.NEXT)
        self.assertIn(v.PREVIOUS, self.choices())
        await self.go(v.PREVIOUS, "📦 №2 · Название", "🗑 Удалить склад", v.CONFIRM)
        self.assertEqual(len(self.s.warehouses()), 7)

    async def test_manual_ticket_lifecycle(self):
        self.s.set("support_interval", 1)
        self.s.toggle("support")
        self.s.put_event("del", "delivered", {"order_id": "LOCAL"})
        self.bot.engine.tick(int(time.time()) + 61)
        await self.go("/start", v.MENU, v.ACCOUNT, PLUGINS["support"][0], "📋 Мои обращения", "🎫 #LOCAL")
        self.assertIn("📝 Указать номер обращения", self.choices())
        await self.go("📝 Указать номер обращения", "CASE123", v.CONFIRM)
        self.assertEqual(self.s.tickets()[0]["status"], "open")
        await self.go("✅ Отметить закрытие", v.CONFIRM)
        self.assertEqual(self.s.tickets()[0]["status"], "closed")
        self.assertFalse(self.s.order_blocked("LOCAL"))

    async def test_demo_methods_only_one_primary(self):
        await self.go("/start", v.MENU, v.ACCOUNT, PLUGINS["payout"][0], "💳 Способы вывода")
        self.assertEqual(self.choices(), {v.BACK})
        self.s.demo = True
        seed(self.s)
        self.bot.engine.tick()
        await self.go(v.BACK, "💰 Минимальная сумма", "10 RUB", v.ON, "💳 Способы вывода")
        self.assertTrue(self.s.enabled("payout"))
        for method in METHODS:
            await self.go(method, "⭐ Сделать основным")
            self.assertEqual(self.s.get("payout_method"), method)
            self.assertEqual(sum(r[0][1] == "success" for r in self.api.screens[1][1]), 1)
        self.assertEqual(len(self.s.get("saved_methods")), 3)
        await self.go(METHODS[-1], "🗑 Удалить способ", v.CONFIRM)
        self.assertIsNone(self.s.get("payout_method"))
        self.assertEqual(len(self.s.get("saved_methods")), 2)

    async def test_sleep_confirm_days_and_persistence(self):
        await self.go("/start", v.SETTINGS, v.SLEEP, v.SLEEP_ON, v.CANCEL)
        self.assertFalse(self.s.get("sleep", False))
        await self.go(v.SLEEP_ON, v.CONFIRM)
        self.assertIn(v.SLEEP_OFF, self.choices())
        self.assertNotIn(v.SLEEP_ON, self.choices())
        await self.go(
            v.SLEEP_OFF, v.SCHEDULE, "✏️ Настроить расписание", "23:00", "07:00", "Выбрать дни", "1,3,7"
        )
        self.assertEqual(self.s.get("sleep_schedule")["days"], [0, 2, 6])
        await self.go("🔴 Выключить расписание")
        self.assertFalse(Store(self.s.path, self.s.key).get("sleep_schedule")["enabled"])
        await self.go("🟢 Включить расписание")
        self.assertTrue(self.s.get("sleep_schedule")["enabled"])

    async def test_confirmation_expired_other_admin_and_unfinished(self):
        self.s.warehouse("Оставить")
        await self.go("/start", v.SETTINGS, v.RESET, v.FACTORY, v.CONFIRM)
        self.assertEqual(self.bot.pending[1].data["action"], "factory_final")
        await self.go(v.CONFIRM, uid=2)
        self.assertTrue(self.s.warehouses())
        self.bot.pending[1].expires = 0
        await self.go(v.CONFIRM)
        self.assertTrue(self.s.warehouses())
        self.s.import_codes(1, b"CODE")
        self.s.bind("1", 1)
        self.s.reserve("order", "1", 1)
        await self.go("/start", v.SETTINGS, v.RESET, v.FACTORY)
        self.assertNotIn(1, self.bot.pending)
        self.assertTrue(self.s.warehouses())

    async def test_double_confirm_and_remove_word_no_external_deletion(self):
        self.s.demo = True
        self.s.warehouse("Типовой")
        with (
            patch.object(updater, "installed", return_value=True),
            patch.object(updater, "request_removal") as request,
        ):
            await self.go("/start", v.SETTINGS, v.RESET, v.REMOVE, v.CONFIRM, v.CONFIRM, "oops")
            self.assertFalse(self.bot.pending)
            request.assert_not_called()
            self.s.demo = False
            await self.go(v.REMOVE, v.CONFIRM, v.CONFIRM)
            request.assert_not_called()
            await self.go("УДАЛИТЬ")
            request.assert_called_once_with()
        self.s.demo = True
        self.s.set("telegram_offset", 48)
        adapter.save_key(self.s, "x" * 20)
        await self.go("/start", v.SETTINGS, v.RESET, v.FACTORY, v.CONFIRM, v.CONFIRM)
        self.assertEqual(self.bot.pages[1], "home")
        self.assertFalse(self.s.warehouses())
        self.assertFalse(adapter.key_configured(self.s))
        self.assertEqual(self.s.get("telegram_offset"), 48)
        self.assertEqual(self.bot.admins, {1, 2})

    async def test_delivery_notification_preference_and_reboot(self):
        self.s.set_notice(1, "plugins", False)
        self.s.queue("sleep:1", "sleep", 0, "Сон")
        await self.bot.notify(asyncio.Event())
        self.bot = Bot(Store(self.s.path, self.s.key), self.api, {1, 2})
        await self.bot.notify(asyncio.Event())
        self.assertEqual([msg[0] for msg in self.api.sent], [2])

    async def test_external_tasks_not_misrouted_to_telegram_admins(self):
        for plugin in ("support", "reminder"):
            self.s.toggle(plugin)
            self.s.set(plugin + "_interval", 1)
        self.s.set("reminder_template", "Подтвердите получение")
        self.s.put_event("delivered-alert", "delivered", {"order_id": "LOCAL1"})
        self.bot.engine.tick(int(time.time()) + 61)
        with patch("pilot.workflows.time.time", return_value=time.time() + 62):
            await self.bot.notify(asyncio.Event())
            await self.bot.notify(asyncio.Event())
        alerts = [msg for msg in self.api.sent if "#LOCAL1" in msg[1]]
        self.assertEqual(alerts, [])
        self.assertEqual(len([t for t in self.s.tasks() if t["id"] == "support:LOCAL1"]), 1)
        self.assertFalse(any("Подтвердите получение" in msg[1] for msg in self.api.sent))

    async def test_menu_is_rendered_while_button_deletion_is_pending(self):
        await self.go("/start")
        original = self.api.call
        blocked = asyncio.Event()
        release = asyncio.Event()
        update = self.update(v.SETTINGS)
        input_id = update["message"]["message_id"]

        async def call(method, **kwargs):
            if method == "deleteMessage" and kwargs["message_id"] == input_id:
                blocked.set()
                await release.wait()
            return await original(method, **kwargs)

        with patch.object(self.api, "call", side_effect=call):
            task = asyncio.create_task(self.bot.handle(update))
            try:
                await asyncio.wait_for(blocked.wait(), timeout=1)
                for _ in range(20):
                    if v.GOLD in self.choices():
                        break
                    await asyncio.sleep(0)
                self.assertIn(v.GOLD, self.choices())
            finally:
                release.set()
                await task
        self.assertIn((1, input_id), self.api.deleted)
