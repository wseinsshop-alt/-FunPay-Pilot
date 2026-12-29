"""Strict projection of /api/orders/get. Neither customer messages nor secrets are retained."""

import json
import re
from dataclasses import dataclass
from datetime import datetime

from .funpay import PilotError
from .inventory import valid_lot, valid_order

STATES = {
    "paid": "active",
    "closed": "completed",
    "refunded": "cancelled",
    "cancelled": "cancelled",
    "partially_refunded": "partial",
    "disputed": "disputed",
    "dispute": "disputed",
    "arbitration": "disputed",
}


def identifier(raw):
    if type(raw) not in (str, int) or not re.fullmatch(r"[1-9][0-9]{0,19}", str(raw)):
        raise ValueError
    return str(raw)


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.utcoffset() is not None and dt.year >= 2000:
            return int(dt.timestamp())
    except (ValueError, OverflowError, OSError):
        pass
    return None


@dataclass(frozen=True)
class Order:
    oid: str
    seller: str
    buyer: str
    node: str | None
    state: str
    disputed: bool | None
    lot: str | None
    qty: int | None
    manual_lot: bool
    native_delivery: bool
    review: int | None
    replied: bool | None
    visible: bool
    created_at: int | None
    paid_at: int | None

    @property
    def safe_paid(self):
        return self.state == "active" and self.disputed is False and self.node is not None

    def facts(self):
        return {
            key: value
            for key, value in {
                "buyer": self.buyer,
                "lot": self.lot,
                "qty": self.qty,
                "disputed": self.disputed,
                "native_delivery": self.native_delivery,
                "review": self.review,
                "replied": self.replied,
            }.items()
            if value is not None
        }


def parse_order(item, oid, expected):
    try:
        if not valid_order(oid) or item["order_uid"] != oid or item.get("role") != "seller":
            raise ValueError
        seller = identifier(item["seller"]["user_id"])
        buyer = identifier(item["buyer"]["user_id"])
        if seller != str(expected) or buyer == seller:
            raise ValueError
        node = (item.get("chat") or {}).get("node_name")
        if node not in (f"users-{seller}-{buyer}", f"users-{buyer}-{seller}"):
            node = None
        state = STATES.get(item["status"], "unknown")
        if state == "active" and any(
            item.get(k) for k in ("refunded_at", "partially_refunded_at", "closed_at")
        ):
            state = "unknown"
        flags = [
            item[k]
            for k in ("is_disputed", "disputed", "dispute", "in_dispute", "arbitration", "has_dispute")
            if k in item
        ]
        disputed = None
        if state == "disputed" or any(
            v is True or (isinstance(v, dict) and v.get("status") == "open") for v in flags
        ):
            disputed = True
            state = "disputed"
        elif flags and all(v is False for v in flags):
            disputed = False
        detail = item.get("type_data") or {}
        lot = str(detail.get("offer_id"))
        if (item.get("section") or {}).get("type_id") != "lot" or not valid_lot(lot):
            lot = None
        qty = detail.get("amount")
        if isinstance(qty, str) and re.fullmatch(r"[1-9][0-9]{0,2}", qty):
            qty = int(qty)
        if isinstance(qty, float) and qty.is_integer():
            qty = int(qty)
        if type(qty) is not int or not 1 <= qty <= 100:
            qty = None
        secrets = detail.get("secrets")
        manual = detail.get("auto_delivery") is False and secrets in ([], None)
        native = bool(
            detail.get("auto_delivery") is True
            and qty
            and isinstance(secrets, list)
            and len(secrets) == qty
            and all(isinstance(s, dict) and isinstance(s.get("value"), str) and s["value"] for s in secrets)
        )
        review = None
        replied = None
        visible = False
        if "review" in item:
            data = item["review"]
            if data is None:
                review = 0
            elif isinstance(data, dict):
                stars = data.get("rating")
                if type(stars) is int and 1 <= stars <= 5:
                    if "author_id" in data and identifier(data["author_id"]) != buyer:
                        raise ValueError
                    review = stars
                    visible = data.get("hidden") is False
                elif "rating" in data and stars is None:
                    review = 0
                if "reply" in data and (data["reply"] is None or isinstance(data["reply"], str)):
                    replied = bool(data["reply"])
        return Order(
            oid,
            seller,
            buyer,
            node,
            state,
            disputed,
            lot,
            qty,
            manual,
            native,
            review,
            replied,
            visible,
            timestamp(item.get("created_at")),
            timestamp(item.get("paid_at")),
        )
    except (KeyError, TypeError, AttributeError, ValueError):
        raise PilotError("Площадка не подтвердила заказ продавца.") from None


def read_orders(client, ids):
    ids = list(dict.fromkeys(ids))
    if not ids or len(ids) > 100 or not all(valid_order(oid) for oid in ids):
        raise PilotError("Неверный список заказов.")
    raw = client._request(
        "/api/orders/get", json_body={"order_uids": ids, "include": ["users", "review", "details"]}
    )
    try:
        result = json.loads(raw)
        if result["status"] != "SUCCESS" or not isinstance(result["data"], dict):
            raise ValueError
        data = result["data"]
    except (KeyError, TypeError, ValueError):
        raise PilotError("Данные заказов не подтверждены.") from None
    confirmed = {}
    for oid in ids:
        if oid in data:
            try:
                confirmed[oid] = parse_order(data[oid], oid, client.account["id"])
            except PilotError:
                continue
    return confirmed


def read_one(client, oid):
    order = read_orders(client, [oid]).get(oid)
    if order is None:
        raise PilotError("Заказ не подтверждён для этого продавца.")
    return order
