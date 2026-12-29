"""Read-only account transport retained from the previous Pilot implementation."""

from __future__ import annotations

import argparse
import getpass
import http.cookiejar
import json
import os
import re
import secrets
import sys
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import (
    HTTPCookieProcessor,
    HTTPRedirectHandler,
    Request,
    build_opener,
)

BASE = "https://funpay.com"
VOID = set("area base br col embed hr img input link meta param source track wbr".split())


class PilotError(Exception):
    pass


class ResponseError(PilotError):
    """Report only the status code, never a response or redirect target."""

    def __init__(self, status):
        self.status = status
        super().__init__(f"FunPay HTTP {status}. Запрос остановлен.")


class ProfileError(PilotError):
    """The existing account response cannot confirm an identity."""


class SessionMissing(PilotError):
    """The response explicitly indicates a signed-out session."""


class TemporaryError(PilotError):
    """Network disruption, distinct from an access denial or an invalid session."""


class AccessDenied(PilotError):
    """Stop the current read cycle. Do not retry refused or limited requests."""


@dataclass
class Element:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list = field(default_factory=list)

    def text(self):
        return " ".join(" ".join(c.text() if isinstance(c, Element) else c for c in self.children).split())

    def has(self, name):
        return name in self.attrs.get("class", "").split()

    def find(self, *, cls=None, tag=None):
        for c in self.children:
            if isinstance(c, Element):
                if (cls is None or c.has(cls)) and (tag is None or c.tag == tag):
                    yield c
                yield from c.find(cls=cls, tag=tag)

    def first(self, cls=None, tag=None):
        return next(self.find(cls=cls, tag=tag), None)


class Document(HTMLParser):
    def __init__(self, source):
        super().__init__(convert_charrefs=True)
        self.root = Element("document")
        self.stack = [self.root]
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attrs):
        node = Element(tag, {k: v or "" for k, v in attrs})
        self.stack[-1].children.append(node)
        if tag not in VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def value(node, cls):
    result = node.first(cls=cls)
    return result.text() if result else ""


def parse_account(html):
    root = Document(html).root
    body = root.first(tag="body")
    try:
        data = json.loads(body.attrs["data-app-data"]) if body else {}
        raw_id = data["userId"]
        if raw_id in (None, False, 0, "0", ""):
            raise SessionMissing("На странице нет активного сеанса.")
        if type(raw_id) not in (str, int):
            raise ValueError
        user_id = int(raw_id)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ProfileError("Не удалось распознать страницу профиля.") from None
    username = value(root, "user-link-name")
    if not username or user_id <= 0:
        raise ProfileError("Не удалось подтвердить имя и ID профиля.")
    return {
        "id": user_id,
        "username": username,
        "balance": value(root, "badge-balance"),
        "sales": value(root, "badge-trade"),
    }, str(data.get("csrf-token") or "")


def parse_api_account(payload):
    """Validate the account response before trusting any financial fields."""
    try:
        envelope = json.loads(payload)
        if not isinstance(envelope, dict) or envelope.get("status") != "SUCCESS":
            raise ValueError
        data = envelope["data"]
        if not isinstance(data, dict):
            raise ValueError
        raw_id = data["user_id"]
        username = data["username"]
        if type(raw_id) not in (int, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", str(raw_id)):
            raise ValueError
        if not isinstance(username, str) or not username.strip() or len(username) > 80 or not username.isprintable():
            raise ValueError
        if data.get("banned"):
            raise AccessDenied("Аккаунт ограничен площадкой.")
        return data, {"id": int(raw_id), "username": username}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ProfileError("FunPay не подтвердил профиль.") from None


def decimal_amount(raw):
    if raw is None or isinstance(raw, bool):
        return None
    try:
        amount = Decimal(str(raw))
        if amount.is_finite() and 0 <= amount <= Decimal("1e15") and -8 <= amount.as_tuple().exponent <= 15:
            return format(amount, "f")
    except (InvalidOperation, ValueError, TypeError):
        pass
    return None


def currency_code(value):
    code = str(value or "").upper()
    return {"₽": "RUB", "$": "USD", "€": "EUR"}.get(code, code)


def parse_account_details(payload, expected_id):
    """Amounts are grouped by currency; missing values are not zero."""
    data, profile = parse_api_account(payload)
    if profile["id"] != expected_id:
        raise ProfileError("ID профиля не совпадает.")
    totals = {}
    balances = data.get("balances")
    if isinstance(balances, dict):
        for code in ("RUB", "USD", "EUR"):
            entry = balances.get(code)
            raw = entry.get("amount") if isinstance(entry, dict) else None
            if (amount := decimal_amount(raw)) is not None:
                totals[code] = amount
    result = {}
    currency = currency_code(data.get("currency"))
    if currency in {"RUB", "USD", "EUR"}:
        result["currency"] = currency
    if totals:
        result["balances"] = totals
        if currency in totals:
            result["balance"] = totals[currency] + " " + currency
    return result


def parse_lot_balance(html, expected_id):
    """A read-only offer page may expose available and total balance separately."""
    profile, _ = parse_account(html)
    if profile["id"] != expected_id:
        raise ProfileError("ID профиля не совпадает.")
    root = Document(html).root
    methods = [node for node in root.find(tag="select") if node.attrs.get("name") == "method"]
    if len(methods) != 1:
        return {}
    attrs = methods[0].attrs
    result = {}
    for field, prefix in (("balances", "data-balance-total-"), ("available_balances", "data-balance-")):
        values = {}
        for code in ("RUB", "USD", "EUR"):
            if (amount := decimal_amount(attrs.get(prefix + code.lower()))) is not None:
                values[code] = amount
        if values:
            result[field] = values
    return result


def parse_rating(html):
    root = Document(html).root
    for cls in ("rating-value", "rating-score", "rating-number"):
        text = value(root, cls)
        if re.fullmatch(r"[0-5](?:[.,]\d{1,2})?", text):
            score = Decimal(text.replace(",", "."))
            if score <= 5:
                return str(score)
    return ""


def order_counts(orders):
    result = {"active": 0, "completed": 0, "cancelled": 0, "unknown": 0}
    seen = set()
    for order in orders:
        if order["id"] in seen:
            continue
        seen.add(order["id"])
        status = order.get("status", "").casefold().strip()
        if status in {"оплачен", "оплачено", "paid", "активен", "active", "оплачений"}:
            group = "active"
        elif status in {
            "закрыт",
            "закрыто",
            "closed",
            "completed",
            "завершён",
            "завершен",
            "выполнен",
            "закритий",
        }:
            group = "completed"
        elif status in {
            "возврат",
            "возврат средств",
            "refunded",
            "cancelled",
            "canceled",
            "отменён",
            "отменен",
            "отменено",
            "повернення",
        }:
            group = "cancelled"
        else:
            group = "unknown"
        result[group] += 1
    result["total"] = len(seen)
    return result


def parse_orders(html):
    root = Document(html).root
    result = []
    for row in root.find(cls="tc-item"):
        order_id = value(row, "tc-order").lstrip("#").strip()
        if not order_id:
            continue
        desc = row.first(cls="order-desc")
        title = desc.first(tag="div") if desc else None
        status = value(row, "tc-status")
        if row.has("warning"):
            status = "refunded"
        elif row.has("info"):
            status = "paid"
        result.append(
            {
                "id": order_id,
                "title": title.text() if title else value(row, "order-desc"),
                "buyer": value(row, "media-user-name"),
                "status": status,
                "price": value(row, "tc-price"),
                **({"date": date} if (date := value(row, "tc-date-left")) else {}),
            }
        )
    return result


def parse_chats(html):
    root = Document(html).root
    result = []
    for row in root.find(cls="contact-item"):
        node = row.attrs.get("data-id", "")
        if node:
            result.append(
                {
                    "id": node,
                    "user": value(row, "media-user-name"),
                    "message": value(row, "contact-item-message"),
                    "time": value(row, "contact-item-time"),
                    "unread": row.has("unread"),
                }
            )
    return result


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class FunPayClient:
    def __init__(self, key, user_agent):
        if not key or any(c.isspace() or c in ";,\r\n" for c in key):
            raise PilotError("Некорректный формат ключа.")
        jar = http.cookiejar.CookieJar()
        jar.set_cookie(
            http.cookiejar.Cookie(
                0,
                "golden_key",
                key,
                None,
                False,
                "funpay.com",
                False,
                False,
                "/",
                True,
                True,
                None,
                True,
                None,
                None,
                {},
                False,
            )
        )
        self.opener = build_opener(NoRedirect(), HTTPCookieProcessor(jar))
        self.agent = user_agent
        self.account = None
        self.csrf = ""
        self._profile_payload = None

    def _request(self, path, form=None):
        if path not in ("/", "/orders/trade", "/runner/", "/api/account/get") and not re.fullmatch(
            r"(?:/users/\d+/|/lots/offer\?id=[1-9]\d{0,14})", path
        ):
            raise PilotError("Неизвестный маршрут.")
        headers = {"User-Agent": self.agent, "Accept": "text/html,application/json"}
        data = None
        if form is not None:
            data = urlencode(form).encode()
            headers.update(
                {
                    "Content-Type": "application/x-www-form-urlencoded",
                    "X-Requested-With": "XMLHttpRequest",
                    "Origin": BASE,
                    "Referer": BASE + "/chat/",
                }
            )
        try:
            with self.opener.open(Request(BASE + path, data=data, headers=headers), timeout=20) as r:
                body = r.read(8 * 1024 * 1024 + 1)
        except HTTPError as exc:
            if exc.code in (401, 403, 429):
                error = AccessDenied("Чтение отклонено или ограничено.")
                error.status = exc.code
                raise error from None
            if 500 <= exc.code < 600:
                raise TemporaryError("Сервис временно недоступен.") from None
            raise ResponseError(exc.code) from None
        except (URLError, TimeoutError, OSError):
            raise TemporaryError("Ошибка сети FunPay.") from None
        if len(body) > 8 * 1024 * 1024:
            raise ProfileError("Ответ слишком большой.")
        return body.decode("utf-8", errors="replace")

    def profile(self):
        self._profile_payload = None
        try:
            payload = self._request("/api/account/get")
        except ResponseError as exc:
            if exc.status not in (404, 405):
                raise
            # Compatibility only; refused/limited requests never fall back.
            self.account, self.csrf = parse_account(self._request("/"))
            return self.account
        data, profile = parse_api_account(payload)
        self.account = profile
        session = data.get("session")
        self.csrf = str(session.get("csrf_token") or "") if isinstance(session, dict) else ""
        self._profile_payload = payload
        return profile

    def details(self):
        if self.account is None:
            self.profile()
        if self._profile_payload is None:
            return {}
        return parse_account_details(self._profile_payload, self.account["id"])

    def lot_balance(self, lot_id):
        if not re.fullmatch(r"[1-9]\d{0,14}", str(lot_id)):
            raise ValueError("Неверный ID лота.")
        if self.account is None:
            self.profile()
        return parse_lot_balance(self._request("/lots/offer?id=" + str(lot_id)), self.account["id"])

    def rating(self):
        if self.account is None:
            self.profile()
        return parse_rating(self._request(f"/users/{self.account['id']}/"))

    def orders(self):
        if self.account is None:
            self.profile()
        html = self._request("/orders/trade")
        orders = parse_orders(html)
        if not orders:
            current, _ = parse_account(html)
            if current["id"] != self.account["id"]:
                raise PilotError("Не удалось подтвердить страницу заказов.")
        return orders

    def chats(self):
        if self.account is None:
            self.profile()
        if not self.csrf:
            raise PilotError("Отсутствует CSRF для чтения списка чатов.")
        subscription = {
            "type": "chat_bookmarks",
            "id": str(self.account["id"]),
            "tag": secrets.token_hex(8),
            "data": False,
        }
        try:
            reply = json.loads(
                self._request(
                    "/runner/",
                    {
                        "objects": json.dumps([subscription]),
                        "request": "false",
                        "csrf_token": self.csrf,
                    },
                )
            )
            html = reply["objects"][0]["data"]["html"]
            if not isinstance(html, str):
                raise TypeError
        except (ValueError, KeyError, IndexError, TypeError):
            raise PilotError("Формат списка чатов изменился или доступ отклонён.") from None
        return parse_chats(html)


