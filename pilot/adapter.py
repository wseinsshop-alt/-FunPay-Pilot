"""Read-only account monitor, running inside the Telegram service."""
import asyncio
import os
import re
import time
from datetime import datetime, timezone

from cryptography.fernet import InvalidToken
from .funpay import FunPayClient, EventPlugins, PilotError, order_counts
from .telegram import TelegramError


def save_key(store, key):
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", key):
        raise ValueError("Неверный формат ключа.")
    store.set("funpay_key_cipher", store.cipher.encrypt(key.encode()).decode("ascii"))
    store.set("funpay_live", {"connected": False, "reason": "Проверка нового ключа."})


def load_key(store):
    encrypted = store.get("funpay_key_cipher")
    if encrypted is None:
        return os.environ.get("PILOT_GOLDEN_KEY", "")
    if encrypted == "":
        return ""
    try:
        return store.cipher.decrypt(encrypted.encode("ascii")).decode("ascii")
    except (InvalidToken, ValueError, UnicodeError, AttributeError):
        raise PilotError("Не удалось прочитать ключ.") from None


def key_configured(store):
    value = store.get("funpay_key_cipher")
    return bool(os.environ.get("PILOT_GOLDEN_KEY")) if value is None else bool(value)


async def monitor(store, api, admins, stop, changed):
    client = None
    plugins = EventPlugins()
    optional_blocked = set()
    while not stop.is_set():
        changed.clear()
        try:
            if client is None:
                key = load_key(store)
                if not key:
                    store.set("funpay_live", {"connected": False, "reason": "Ключ не настроен."})
                    await changed.wait()
                    continue
                client = FunPayClient(key, os.environ.get("PILOT_USER_AGENT", "FunPay-Pilot/1.0"))
                optional_blocked.clear()
                del key
            def fetch():
                profile = client.profile()
                orders = client.orders()
                chats = client.chats()
                details = {}
                if "details" not in optional_blocked:
                    try:
                        details = client.details()
                    except PilotError:
                        optional_blocked.add("details")
                if "rating" not in optional_blocked:
                    try:
                        rating = client.rating()
                        if rating:
                            details["rating"] = rating
                    except PilotError:
                        optional_blocked.add("rating")
                return profile, orders, chats, details
            profile, orders, chats, details = await asyncio.to_thread(fetch)
            if changed.is_set():
                client = None
                plugins = EventPlugins()
                continue
            now = time.time()
            snap = {
                "account": profile["username"],
                "balance": profile["balance"] or "не отображается",
                **order_counts(orders),
                **details,
                "observed_at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
            }
            store.set("funpay_live", {
                "connected": True, "checked_at": now, "snapshot": snap,
                "reason": "Профиль, список заказов и чатов доступны для чтения.",
            })
            for event in plugins.update(orders, chats):
                label = {
                    "new_order": "📦 Новый заказ",
                    "order_status": "🧩 События плагинов",
                    "unread_chat": "💬 Новое сообщение",
                }[event["type"]]
                if not store.get("notice:"+label, True) or store.get("sleep", False):
                    continue
                message = label if event["type"] != "order_status" else "Изменился статус заказа. Проверьте его на сайте."
                for uid in admins:
                    try:
                        await api.send(uid, message)
                    except TelegramError:
                        pass
        except PilotError:
            client = None
            plugins = EventPlugins()
            if changed.is_set():
                continue
            store.set("funpay_live", {"connected": False, "reason": "Доступ не подтверждён. Проверьте ключ и разрешение на доступ."})
            await changed.wait()
            continue
        try:
            await asyncio.wait_for(changed.wait(), timeout=120)
            client = None
            plugins = EventPlugins()
        except asyncio.TimeoutError:
            pass
