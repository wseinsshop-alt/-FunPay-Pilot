"""Manage the verified profile photo, display name and long description."""

import hashlib
import os
import tempfile
from pathlib import Path

from .errors import InputError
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


UPLOAD = "📷 Загрузить оригинал"


def avatar(store=None):
    roots = [Path(os.environ.get("PILOT_AVATAR_FILE", "assets/avatar.jpg"))]
    if "PILOT_AVATAR_FILE" not in os.environ:
        roots.append(Path("assets/pilot.jpg"))
    valid = {AVATAR_SHA256, "d7039be664b4647f61f7b2d49583a46196df55b2829b4e1162f22863bf0902b8"}
    if store is not None:
        roots.insert(0, store.path.parent / "avatar.jpg")
        valid.add(store.get("avatar_digest"))
    for path in roots:
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 1_000_000:
                continue
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() in valid:
                return data
        except OSError:
            continue
    return None


def save_original(store, data):
    if (
        not isinstance(data, bytes)
        or not 4 < len(data) <= 1_000_000
        or not data.startswith(b"\xff\xd8\xff")
        or not data.endswith(b"\xff\xd9")
    ):
        raise InputError("Требуется исходный файл JPEG.")
    path = store.path.parent / "avatar.jpg"
    if avatar(store) is not None or path.is_symlink():
        raise InputError("Оригинал уже сохранён или путь недоступен.")
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".photo-")
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(tmp, path)
        store.set("avatar_digest", hashlib.sha256(data).hexdigest())
    finally:
        Path(tmp).unlink(missing_ok=True)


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
    digest = hashlib.sha256(image).hexdigest()
    if (
        before
        and sorted(before) == store.get(f"photo_ids:{uid}")
        and store.get(f"photo_digest:{uid}") == digest
    ):
        return
    if await api.call("setMyProfilePhoto", jpeg=image) is not True:
        raise TelegramError()
    after = await _photo(api, uid)
    if not after.difference(before):
        raise TelegramError()
    with store.tx():
        store.set(f"photo_ids:{uid}", sorted(after))
        store.set(f"photo_digest:{uid}", digest)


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
    image = avatar(store)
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
