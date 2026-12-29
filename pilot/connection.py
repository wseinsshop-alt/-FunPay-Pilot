"""Read the authenticated seller's profile. Optional sources fail independently."""

import hashlib
import os
import re
import time

from .funpay import (
    AccessDenied,
    FunPayClient,
    PilotError,
    RateLimited,
    ResponseError,
    SessionMissing,
    TemporaryError,
    order_counts,
)
from .inventory import valid_order
from .orders import read_orders
from .permissions import permitted
from .profile_stats import page_stats
from .settings import order_state


def allowed():
    return permitted("read")


def normalize(key):
    key = key.strip()
    if key.startswith("golden_key="):
        key = key.removeprefix("golden_key=").removesuffix(";").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", key):
        raise ValueError("Неверный формат ключа.")
    return key


def fetch(key, *, include_events=False, chat_blocked=False, blocked=(), lot_id=None, client=None):
    if not allowed():
        raise PermissionError("Чтение аккаунта не разрешено.")
    client = client or FunPayClient(normalize(key), "FunPay-Pilot")
    profile = client.profile()
    if type(profile.get("id")) is not int or profile["id"] <= 0 or not profile.get("username"):
        raise PilotError("Профиль не подтверждён.")
    snap = {"id": profile["id"], "account": profile["username"], "observed_at": int(time.time())}
    if profile.get("balance") not in (None, ""):
        snap["balance"] = profile["balance"]
    disabled = set(blocked)
    if chat_blocked:
        disabled.add("chats")

    def read(name, method):
        if name in disabled:
            return None
        try:
            return method()
        except AccessDenied as exc:
            if getattr(exc, "status", None) != 403:
                raise
            disabled.add(name)
        except (RateLimited, SessionMissing):
            raise
        except ResponseError as exc:
            if exc.status in (404, 405):
                disabled.add(name)
        except (TemporaryError, PilotError):
            return None
        return None

    details = read("details", client.details)
    if isinstance(details, dict):
        for k in (
            "balance",
            "available",
            "currency",
            "balances",
            "available_balances",
            "deal_balances",
            "rating",
            "review_count",
        ):
            if details.get(k) is not None and details[k] != "":
                snap[k] = details[k]
    result = read("orders", client.orders)
    if isinstance(result, list) and (result or getattr(client, "orders_confirmed", False) is True):
        # Deduplicate before computing money or deciding which order gets an action.
        dedup = {}
        for row in result:
            if valid_order(row.get("id")):
                dedup.setdefault(row["id"], row)
        rows = list(dedup.values())[:1000]
        if include_events and rows and os.getenv("PILOT_ORDER_DETAILS_ALLOWED", "1") == "1":
            facts = read("order_details", lambda: read_orders(client, list(dedup)[:100]))
            if isinstance(facts, dict):
                snap["_facts"] = {oid: order.facts() for oid, order in facts.items()}
                for oid, order in facts.items():
                    item = dedup[oid]
                    item["status"] = order.state
                    if order.created_at is not None:
                        item["created_at"] = order.created_at
        snap["_orders"] = {o["id"]: order_state(o) for o in rows}
        snap.update(order_counts(rows))
        snap["scope"] = "page" if client.more_sales is not False or len(rows) < len(result) else "sales"
        snap["sales_stats"] = page_stats(rows, now=snap["observed_at"])
    lot_id = str(lot_id or os.environ.get("PILOT_BALANCE_LOT_ID", "")).strip()
    if re.fullmatch(r"[1-9][0-9]{0,18}", lot_id):
        balance = read("balance_lot", lambda: client.lot_balance(lot_id))
        if isinstance(balance, dict):
            for field in ("balances", "available_balances"):
                if balance.get(field):
                    snap[field] = {**snap.get(field, {}), **balance[field]}
    if (
        include_events
        and os.getenv("PILOT_PROFILE_ALLOWED", "1") == "1"
        and ("rating" not in snap or permitted("raise") or permitted("sleep"))
    ):
        rating = read("rating", client.rating)
        if isinstance(rating, str) and rating:
            snap["rating"] = rating
        if isinstance(getattr(client, "listed", None), dict):
            snap["_lots"] = client.listed
    if include_events and os.getenv("PILOT_CHAT_READ_ALLOWED", "1") == "1":
        chats = read("chats", client.chats)
        if isinstance(chats, list):
            snap["_chats"] = {
                str(c["id"]): {
                    "unread": bool(c.get("unread")),
                    "fingerprint": hashlib.sha256(
                        str(c.get("last_id") or c.get("message", "")).encode()
                    ).hexdigest(),
                }
                for c in chats[:500]
                if c.get("id")
            }
    if disabled:
        snap["_blocked_sources"] = sorted(disabled)
        if "chats" in disabled:
            snap["_chat_blocked"] = True
    return snap
