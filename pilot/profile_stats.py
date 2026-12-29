"""Conservative statistics from the loaded sales page, never all-account history."""

import re
import time
from decimal import Decimal

from .funpay import decimal_amount, order_counts

WINDOWS = (("day", 86400), ("week", 604800), ("month", 2592000))
CODES = {"₽": "RUB", "$": "USD", "€": "EUR", "RUB": "RUB", "USD": "USD", "EUR": "EUR"}


def age(raw):
    if not isinstance(raw, str):
        return None
    text = raw.strip().casefold()
    # Russian singular relative dates omit the leading one, e.g. «неделю назад».
    if text in {"секунду назад", "минуту назад", "час назад", "день назад", "неделю назад"}:
        text = "1 " + text
    match = re.fullmatch(
        r"(\d{1,5})\s*(сек(?:унд[ауы]?)?|мин(?:ут[ауы]?)?|час(?:а|ов)?|день|дня|дней|недел[яиюь]|"
        r"seconds?|minutes?|hours?|days?|weeks?)\.?\s*(?:назад|ago)?",
        text,
    )
    if not match:
        return None
    number, unit = int(match[1]), match[2]
    factor = (
        1
        if unit.startswith(("сек", "sec"))
        else 60
        if unit.startswith(("мин", "min"))
        else 3600
        if unit.startswith(("час", "hour"))
        else 86400
        if unit.startswith(("д", "day"))
        else 604800
    )
    return number * factor, (number + 1) * factor


def price(raw):
    if not isinstance(raw, str):
        return None
    match = re.fullmatch(r"(\d[\d \u00a0\u202f]{0,20}(?:[.,]\d{1,8})?)\s*(RUB|USD|EUR|₽|\$|€)", raw.strip())
    if not match:
        return None
    amount = decimal_amount(re.sub(r"[ \u00a0\u202f]", "", match[1]).replace(",", "."))
    if amount is None:
        return None
    return CODES[match[2]], Decimal(amount)


def summarize(orders):
    result = {"count": len(orders)}
    totals = {}
    for order in orders:
        value = price(order.get("price"))
        if value is None:
            # Do not advertise a subtotal as the full amount.
            return result
        code, amount = value
        totals[code] = totals.get(code, Decimal(0)) + amount
    if totals:
        result["amounts"] = {code: format(total, "f") for code, total in totals.items()}
    return result


def page_stats(orders, now=None):
    now = time.time() if now is None else now
    grouped = {"completed": [], "cancelled": []}
    seen = set()
    for order in orders:
        if order["id"] in seen:
            continue
        seen.add(order["id"])
        counts = order_counts([order])
        for kind in grouped:
            if counts[kind]:
                grouped[kind].append(order)
    out = {}
    for kind, entries in grouped.items():
        periods = {"page": summarize(entries)}
        for name, window in WINDOWS:
            members = []
            for entry in entries:
                if type(entry.get("created_at")) is int:
                    seconds = int(now) - entry["created_at"]
                    interval = (seconds, seconds + 1) if seconds >= 0 else None
                else:
                    interval = age(entry.get("date"))
                if interval is None or interval[0] < window < interval[1]:
                    break
                if interval[1] <= window:
                    members.append(entry)
            else:
                periods[name] = summarize(members)
        out[kind] = periods
    return out
