"""One subscription per seller. Commit runner tags and page cursors with the orders."""

import hashlib
import json
from urllib.parse import quote

from .funpay import PilotError, api_envelope, parse_chats
from .inventory import valid_order

# Only seller events are relevant. The order itself is re-read before any action.
STATES = {
    "order.paid": "active",
    "order.closed": "completed",
    "order.refunded": "cancelled",
    "order.partially_refunded": "partial",
    "order.reopened": "reopened",
    "order.disputed": "disputed",
    "order.dispute_opened": "disputed",
}


def token(value):
    return value if isinstance(value, str) and len(value) <= 1024 and value.isprintable() else ""


def poll(client, previous, chats, events):
    if not client.csrf or not client.account:
        raise PilotError("Нельзя подтвердить сессию для событий.")
    uid = client.account["id"]
    requests = []
    if chats:
        requests.append({"type": "chat_bookmarks", "id": uid, "tag": token(previous.get("chats"))})
    if events:
        requests.append({"type": "events", "id": uid, "tag": token(previous.get("events"))})
    raw = client._request(
        "/runner/",
        {
            "objects": json.dumps(requests),
            "request": "false",
            "csrf_token": client.csrf,
        },
    )
    try:
        result = json.loads(raw)
        items = result["objects"]
        if result.get("error") or not isinstance(items, list):
            raise ValueError
        objects = {}
        requested = {obj["type"] for obj in requests}
        for item in items:
            if not isinstance(item, dict):
                continue
            kind = item.get("type")
            if not isinstance(kind, str) or kind not in requested or str(item.get("id")) != str(uid):
                continue
            if kind in objects or item.get("error"):
                raise ValueError
            objects[kind] = item
        return objects
    except (ValueError, KeyError, TypeError, AttributeError):
        raise PilotError("Некорректный ответ ленты событий.") from None


def page(client, cursor):
    path = "/api/events/get"
    if cursor:
        path += "?after=" + quote(cursor, safe="")
    raw = client._request(path)
    try:
        data = api_envelope(raw)["data"]
        items = data["events"]
        after = token(data["next_cursor"])
        more, expired = data["has_more"], data["cursor_expired"]
        if (
            not after
            or type(more) is not bool
            or type(expired) is not bool
            or not isinstance(items, list)
            or len(items) > 1000
            or (more and after == cursor)
        ):
            raise ValueError
        events = {}
        if cursor and not expired:
            for item in items:
                if (
                    not isinstance(item, dict)
                    or not isinstance(item.get("type"), str)
                    or item["type"] not in STATES
                ):
                    continue
                order = item.get("order") or {}
                if not isinstance(order, dict):
                    continue
                oid = order.get("order_uid")
                if order.get("role") != "seller" or not valid_order(oid):
                    continue
                events.setdefault(oid, []).append(STATES[item["type"]])
        return after, more, expired, events
    except (KeyError, TypeError, AttributeError, ValueError):
        raise PilotError("Не удалось проверить события FunPay.") from None


def chat_fingerprints(html):
    return {
        str(c["id"]): {
            "unread": bool(c.get("unread")),
            "fingerprint": hashlib.sha256(str(c.get("last_id") or c.get("message", "")).encode()).hexdigest(),
        }
        for c in parse_chats(html)[:500]
        if c.get("id")
    }


def collect(client, snap, previous, read, disabled, *, chats=True, events=True):
    """Follow one page per tick. A saved in-progress read needs no new signal."""
    previous = previous if previous.get("id") == snap["id"] else {}
    state = dict(previous.get("_runner", {}))
    snap["_runner"] = state
    chats = chats and "chats" not in disabled
    events = events and "events" not in disabled
    poll_events = events and "pending" not in state
    if poll_events and not getattr(client, "events_started", False):
        state.pop("events", None)  # On startup, check for changes from the saved cursor.
    objects = {}
    if (chats or poll_events) and "runner" not in disabled:
        objects = read("runner", lambda: poll(client, state, chats, poll_events))
        if objects is not None and poll_events:
            client.events_started = True
    if objects is None or "runner" in disabled:
        state.pop("chats", None)
        if not events or "pending" not in state:
            return
        objects = {}
    for kind, field in (("chat_bookmarks", "chats"), ("events", "events")):
        if objects.get(kind, {}).get("data") is False:
            # The next fetch must verify the account before polling again.
            state.pop(field, None)
            snap["_runner_recheck"] = True
    if chats:
        obj = objects.get("chat_bookmarks")
        if obj is None and state.get("chats") and "_chats" in previous:
            snap["_chats"] = previous["_chats"]
        elif obj and isinstance(obj.get("data"), dict) and isinstance(obj["data"].get("html"), str):
            snap["_chats"] = chat_fingerprints(obj["data"]["html"])
            state["chats"] = token(obj.get("tag"))
        else:
            state.pop("chats", None)
    if not events or "baseline_cursor" in state:
        return
    signal = objects.get("events")
    if signal and signal.get("data") is False:
        return
    if "pending" not in state and signal and signal.get("data") is True:
        # A newer tag may arrive while paging. Acknowledge only the tag
        # that caused this read, and only once all pages have been consumed.
        state["pending"] = token(signal.get("tag"))
    if "pending" not in state:
        if state.get("cursor") and state.get("events"):
            snap["_feed_ready"] = True
        return
    cursor = token(state.get("cursor"))
    current = read("events", lambda: page(client, cursor))
    if current is None:
        return
    after, more, expired, changes = current
    if not cursor or expired:
        # A first or expired cursor marks the end, not a backlog. Catch up
        # through sales first, then drain events that arrived during that read.
        state["baseline_cursor"] = after
    else:
        state["cursor"] = after
        if not more:
            state["events"] = state.pop("pending")
    snap["_feed_ready"] = True
    if expired:
        snap["_feed_gap"] = True
    if changes:
        snap["_changes"] = changes


def finish_sales_sync(snap, confirmed):
    """The staged cursor and the sales baseline are committed with one snapshot."""
    state = snap.get("_runner", {})
    if confirmed and "baseline_cursor" in state:
        state["cursor"] = state.pop("baseline_cursor")
        snap["_feed_ready"] = True
