"""Small Bot API transport. Never include a token, URL, response text or uploaded data in errors."""

import asyncio
import html
import json
import re
import secrets
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .errors import InputError

MAX_TXT = 1_000_000


class TelegramError(RuntimeError):
    def __init__(self, message="Telegram недоступен", *, code=None, retry_after=0, unchanged=False):
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after
        self.unchanged = unchanged


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _error(response, code=None):
    if not isinstance(response, dict):
        response = {}
    code = code or response.get("error_code")
    reasons = {
        400: "неверные параметры",
        401: "токен отклонён",
        403: "нет прав",
        404: "метод недоступен",
        409: "конфликт polling или webhook",
        429: "лимит запросов",
    }
    params = response.get("parameters")
    delay = params.get("retry_after") if isinstance(params, dict) else None
    if type(code) is not int:
        return TelegramError("Telegram отклонил запрос")
    return TelegramError(
        f"Telegram HTTP {code} — {reasons.get(code, 'ошибка сервера')}",
        code=code,
        retry_after=min(3600, max(0, delay)) if type(delay) is int else 0,
        unchanged=code == 400 and "message is not modified" in str(response.get("description", "")),
    )


def multipart_photo(jpeg):
    """The form field 'photo' holds an InputProfilePhotoStatic, not a local filename."""
    if not isinstance(jpeg, bytes) or not jpeg.startswith(b"\xff\xd8") or not jpeg.endswith(b"\xff\xd9"):
        raise InputError("Нужен JPEG.")
    boundary = "pilot-" + secrets.token_hex(24)
    body = (
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="photo"\r\n\r\n'
            '{"type":"static","photo":"attach://avatar"}\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="avatar"; filename="avatar.jpg"\r\n'
            "Content-Type: image/jpeg\r\n\r\n"
        ).encode("ascii")
        + jpeg
        + f"\r\n--{boundary}--\r\n".encode("ascii")
    )
    return body, f"multipart/form-data; boundary={boundary}"


def keyboard(rows, styled=True):
    def button(item):
        text, style = item if isinstance(item, tuple) else (item, None)
        return {"text": text, **({"style": style} if styled and style else {})}

    return {
        "keyboard": [[button(item) for item in row] for row in rows],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def validate_text(text, *, markup=False):
    visible = html.unescape(re.sub("</?b>", "", text)) if markup else text
    if not visible or len(visible.encode("utf-16-le")) // 2 > 4096:
        raise InputError("Недопустимая длина сообщения.")
    return text


def validate_admins(raw):
    values = [part.strip() for part in raw.split(",")]
    if any(not re.fullmatch(r"[1-9][0-9]{0,15}", v) or int(v) >= 2**52 for v in values):
        raise InputError("Укажите числовые Telegram ID через запятую.")
    admins = tuple(dict.fromkeys(map(int, values)))
    if not 1 <= len(admins) <= 20:
        raise InputError("Допустимо от 1 до 20 администраторов.")
    return admins


class Telegram:
    def __init__(self, token):
        if not isinstance(token, str) or not re.fullmatch(r"[1-9][0-9]{0,19}:[a-zA-Z0-9_-]{1,128}", token):
            raise InputError("Некорректный токен Telegram")
        self.token = token
        self.opener = build_opener(NoRedirect())
        self.styled_keyboard = True

    def _call(self, method, params):
        if not re.fullmatch("[A-Za-z]+", method):
            raise InputError("Неверный метод Telegram.")
        if method == "setMyProfilePhoto":
            data, content = multipart_photo(params["jpeg"])
        else:
            data, content = json.dumps(params, ensure_ascii=False).encode(), "application/json"
        req = Request(
            f"https://api.telegram.org/bot{self.token}/{method}",
            data=data,
            headers={"Content-Type": content},
        )
        try:
            with self.opener.open(req, timeout=35 if method == "getUpdates" else 15) as response:
                result = json.loads(response.read(4_000_001))
        except HTTPError as exc:
            try:
                error = json.loads(exc.read(4096))
            except Exception:
                error = {}
            finally:
                exc.close()
            raise _error(error, exc.code) from None
        except Exception:
            raise TelegramError() from None
        if not isinstance(result, dict) or result.get("ok") is not True or "result" not in result:
            raise _error(result)
        return result["result"]

    async def call(self, method, **params):
        return await asyncio.to_thread(self._call, method, params)

    async def verify(self):
        info = await self.call("getMe")
        if (
            not isinstance(info, dict)
            or info.get("is_bot") is not True
            or type(info.get("id")) is not int
            or not re.fullmatch("[A-Za-z0-9_]{1,64}", str(info.get("username") or ""))
        ):
            raise TelegramError("Telegram не подтвердил данные бота.")
        webhook = await self.call("getWebhookInfo")
        if not isinstance(webhook, dict) or webhook.get("url") != "":
            raise TelegramError("Активный или непроверенный webhook. Настройки не изменены.", code=409)
        return info

    async def send(self, chat, text, rows=None):
        args = {
            "chat_id": chat,
            "text": validate_text(text, markup=rows is not None),
            "link_preview_options": {"is_disabled": True},
        }
        if rows is not None:
            args.update(reply_markup=keyboard(rows, styled=self.styled_keyboard), parse_mode="HTML")
        try:
            return await self.call("sendMessage", **args)
        except TelegramError as exc:
            if rows is None or (exc.code != 400 and "400" not in str(exc)):
                raise
            if not any("style" in b for row in args["reply_markup"]["keyboard"] for b in row):
                raise
            args["reply_markup"] = keyboard(rows, styled=False)
            result = await self.call("sendMessage", **args)
            self.styled_keyboard = False
            return result

    def _download(self, path):
        if not isinstance(path, str) or not re.fullmatch(
            r"documents/[A-Za-z0-9_-]{1,150}\.[Tt][Xx][Tt]", path
        ):
            raise InputError("Не удалось проверить путь TXT.")
        try:
            with self.opener.open(
                f"https://api.telegram.org/file/bot{self.token}/{path}", timeout=15
            ) as stream:
                raw = stream.read(MAX_TXT + 1)
        except Exception:
            raise TelegramError("Не удалось скачать TXT.") from None
        if len(raw) > MAX_TXT:
            raise InputError("Файл больше 1 МБ.")
        return raw

    async def download_txt(self, doc):
        name = doc.get("file_name")
        if not isinstance(name, str) or not re.fullmatch(r"[^/\\\x00-\x1f]{1,120}\.[Tt][Xx][Tt]", name):
            raise InputError("Отправьте документ .txt.")
        if type(doc.get("file_size")) is not int or not 1 <= doc["file_size"] <= MAX_TXT:
            raise InputError("Нужен непустой TXT до 1 МБ.")
        if not isinstance(doc.get("file_id"), str) or not 1 <= len(doc["file_id"]) <= 512:
            raise InputError("Некорректный документ.")
        info = await self.call("getFile", file_id=doc["file_id"])
        if not isinstance(info, dict) or info.get("file_size", doc["file_size"]) != doc["file_size"]:
            raise InputError("Размер документа изменился.")
        raw = await asyncio.to_thread(self._download, info.get("file_path"))
        if len(raw) != doc["file_size"]:
            raise InputError("Документ получен не полностью.")
        return raw
