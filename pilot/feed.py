"""One subscription per seller. Commit runner tags and page cursors with the orders."""

import hashlib
import json
from urllib.parse import quote

from .funpay import PilotError, parse_chats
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
        requests.append(
            {"type": "chat_bookmarks", "id": uid, "tag": token(previous.get("chats")), "data": False}
        )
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
        for item in items:
            kind = item.get("type")
            if kind not in {"chat_bookmarks", "events"} or str(item.get("id")) != str(uid):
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
        envelope = json.loads(raw)
        data = envelope["data"]
        items = data["events"]
        after = token(data["next_cursor"])
        more, expired = data["has_more"], data["cursor_expired"]
        if (
            envelope["status"] != "SUCCESS"
            or not after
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
                order = item.get("order") or {}
                oid = order.get("order_uid")
                if order.get("role") != "seller" or not valid_order(oid):
                    continue
                kind = item.get("type")
                if kind in STATES:
                    events.setdefault(oid, []).append(STATES[kind])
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
    """No feed requests on a timer. Follow one page per tick after a runner signal."""
    previous = previous if previous.get("id") == snap["id"] else {}
    state = dict(previous.get("_runner", {}))
    snap["_runner"] = state
    chats = chats and "chats" not in disabled
    events = events and "events" not in disabled
    if not (chats or events) or "runner" in disabled:
        return
    objects = read("runner", lambda: poll(client, state, chats, events))
    if objects is None:
        # Without the previous snapshot, a tag alone cannot reconstruct unread chats.
        state.pop("chats", None)
        return
    if chats:
        obj = objects.get("chat_bookmarks")
        if obj is None and state.get("chats") and "_chats" in previous:
            snap["_chats"] = previous["_chats"]
        elif obj and isinstance(obj.get("data"), dict) and isinstance(obj["data"].get("html"), str):
            snap["_chats"] = chat_fingerprints(obj["data"]["html"])
            state["chats"] = token(obj.get("tag"))
        else:
            state.pop("chats", None)
    if not events:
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
    current = read("events", lambda: page(client, token(state.get("cursor"))))
    if current is None:
        return
    after, more, expired, changes = current
    state["cursor"] = after
    if not more:
        state["events"] = state.pop("pending")
    snap["_feed_ready"] = True
    if expired:
        snap["_feed_gap"] = True
    if changes:
        snap["_changes"] = changes
