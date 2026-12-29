"""A change is confirmed only when Telegram returns True and a separate read agrees."""

import hashlib
from pathlib import Path

from .telegram import TelegramError

NAME = "✈️ FunPay • Pilot"
AVATAR = Path(__file__).resolve().parents[1] / "assets/avatar.jpg"
AVATAR_HASH = "78e0388a1d3a1011387de763f409de0698ebfc79303911a83bd3d5161bfc26be"
FIELDS = {"name": "Название", "description": "Описание", "photo": "Аватарка"}


def description(username):
    if not isinstance(username, str) or not 1 <= len(username.strip()) <= 80 or not username.isprintable():
        raise ValueError("Не удалось подтвердить ник.")
    return (
        f"Панель управления и автоматизации FunPay пользователя {username}.\n\n"
        "🔑 Управление аккаунтом\n🧩 Система плагинов\n⚙️ Гибкие настройки\n🟢 Круглосуточная работа"
    )


def jpeg():
    try:
        if AVATAR.is_symlink() or not AVATAR.is_file() or AVATAR.stat().st_size != 22683:
            raise ValueError("Проверьте assets/avatar.jpg и права доступа.")
        data = AVATAR.read_bytes()
    except OSError:
        raise ValueError("Службе недоступен assets/avatar.jpg.") from None
    # This exact file was fully decoded at packaging time. Reject replacement bytes, even valid JPEGs.
    if hashlib.sha256(data).hexdigest() != AVATAR_HASH:
        raise ValueError("JPEG не совпадает с утверждённым оригиналом.")
    return data


async def current_photo(api, uid):
    info = await api.call("getUserProfilePhotos", user_id=uid, offset=0, limit=1)
    if not isinstance(info, dict) or not isinstance(info.get("photos"), list):
        raise TelegramError("Не удалось прочитать фото.")
    if info.get("total_count") == 0 and not info["photos"]:
        return frozenset()
    try:
        ids = frozenset(p["file_unique_id"] for p in info["photos"][0] if p.get("file_unique_id"))
    except (IndexError, TypeError, AttributeError):
        ids = None
    if not ids:
        raise TelegramError("Нет идентификатора фото.")
    return ids


async def set_photo(api):
    data = jpeg()
    me = await api.call("getMe")
    if not isinstance(me, dict) or type(me.get("id")) is not int or me["id"] <= 0:
        raise TelegramError("Не удалось проверить ID бота.")
    uid = me["id"]
    before = await current_photo(api, uid)
    if await api.call("setMyProfilePhoto", jpeg=data) is not True:
        raise TelegramError("Загрузка фото не подтверждена.")
    after = await current_photo(api, uid)
    if not after or not after.difference(before):
        raise TelegramError("Изменение фото не подтверждено.")


async def read_text(api, key):
    method = "getMyName" if key == "name" else "getMyDescription"
    response = await api.call(method)
    if not isinstance(response, dict) or not isinstance(response.get(key), str):
        raise TelegramError("Не удалось получить текущее значение.")
    return response[key]


async def set_text(api, key, value):
    method = "setMyName" if key == "name" else "setMyDescription"
    if await api.call(method, **{key: value}) is not True:
        raise TelegramError("Telegram не подтвердил установку.")
    if await read_text(api, key) != value:
        raise TelegramError("Прочитанное значение отличается от заданного.")


async def apply(api, store, username, fields=None):
    target = {"name": NAME, "description": description(username)}
    report = {}
    for key in FIELDS:
        if fields is not None and key not in fields:
            continue
        try:
            if key == "photo":
                await set_photo(api)
            else:
                original = store.get("branding_original", {})
                if key not in original:
                    original[key] = await read_text(api, key)
                    store.set("branding_original", original)
                await set_text(api, key, target[key])
        except TelegramError as exc:
            report[key] = f"Telegram HTTP {exc.code}" if exc.code else "результат не подтверждён"
            if key == "photo" and exc.code in (400, 404):
                report[key] += ". Проверьте Bot API или задайте фото через @BotFather → /setuserpic."
        except ValueError as exc:
            report[key] = str(exc)
        else:
            report[key] = None
    return report


async def restore(api, store):
    original = store.get("branding_original", {})
    failed = []
    for key in ("description", "name"):
        if key in original:
            try:
                await set_text(api, key, original[key])
            except TelegramError:
                failed.append(FIELDS[key])
    notes = []
    if failed:
        notes.append("Не восстановлено через Telegram — " + ", ".join(failed) + ". Проверьте @BotFather.")
    if not original:
        notes.append("Старое оформление неизвестно. Проверьте описание в @BotFather.")
    notes.append("Прежнее фото автоматически не восстанавливается.")
    return " ".join(notes)
