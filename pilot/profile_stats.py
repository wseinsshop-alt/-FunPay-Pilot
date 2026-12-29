"""Read-only statistics for the currently loaded sales page.

Inspired by the feature set of Advanced Profile Stat. No Cardinal dependency.
Do not infer missing dates, prices, payout times or entire-account totals.
"""

import re
from decimal import Decimal, InvalidOperation

from .funpay import order_counts

CURRENCIES = {"₽": "RUB", "$": "USD", "€": "EUR", "RUB": "RUB", "USD": "USD", "EUR": "EUR"}
WINDOWS = (("day", 86400), ("week", 604800), ("month", 2592000))


def age_range(raw):
    """Bounds for a rounded-down relative age. None for unsupported formats."""
    if not isinstance(raw, str):
        return None
    match = re.fullmatch(
        r"(\d{1,5})\s*(сек(?:унд[аы]?)?|мин(?:ут[аы]?)?|час(?:а|ов)?|день|дня|дней|недел[яиюь]|"
        r"seconds?|minutes?|hours?|days?|weeks?)\.?\s*(?:назад|ago)?",
        raw.strip().casefold(),
    )
    if not match:
        return None
    count, unit = int(match[1]), match[2]
    factor = (
        1 if unit.startswith(("сек", "sec")) else
        60 if unit.startswith(("мин", "min")) else
        3600 if unit.startswith(("час", "hour")) else
        86400 if unit.startswith(("д", "day")) else 604800
    )
    return count * factor, (count + 1) * factor


def price_value(raw):
    if not isinstance(raw, str):
        return None
    match = re.fullmatch(
        r"(\d[\d \u00a0\u202f]{0,20}(?:[.,]\d{1,8})?)\s*(RUB|USD|EUR|₽|\$|€)", raw.strip()
    )
    if not match:
        return None
    try:
        amount = Decimal(re.sub(r"[ \u00a0\u202f]", "", match[1]).replace(",", "."))
    except InvalidOperation:
        return None
    return CURRENCIES[match[2]], amount


def page_summary(orders):
    """Count only explicitly closed/refunded orders, deduplicated by ID."""
    groups = {"completed": [], "cancelled": []}
    seen = set()
    for order in orders:
        if order["id"] in seen:
            continue
        seen.add(order["id"])
        counts = order_counts([order])
        for kind in groups:
            if counts[kind]:
                groups[kind].append(order)
    out = {}
    for kind, entries in groups.items():
        totals = {}
        missing = 0
        for order in entries:
            parsed = price_value(order.get("price"))
            if parsed is None:
                missing += 1
                continue
            currency, amount = parsed
            totals[currency] = totals.get(currency, Decimal(0)) + amount
        result = {"total": len(entries), "amounts": {k: format(v, "f") for k, v in totals.items()},
                  "unknown_prices": missing}
        for name, seconds in WINDOWS:
            known = sum(1 for order in entries if (age := age_range(order.get("date"))) is not None
                        and age[1] <= seconds)
            uncertain = sum(1 for order in entries if (age := age_range(order.get("date"))) is None
                            or age[0] < seconds < age[1])
            result[name] = {"count": known, "uncertain": uncertain}
        out[kind] = result
    return out
