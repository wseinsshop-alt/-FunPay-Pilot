"""Settings vocabulary, schedule calculation and observed account events."""

import re
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from .funpay import order_counts

MSK = ZoneInfo("Europe/Moscow")
NOTICES = {
    "new_order": "📦 Новый заказ",
    "closed_order": "✅ Завершение заказа",
    "cancelled_order": "❌ Отмена заказа",
    "dispute": "⚖️ Открытие спора",
    "message": "💬 Новое сообщение",
    "review": "⭐ Новый отзыв",
    "rating": "📉 Изменение рейтинга",
    "balance": "💰 Изменение баланса",
    "available": "💸 Средства к выводу",
    "plugins": "🧩 События плагинов",
    "update": "🔄 Обновления бота",
    "system": "⚠️ Ошибки системы",
    "key": "🔑 Ошибка Golden Key",
}
INSTALL_UPDATE = "⬆️ Установить обновление"
DAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
TEST_NOTICE = "📨 Проверить доставку"
ALL_ON, ALL_OFF = "🔔 Включить всё", "🔕 Выключить всё"
SLEEP_ON, SLEEP_OFF = "🌙 Включить сейчас", "☀️ Выключить сейчас"
MANAGE_LOTS, PAUSE_ONLY = "📦 Приостанавливать лоты", "⏸ Только пауза поднятия"
HIDE_SHOWCASE = "🌙 Скрывать витрину"
SLEEP_STATUS = "🔄 Статус режима"
SCHEDULE = "🕒 Расписание"
EDIT_SCHEDULE = "✏️ Настроить расписание"
SCHEDULE_ON, SCHEDULE_OFF = "🟢 Включить расписание", "🔴 Выключить расписание"
CHECK_UPDATE = "🔄 Проверить версию"
APPLY = "✅ Применить"
RESET_STATS, FACTORY, REMOVE = "📊 Сброс статистики", "♻️ Заводской сброс", "🚫 Полная отвязка"


def minute(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
        raise ValueError("Укажи время в формате ЧЧ:ММ.")
    h, m = map(int, value.split(":"))
    return h * 60 + m


def parse_schedule(text):
    parts = text.strip().split(maxsplit=2)
    if len(parts) != 3:
        raise ValueError("Формат: 23:00 08:00 каждый день")
    start, end, raw = parts
    if minute(start) == minute(end):
        raise ValueError("Время начала и окончания должно отличаться.")
    presets = {"каждый день": list(range(7)), "будни": list(range(5)), "выходные": [5, 6]}
    normalized = raw.strip().casefold()
    if normalized in presets:
        days = presets[normalized]
    else:
        lookup = {name.casefold(): i for i, name in enumerate(DAYS)}
        names = [name.strip() for name in normalized.split(",")]
        if not names or any(name not in lookup for name in names):
            raise ValueError("Укажи дни: каждый день, будни, выходные или Пн,Ср,Пт.")
        days = sorted({lookup[name] for name in names})
    return {"start": start, "end": end, "days": days, "enabled": True}


def scheduled(schedule, now=None):
    if not schedule or not schedule.get("enabled"):
        return False
    now = datetime.now(MSK) if now is None else now.astimezone(MSK)
    m = now.hour * 60 + now.minute
    start, end = minute(schedule["start"]), minute(schedule["end"])
    days = schedule["days"]
    if start < end:
        return now.weekday() in days and start <= m < end
    return (now.weekday() in days and m >= start) or ((now.weekday() - 1) % 7 in days and m < end)


def sleeping(schedule, override, now=None):
    planned = scheduled(schedule, now)
    if override and override.get("until") and (now or datetime.now(MSK)).timestamp() >= override["until"]:
        return planned
    if override is not None and override.get("baseline") == planned:
        return bool(override["active"])
    return planned


def manual_override(schedule, active, now=None):
    now = (now or datetime.now(MSK)).astimezone(MSK)
    result = {"baseline": scheduled(schedule, now), "active": active}
    if schedule and schedule.get("enabled"):
        for i in range(9):
            for boundary in sorted((schedule["start"], schedule["end"])):
                local = (now + timedelta(days=i)).replace(
                    hour=minute(boundary) // 60, minute=minute(boundary) % 60, second=0, microsecond=0
                )
                if local > now and scheduled(schedule, local) != result["baseline"]:
                    result["until"] = int(local.timestamp())
                    return result
    return result


def order_state(order):
    if order.get("status") in {"disputed", "partial", "unpaid"}:
        return order["status"]
    counts = order_counts([order])
    return next((k for k in ("active", "completed", "cancelled") if counts[k]), "unknown")


def changed_amounts(old, new, *, increasing=False):
    if not isinstance(old, dict) or not isinstance(new, dict):
        return False
    for code in old.keys() & new.keys():
        try:
            a, b = Decimal(str(old[code])), Decimal(str(new[code]))
            if a.is_finite() and b.is_finite() and (b > a if increasing else b != a):
                return True
        except (InvalidOperation, ValueError):
            continue
    return False


def events(old, new):
    """Only observed transitions, no baseline flood; no customer text or names."""
    if not old or old.get("id") != new.get("id"):
        return []
    out = []
    before, after = old.get("_orders"), new.get("_orders")
    if isinstance(before, dict) and isinstance(after, dict):
        counts = {"new_order": 0, "closed_order": 0, "cancelled_order": 0}
        for oid, state in after.items():
            previous = before.get(oid)
            if state == "active" and oid not in before:
                counts["new_order"] += 1
            elif previous in {"active", "completed"} and state != previous:
                if state == "completed":
                    counts["closed_order"] += 1
                elif state == "cancelled":
                    counts["cancelled_order"] += 1
        labels = {
            "new_order": "Новых оплаченных заказов",
            "closed_order": "Заказов отмечено завершёнными",
            "cancelled_order": "Заказов отмечено отменёнными",
        }
        out.extend((kind, f"{labels[kind]}: {count}") for kind, count in counts.items() if count)
    before, after = old.get("_chats"), new.get("_chats")
    if isinstance(before, dict) and isinstance(after, dict):
        count = sum(
            1
            for cid, item in after.items()
            if item.get("unread")
            and (
                cid not in before
                or not before[cid].get("unread")
                or before[cid].get("fingerprint") != item.get("fingerprint")
            )
        )
        if count:
            out.append(("message", f"Обнаружено новых непрочитанных сообщений / чатов: {count}"))
    if changed_amounts(old.get("balances"), new.get("balances")):
        out.append(("balance", "Баланс FunPay изменился. Актуальная сумма в главном меню."))
    if changed_amounts(old.get("available_balances"), new.get("available_balances"), increasing=True):
        out.append(("available", "Доступная к выводу сумма увеличилась."))
    return out
