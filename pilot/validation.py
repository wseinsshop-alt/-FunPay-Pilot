"""Validation shared between Telegram prompts, trusted local command input, and offline fixtures."""

import json
import re
import time
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from string import Formatter

from .errors import InputError
from .inventory import valid_id, valid_lot

SAMPLE = {
    "product": "LICENSE-DEMO-001\nLICENSE-DEMO-002",
    "order_id": "DEMO123",
    "buyer": "Пример",
    "quantity": 2,
    "lot": "Пример товара",
}
CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
CURRENCY = re.compile("[A-Z]{3}")


def amount_minor(text, *, zero=False):
    if not isinstance(text, str) or not re.fullmatch(r"[0-9]{1,10}(?:[.,][0-9]{1,2})?", text):
        raise InputError("Введите сумму с точностью до двух знаков.")
    value = int(Decimal(text.replace(",", ".")) * 100)
    if value > 10**11 or value < (0 if zero else 1):
        raise InputError("Сумма вне диапазона.")
    return value


def threshold(text):
    parts = text.split()
    if len(parts) != 2 or not CURRENCY.fullmatch(parts[1].upper()):
        raise InputError("Пример ввода — 500.00 RUB.")
    return {"minor": amount_minor(parts[0]), "currency": parts[1].upper()}


def format_minor(amount, currency):
    return f"{amount // 100}.{amount % 100:02d} {currency}"


def preview_template(key, text):
    if not text.strip() or len(text) > 1500 or any(ord(ch) < 32 and ch != "\n" for ch in text):
        raise InputError("Нужен непустой текст до 1500 символов.")
    if re.search(
        r"(?i)(?:golden_key|pilot_token|password|пароль)\s*[:=]|\b[0-9]{6,}:[a-z0-9_-]{20,}", text
    ):
        raise InputError("В шаблонах запрещены секреты и данные для входа.")
    if key != "delivery_template":
        return text
    # Deliberately disallow attribute/index lookups, format specs and nested fields.
    try:
        fields = [(name, fmt, conv) for _, name, fmt, conv in Formatter().parse(text) if name is not None]
        if sum(name == "product" for name, _, _ in fields) != 1 or any(
            name not in SAMPLE or fmt or conv for name, fmt, conv in fields
        ):
            raise ValueError
        return text.format_map(SAMPLE)
    except (ValueError, TypeError, KeyError, IndexError):
        raise InputError("Нужна ровно одна переменная {product}. Проверьте имена переменных.") from None


def delivery_text(template, codes, order, buyer, lot):
    preview_template("delivery_template", template)
    if (
        not codes
        or not valid_id(order)
        or any(not part.isprintable() or not 1 <= len(part) <= 120 for part in (buyer, lot))
    ):
        raise InputError("Проверьте имя, лот и резерв.")
    return template.format_map(
        {"order_id": order, "buyer": buyer, "lot": lot, "product": "\n".join(codes), "quantity": len(codes)}
    )


def day_numbers(value):
    if not re.fullmatch(r"[1-7](?:\s*,\s*[1-7]){0,6}", value):
        raise InputError("Укажите номера дней от 1 до 7 через запятую.")
    return sorted({int(x) - 1 for x in value.split(",")})


def date_value(value):
    if not isinstance(value, str):
        raise InputError("Не задана дата.")
    date = datetime.fromisoformat(value)
    if date.tzinfo is None or not 0 <= date.timestamp() < 4_102_444_800:
        raise InputError("Ожидается время с часовым поясом.")
    return date.astimezone(UTC)


def snapshot(path):
    if path.stat().st_size > 32768:
        raise InputError("Слишком большой файл.")
    v = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(v, dict) or set(v) - {
        "account",
        "rating",
        "reviews",
        "balance",
        "available",
        "currency",
        "active",
        "completed",
        "cancelled",
        "observed_at",
    }:
        raise InputError("Неизвестные поля.")
    if (
        not isinstance(v.get("account"), str)
        or not 1 <= len(v["account"]) <= 80
        or not v["account"].isprintable()
    ):
        raise InputError("Неверное имя аккаунта.")
    if not isinstance(v.get("currency"), str) or not CURRENCY.fullmatch(v["currency"]):
        raise InputError("Неверная валюта.")
    for key in ("balance", "available", "rating"):
        if key in v:
            if type(v[key]) not in (int, float, str):
                raise InputError("Неверная сумма или рейтинг.")
            try:
                amount_minor(str(v[key]), zero=True)
                d = Decimal(str(v[key]).replace(",", "."))
                if key == "rating" and d > 5:
                    raise ValueError
            except (InvalidOperation, ValueError):
                raise InputError("Неверная сумма или рейтинг.") from None
            v[key] = str(d)
    for key in ("active", "completed", "cancelled", "reviews"):
        if key in v and (type(v[key]) is not int or not 0 <= v[key] <= 10**9):
            raise InputError("Неверное количество.")
    if all(k in v for k in ("active", "completed", "cancelled")):
        v["total"] = sum(v[k] for k in ("active", "completed", "cancelled"))
    date = date_value(v.get("observed_at"))
    if date.timestamp() > time.time() + 60:
        raise InputError("Некорректное время снимка.")
    v["observed_at"] = date.isoformat()
    return v


def event_payload(kind, raw):
    p = json.loads(raw)
    if not isinstance(p, dict):
        raise InputError("Ожидается JSON-объект.")
    if kind == "review":
        if (
            set(p) - {"stars", "answered", "review_id"}
            or type(p.get("stars")) is not int
            or not 1 <= p["stars"] <= 5
            or type(p.get("answered", False)) is not bool
            or ("review_id" in p and not valid_id(p["review_id"]))
        ):
            raise InputError("Неверные данные отзыва.")
    elif kind == "balance":
        if (
            set(p) != {"amount_minor", "currency"}
            or type(p["amount_minor"]) is not int
            or not 0 <= p["amount_minor"] <= 10**11
            or not isinstance(p["currency"], str)
            or not CURRENCY.fullmatch(p["currency"])
        ):
            raise InputError("Неверная доступная сумма или валюта.")
    elif kind in ("paid_order", "delivered", "confirmed", "cancelled", "disputed"):
        if set(p) != {"order_id"} or not valid_id(p.get("order_id")):
            raise InputError("Неверный ID заказа.")
    elif kind == "raise_slot":
        if (
            not valid_id(p.get("section"))
            or set(p) - {"section", "available_at", "active", "supported", "lot"}
            or any(type(p.get(k, True)) is not bool for k in ("active", "supported"))
            or ("lot" in p and not valid_lot(p["lot"]))
        ):
            raise InputError("Неверные данные раздела.")
        if p.get("active", True) and p.get("supported", True):
            date_value(p.get("available_at"))
    else:
        raise InputError("Неизвестный тип события.")
    return p
