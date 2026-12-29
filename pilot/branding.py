"""Apply the agreed local artwork and profile text using Telegram's Bot API."""
import hashlib
import os
from pathlib import Path
from .telegram import TelegramError

NAME = "✈️ FunPay • Pilot"
AVATAR_SHA256 = "78e0388a1d3a1011387de763f409de0698ebfc79303911a83bd3d5161bfc26be"


def description(username):
    return (
        f"Панель управления и автоматизации FunPay пользователя {username}.\n\n"
        "🔑 Управление аккаунтом\n🧩 Система плагинов\n⚙️ Гибкие настройки\n🟢 Круглосуточная работа"
    )


def avatar():
    path = Path(os.environ.get("PILOT_AVATAR_FILE", "assets/avatar.jpg"))
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 100_000:
        return None
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != AVATAR_SHA256:
        return None
    return data


async def apply(api, store, username):
    original = store.get("branding_original")
    if original is None:
        try:
            name = await api.call("getMyName")
            desc = await api.call("getMyDescription")
            original = {"name": name["name"], "description": desc["description"]}
            store.set("branding_original", original)
        except (TelegramError, KeyError, TypeError):
            return "Не удалось сохранить исходное оформление. Изменения отменены."
    steps = [
        ("Название", "setMyName", {"name": NAME}),
        ("Описание", "setMyDescription", {"description": description(username)}),
    ]
    image = avatar()
    if image is not None:
        steps.append(("Аватарка", "setMyProfilePhoto", {"jpeg": image}))
    results = []
    for label, method, params in steps:
        try:
            ok = await api.call(method, **params)
            results.append(f"{'✅' if ok is True else '⚠️'} {label}")
        except TelegramError:
            results.append(f"⚠️ {label} — Telegram отклонил запрос")
    if image is None:
        results.append("⚠️ Аватарка — исходный JPEG не найден или не совпадает.")
    return "Оформление:\n" + "\n".join(results)


async def restore(api, store):
    original = store.get("branding_original")
    if not isinstance(original, dict):
        return ""
    failures = []
    for label, method, params in (
        ("название", "setMyName", {"name": original["name"]}),
        ("описание", "setMyDescription", {"description": original["description"]}),
    ):
        try:
            if await api.call(method, **params) is not True:
                failures.append(label)
        except TelegramError:
            failures.append(label)
    suffix = "Исходное фото автоматически не восстанавливается."
    return ("Не удалось восстановить: " + ", ".join(failures) + ". " if failures else
            "Исходное название и описание восстановлены. ") + suffix
