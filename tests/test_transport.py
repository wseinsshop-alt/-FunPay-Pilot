import io
import json
import tempfile
import unittest
from email.parser import BytesParser
from email.policy import default
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from urllib.error import HTTPError

from cryptography.fernet import Fernet

from pilot import branding
from pilot.store import Store
from pilot.telegram import Telegram, TelegramError, validate_admins


class BrandingAPI:
    def __init__(self):
        self.name = "Original"
        self.description = "Before"
        self.photo = "old"
        self.change = True
        self.calls = []
        self.failure = None

    async def call(self, method, **params):
        self.calls.append(method)
        if method == self.failure:
            raise TelegramError("sensitive API response", code=404)
        if method == "getMe":
            return {"id": 42, "is_bot": True, "username": "DemoBot"}
        if method == "getUserProfilePhotos":
            assert params == {"user_id": 42, "limit": 1, "offset": 0}
            return {"total_count": 1, "photos": [[{"file_unique_id": self.photo}]]}
        if method == "setMyProfilePhoto":
            if self.change:
                self.photo = "new"
            return True
        if method == "getMyName":
            return {"name": self.name}
        if method == "getMyDescription":
            return {"description": self.description}
        if method == "setMyName":
            self.name = params["name"]
            return True
        if method == "setMyDescription":
            self.description = params["description"]
            return True
        raise AssertionError(method)


class TransportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(Path(tmp.name) / "db", Fernet.generate_key())
        self.tg = Telegram("123:dummy")
        self.api = BrandingAPI()

    def test_multipart_in_real_request(self):
        jpeg = b"\xff\xd8\xff\x00binary-test\r\n\xff\xd9"
        self.tg.opener.open = Mock(return_value=io.BytesIO(b'{"ok":true,"result":true}'))
        self.assertIs(self.tg._call("setMyProfilePhoto", {"jpeg": jpeg}), True)
        req = self.tg.opener.open.call_args.args[0]
        self.assertTrue(req.full_url.endswith("/setMyProfilePhoto"))
        data = (f"Content-Type: {req.get_header('Content-type')}\r\n\r\n").encode() + req.data
        msg = BytesParser(policy=default).parsebytes(data)
        self.assertEqual(msg.get_content_type(), "multipart/form-data")
        parts = {p.get_param("name", header="Content-Disposition"): p for p in msg.iter_parts()}
        self.assertEqual(
            json.loads(parts["photo"].get_payload(decode=True)),
            {"type": "static", "photo": "attach://avatar"},
        )
        self.assertEqual(parts["avatar"].get_payload(decode=True), jpeg)
        self.assertEqual(parts["avatar"].get_filename(), "avatar.jpg")
        self.assertEqual(parts["avatar"].get_content_type(), "image/jpeg")
        self.assertNotIn(b"/assets/", req.data)

    @patch("pilot.branding.jpeg", return_value=b"fixture")
    async def test_partial_retry_and_restore(self, _):
        self.api.failure = "setMyProfilePhoto"
        report = await branding.apply(self.api, self.store, "Synthetic")
        self.assertFalse(report["name"] or report["description"])
        self.assertIn("404", report["photo"])
        self.assertNotIn("sensitive", report["photo"])
        self.assertEqual(self.api.name, "✈️ FunPay • Pilot")
        self.assertEqual(self.api.description, branding.description("Synthetic"))
        self.api.failure = None
        self.api.calls.clear()
        retry = await branding.apply(self.api, self.store, "Synthetic", [k for k, v in report.items() if v])
        self.assertEqual(retry, {"photo": None})
        self.assertEqual(
            self.api.calls, ["getMe", "getUserProfilePhotos", "setMyProfilePhoto", "getUserProfilePhotos"]
        )
        await branding.restore(self.api, self.store)
        self.assertEqual((self.api.name, self.api.description), ("Original", "Before"))

    @patch("pilot.branding.jpeg", return_value=b"fixture")
    async def test_no_false_success(self, _):
        self.api.change = False
        self.api.failure = "setMyName"
        report = await branding.apply(self.api, self.store, "Synthetic")
        self.assertTrue(report["name"])
        self.assertTrue(report["photo"])
        self.assertIsNone(report["description"])
        self.api.call = AsyncMock(side_effect=[True, {"name": "old"}])
        with self.assertRaises(TelegramError):
            await branding.set_text(self.api, "name", "new")
        self.api.call = AsyncMock(return_value=False)
        with self.assertRaises(TelegramError):
            await branding.set_text(self.api, "name", "new")

    async def test_missing_and_corrupt_jpeg(self):
        other = self.store.path.parent / "other.jpg"
        with patch.object(branding, "AVATAR", other):
            report = await branding.apply(self.api, self.store, "Synthetic")
            self.assertTrue(report["photo"])
            self.assertNotIn("setMyProfilePhoto", self.api.calls)
            other.write_bytes(b"X" * 22683)
            with self.assertRaises(ValueError):
                branding.jpeg()

    def test_api_errors_and_flood(self):
        for code in (400, 401, 403, 409, 429, 500):
            body = json.dumps({"description": "sensitive", "parameters": {"retry_after": 42}}).encode()
            self.tg.opener.open = Mock(
                side_effect=HTTPError("private-url", code, "secret", {}, io.BytesIO(body))
            )
            with self.assertRaises(TelegramError) as err:
                self.tg._call("getMe", {})
            self.assertEqual(err.exception.code, code)
            self.assertEqual(err.exception.retry_after, 42)
            self.assertNotIn("sensitive", str(err.exception))
            self.assertNotIn("private-url", str(err.exception))
        for bad in (b"<bad>", b"{}", b"true", b'{"ok":false}', b'{"ok":true}'):
            self.tg.opener.open = Mock(return_value=io.BytesIO(bad))
            with self.assertRaises(TelegramError):
                self.tg._call("getMe", {})

    async def test_buttons_fallback_and_length(self):
        self.tg.call = AsyncMock(side_effect=[TelegramError(code=400), {"message_id": 11}])
        await self.tg.send(
            1, "<b>Меню</b>", [[("назад", "primary"), ("вкл", "success"), ("выкл", "danger")]]
        )
        styled, plain = self.tg.call.call_args_list
        self.assertEqual(styled.kwargs["parse_mode"], "HTML")
        self.assertEqual(
            [b["style"] for b in styled.kwargs["reply_markup"]["keyboard"][0]],
            ["primary", "success", "danger"],
        )
        self.assertNotIn("style", plain.kwargs["reply_markup"]["keyboard"][0][0])
        self.tg.call = AsyncMock(return_value={"message_id": 12})
        await self.tg.send(1, "Меню", [[("назад", "primary")]])
        self.tg.call.assert_awaited_once()
        self.assertNotIn("style", self.tg.call.call_args.kwargs["reply_markup"]["keyboard"][0][0])
        with self.assertRaises(ValueError):
            await self.tg.send(1, "🚀" * 2050, [])

    async def test_no_webhook_deletion(self):
        self.tg.call = AsyncMock(
            side_effect=[{"username": "Example", "is_bot": True, "id": 2}, {"url": "active"}]
        )
        with self.assertRaises(TelegramError):
            await self.tg.verify()
        self.assertEqual(self.tg.call.call_count, 2)

    def test_token_and_admins(self):
        for raw in ("2,", "0", "2, 3 3", "1" * 17, "-12", ""):
            with self.assertRaises(ValueError):
                validate_admins(raw)
        self.assertEqual(validate_admins("4, 4 , 81"), (4, 81))
        for token in ("bad", "1:secret/other", "2:a b", ""):
            with self.assertRaises(ValueError):
                Telegram(token)

    async def test_download_size_and_path(self):
        doc = {"file_name": "цены.txt", "file_size": 4, "file_id": "f"}
        self.tg.call = AsyncMock(return_value={"file_path": "documents/file_1.txt"})
        self.tg.opener.open = Mock(return_value=io.BytesIO(b"CODE"))
        self.assertEqual(await self.tg.download_txt(doc), b"CODE")
        for extra in ({"file_name": "x.png"}, {"file_name": "../../file.txt"}, {"file_size": 1_000_001}):
            with self.assertRaises(ValueError):
                await self.tg.download_txt(doc | extra)
        self.tg.call = AsyncMock(return_value={"file_path": "https://other.invalid/file.txt"})
        with self.assertRaises(ValueError):
            await self.tg.download_txt(doc)
