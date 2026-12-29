"""Read-only account monitor, running inside the Telegram service."""
import asyncio
import os
import time
from datetime import datetime, timezone

from .funpay import FunPayClient, EventPlugins, PilotError
from .telegram import TelegramError


async def monitor(store, api, admins, stop):
    key = os.environ.get("PILOT_GOLDEN_KEY", "")
    if not key:
        store.set("funpay_live", {
            "connected": False, "reason": "Ключ не настроен на VPS.",
        })
        return
    try:
        client = FunPayClient(key, os.environ.get("PILOT_USER_AGENT", "FunPay-Pilot/1.0"))
    except PilotError:
        store.set("funpay_live", {"connected": False, "reason": "Неверные настройки ключа."})
        return
    del key
    plugins = EventPlugins()
    def fetch():
        profile = client.profile()
        return profile, client.orders(), client.chats()
    while not stop.is_set():
        try:
            profile, orders, chats = await asyncio.to_thread(fetch)
            now = time.time()
            snap = {
                "account": profile["username"],
                "balance": profile["balance"] or "не отображается",
                "observed_at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
            }
            # A trade page may be paginated; do not present its length as all-time totals.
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
                if not store.get("notice:"+label, True):
                    continue
                if store.get("sleep", False):
                    continue
                message = label
                if event["type"] == "order_status":
                    message = "Изменился статус заказа. Проверьте его на сайте."
                for uid in admins:
                    try:
                        await api.send(uid, message)
                    except TelegramError:
                        pass
        except PilotError:
            store.set("funpay_live", {
                "connected": False, "reason": "Доступ не подтверждён или изменился формат ответа. Мониторинг остановлен.",
            })
            return
        try:
            await asyncio.wait_for(stop.wait(), timeout=120)
        except asyncio.TimeoutError:
            pass
