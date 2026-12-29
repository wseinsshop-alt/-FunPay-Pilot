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

    async def test_private_and_admin_only(self):
        await self.press("/start", uid=3)
        await self.press("/start", chat={"id": 1, "type": "group"})
        await self.press("/start", chat={"id": 2, "type": "private"})
        self.api.send.assert_not_called()
        self.api.call.assert_not_called()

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
