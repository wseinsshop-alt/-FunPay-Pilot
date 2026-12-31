"""Read the authenticated seller's profile. Optional sources fail independently."""

import os
import re
import time

from . import feed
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
from .orders import check_order_header, read_orders
from .permissions import permitted
from .profile_stats import page_stats
from .settings import order_state


def allowed():
    return permitted("read")


def normalize(key):
    key = key.strip()
    match = re.fullmatch(r"(?i:golden_key)\s*=\s*([^;]+);?", key)
    if match:
        key = match[1].strip()
    if len(key) >= 2 and key[0] == key[-1] and key[0] in ("'", '"'):
        key = key[1:-1]
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", key):
        raise ValueError("Неверный формат ключа.")
    return key


def detail_batch(pending, changes, sales, previous, snap):
    """Keep space for recent events and rotate through older orders on busy accounts."""
    queue = list(dict.fromkeys([*list(pending)[:50], *changes, *pending]))
    if len(queue) >= 100:
        return queue[:100]
    rest = [oid for oid in sales if oid not in pending and oid not in changes]
    capacity = 100 - len(queue)
    if len(rest) <= capacity:
        return queue + rest
    # Keep the newest rows in every request, including when Runner is unavailable.
    head = capacity // 2
    tail = rest[head:]
    start = previous.get("_detail_offset", 0) % len(tail)
    snap["_detail_offset"] = (start + capacity - head) % len(tail)
    return queue + rest[:head] + (tail[start:] + tail[:start])[: capacity - head]


def fetch(
    key, *, include_events=False, chat_blocked=False, blocked=(), lot_id=None, client=None, previous=None
):
    if not allowed():
        raise PermissionError("Чтение аккаунта не разрешено.")
    client = client or FunPayClient(normalize(key))
    profile = client.profile()
    if type(profile.get("id")) is not int or profile["id"] <= 0 or not profile.get("username"):
        raise PilotError("Профиль не подтверждён.")
    if previous and previous.get("id") and previous["id"] != profile["id"]:
        raise AccessDenied("Профиль изменился.")
    snap = {"id": profile["id"], "account": profile["username"], "observed_at": int(time.time())}
    previous = previous if previous and previous.get("id") == snap["id"] else {}
    if type(getattr(client, "is_seller", None)) is bool:
        snap["_seller"] = client.is_seller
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
    if include_events:
        if getattr(client, "csrf", None) == "" and hasattr(client, "ensure_session"):
            read("session", client.ensure_session)
        feed.collect(
            client,
            snap,
            previous,
            read,
            disabled,
            chats=os.getenv("PILOT_CHAT_READ_ALLOWED", "1") == "1",
            events=os.getenv("PILOT_EVENTS_ALLOWED", "1") == "1",
        )
    result = read("orders", client.orders)
    known = isinstance(result, list) and (bool(result) or getattr(client, "orders_confirmed", False) is True)
    feed.finish_sales_sync(snap, known)
    dedup = {}
    if known:
        for row in result:
            if valid_order(row.get("id")):
                dedup.setdefault(row["id"], row)
    rows = list(dedup.values())[:1000]
    changes = snap.get("_changes", {})
    pending = dict(previous.get("_pending_details", {}))
    for oid in changes:
        pending.setdefault(oid, 0)
    # Reserve room for earlier reads on a busy account. One API batch per cycle.
    ids = detail_batch(pending, changes, dedup, previous, snap)
    states = {}
    if include_events and ids and os.getenv("PILOT_ORDER_DETAILS_ALLOWED", "1") == "1":
        facts = read("order_details", lambda: read_orders(client, ids))
        for oid in ids:
            if oid not in pending:
                continue
            attempt = pending.pop(oid)
            if facts and oid in facts:
                continue
            if attempt < 4:
                pending[oid] = attempt + 1
            else:
                snap["_details_gap"] = True
        if pending:
            if len(pending) > 1000:
                snap["_details_gap"] = True
            snap["_pending_details"] = dict(list(pending.items())[:1000])
        if isinstance(facts, dict):
            # At most one extra order page per poll. A refused endpoint is left alone.
            candidates = sorted(oid for oid, order in facts.items() if order.check_header)
            if candidates and not {"orders", "order_page"}.intersection(disabled):
                last = previous.get("_header_cursor", "")
                recent = [oid for oid in candidates if "active" in changes.get(oid, ())]
                oid = recent[0] if recent else next((oid for oid in candidates if oid > last), candidates[0])
                snap["_header_cursor"] = oid
                verified = read("order_page", lambda: check_order_header(client, facts[oid]))
                if verified is not None:
                    facts[oid] = verified
            snap["_facts"] = {oid: order.facts() for oid, order in facts.items()}
            for oid, order in facts.items():
                if order.state == "unknown":
                    continue
                states[oid] = order.state
                if oid in dedup:
                    page_state = order_state(dedup[oid])
                    if page_state == "disputed" or (
                        page_state in {"completed", "cancelled", "partial"} and order.state == "active"
                    ):
                        states[oid] = page_state
                        if page_state == "disputed":
                            snap["_facts"][oid]["disputed"] = True
                    else:
                        dedup[oid]["status"] = order.state
                    if order.created_at is not None:
                        dedup[oid]["created_at"] = order.created_at
    if known:
        states.update({o["id"]: order_state(o) for o in rows})
    for oid, sequence in changes.items():
        # A feed signal can arrive between two reads. Never arm a reopened or disputed order.
        if sequence[-1] in {"disputed", "reopened", "partial", "cancelled", "completed"} and (
            states.get(oid) not in {"cancelled", "disputed", "partial"}
        ):
            states[oid] = sequence[-1]
        elif not states.get(oid) or states[oid] == "unknown":
            states[oid] = sequence[-1]
        if oid in dedup:
            dedup[oid]["status"] = states[oid]
        if states[oid] == "disputed" and oid in snap.get("_facts", {}):
            snap["_facts"][oid]["disputed"] = True
    if known:
        snap.update(order_counts(rows))
        snap["scope"] = "page" if client.more_sales is not False or len(rows) < len(result) else "sales"
        snap["sales_stats"] = page_stats(rows, now=snap["observed_at"])
    if known or states or snap.get("_feed_ready"):
        snap["_orders"] = states
        if not known:
            snap["_feed_only"] = True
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
            if client.listed:
                # The catalog describes public sections, never ownership or visibility.
                sections = set(client.listed.values())
                names = previous.get("_section_names", {})
                checked = previous.get("_catalog_checked", 0)
                if 0 <= snap["observed_at"] - checked < 86400:
                    snap["_catalog_checked"] = checked
                elif "catalog" not in disabled:
                    current = read("catalog", lambda: client.catalog(sections))
                    if isinstance(current, dict):
                        names = current
                        snap["_catalog_checked"] = snap["observed_at"]
                snap["_section_names"] = {k: v for k, v in names.items() if k in sections}
        if type(getattr(client, "online", None)) is bool:
            snap["_online"] = client.online
        if type(getattr(client, "review_count", None)) is int:
            snap.setdefault("review_count", client.review_count)
    if isinstance(getattr(client, "csrf", None), str):
        snap["_session_ready"] = bool(client.csrf)
    if disabled:
        snap["_blocked_sources"] = sorted(disabled)
        if "chats" in disabled:
            snap["_chat_blocked"] = True
    return snap
