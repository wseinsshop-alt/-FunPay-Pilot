"""Only the owner's original JPEG and the long public description are managed."""

import hashlib
import os
from pathlib import Path

from .telegram import TelegramError

NAME = "✈️ FunPay • Pilot"
AVATAR_SHA256 = "78e0388a1d3a1011387de763f409de0698ebfc79303911a83bd3d5161bfc26be"


def description(username):
    if (
        not isinstance(username, str)
        or not username.strip()
        or len(username) > 80
        or not username.isprintable()
    ):
        raise ValueError("Не удалось подтвердить ник.")
    return (
        f"Панель управления и автоматизации FunPay пользователя {username}.\n\n"
        "🔑 Управление аккаунтом\n🧩 Система плагинов\n⚙️ Гибкие настройки\n🟢 Круглосуточная работа"
    )


def avatar():
    path = Path(os.environ.get("PILOT_AVATAR_FILE", "assets/avatar.jpg"))
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 100_000:
            return None
        data = path.read_bytes()
    except OSError:
        return None
    if hashlib.sha256(data).hexdigest() == AVATAR_SHA256:
        return data
    return None


async def _read(api, key):
    method = "getMyName" if key == "name" else "getMyDescription"
    response = await api.call(method)
    if not isinstance(response, dict) or not isinstance(response.get(key), str):
        raise TelegramError()
    return response[key]


async def _write(api, key, value):
    method = "setMyName" if key == "name" else "setMyDescription"
    if await api.call(method, **{key: value}) is not True or await _read(api, key) != value:
        raise TelegramError()


async def _photo(api, uid):
    result = await api.call("getUserProfilePhotos", user_id=uid, offset=0, limit=1)
    if not isinstance(result, dict) or not isinstance(result.get("photos"), list):
        raise TelegramError()
    if not result["photos"] and result.get("total_count") == 0:
        return set()
    try:
        ids = {
            p["file_unique_id"]
            for p in result["photos"][0]
            if isinstance(p.get("file_unique_id"), str) and p["file_unique_id"]
        }
    except (IndexError, TypeError, AttributeError):
        raise TelegramError() from None
    if not ids:
        raise TelegramError()
    return ids


async def _set_photo(api, store, image):
    me = await api.call("getMe")
    if (
        not isinstance(me, dict)
        or type(me.get("id")) is not int
        or me["id"] <= 0
        or me.get("is_bot") is not True
    ):
        raise TelegramError()
    uid = me["id"]
    before = await _photo(api, uid)
    if before and sorted(before) == store.get(f"photo_ids:{uid}"):
        return
    if await api.call("setMyProfilePhoto", jpeg=image) is not True:
        raise TelegramError()
    after = await _photo(api, uid)
    if not after.difference(before):
        raise TelegramError()
    store.set(f"photo_ids:{uid}", sorted(after))


async def apply(api, store, username):
    target = {"name": NAME, "description": description(username)}
    try:
        previous = {key: await _read(api, key) for key in target}
    except TelegramError:
        return "Не удалось прочитать текущее оформление. Изменения отменены."
    if store.get("branding_original") is None:
        store.set("branding_original", previous)
    results = []
    for key, label in (("name", "Название"), ("description", "Описание")):
        try:
            if previous[key] != target[key]:
                await _write(api, key, target[key])
            results.append("✅ " + label)
        except TelegramError:
            results.append(f"⚠️ {label} — результат не подтверждён")
    image = avatar()
    if image is None:
        results.append("⚠️ Аватарка сохранена без изменений. Нужен оригинальный JPEG.")
    else:
        try:
            await _set_photo(api, store, image)
            results.append("✅ Аватарка")
        except TelegramError:
            results.append("⚠️ Аватарка — результат не подтверждён")
    return "Оформление\n" + "\n".join(results)


async def restore(api, store):
    original = store.get("branding_original")
    if not isinstance(original, dict):
        return ""
    failures = []
    for key, label in (("name", "название"), ("description", "описание")):
        if not isinstance(original.get(key), str):
            failures.append(label)
            continue
        try:
            await _write(api, key, original[key])
        except TelegramError:
            failures.append(label)
    return (
        ("Не восстановлено — " + ", ".join(failures) + ". ")
        if failures
        else "Исходное название и описание восстановлены. "
    ) + "Фото сохраняется."
