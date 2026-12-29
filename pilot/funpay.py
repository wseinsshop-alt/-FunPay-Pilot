"""Independent, opt-in FunPay account reader and event plugins."""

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


def parse_account_details(payload, expected_id):
    """Parse only values explicitly supplied by the account response."""
    try:
        envelope = json.loads(payload)
        data = envelope["data"]
        if envelope.get("status") != "SUCCESS" or int(data["user_id"]) != expected_id:
            return {}
        if data.get("banned"):
            return {}
    except (ValueError, KeyError, TypeError, AttributeError):
        return {}
    code = str(data.get("currency") or "").upper()
    code = {"₽": "RUB", "$": "USD", "€": "EUR"}.get(code, code)
    if code not in ("RUB", "USD", "EUR"):
        return {}
    result = {"currency": code}
    try:
        raw = data["balances"][code]["amount"]
        if raw is not None and not isinstance(raw, bool):
            amount = Decimal(str(raw))
            if amount.is_finite() and 0 <= amount <= Decimal("1e15") and amount.as_tuple().exponent >= -8:
                # Never turn a small, explicitly non-zero value into a confirmed zero.
                digits = max(2, -amount.as_tuple().exponent)
                result["balance"] = f"{amount:.{digits}f} {code}"
    except (KeyError, TypeError, InvalidOperation, ValueError):
        pass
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

    def _request(self, path, form=None):
        if path not in ("/", "/orders/trade", "/runner/", "/api/account/get") and not re.fullmatch(
            r"/users/\d+/", path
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
        self.account, self.csrf = parse_account(self._request("/"))
        return self.account

    def details(self):
        if self.account is None:
            self.profile()
        return parse_account_details(self._request("/api/account/get"), self.account["id"])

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


class EventPlugins:
    """Independent handlers: initial snapshot is silent; repeated events are deduplicated."""

    def __init__(self, config=None):
        self.config = config or {}
        self.orders_seen = {}
        self.chat_seen = {}
        self.started = False

    def update(self, orders, chats):
        events = []
        for order in orders:
            key = order["id"]
            status = order["status"]
            previous = self.orders_seen.get(key)
            if self.started and previous != status:
                event = {
                    "type": "new_order" if previous is None else "order_status",
                    "order": order,
                }
                # Only propose a delivery draft; never send codes or alter the order.
                draft = self.config.get("delivery_templates", {}).get(order["title"])
                if draft and previous is None:
                    event["delivery_draft"] = draft
                events.append(event)
            self.orders_seen[key] = status
        for chat in chats:
            key = chat["id"]
            signature = (chat["message"], chat["time"], chat["unread"])
            if self.started and chat["unread"] and self.chat_seen.get(key) != signature:
                event = {"type": "unread_chat", "chat": chat}
                rules = self.config.get("reply_templates", {})
                draft = rules.get(chat["message"].strip().casefold())
                if draft:
                    event["reply_draft"] = draft
                events.append(event)
            self.chat_seen[key] = signature
        self.started = True
        return events


def telegram_notice(event):
    token = os.environ.get("PILOT_TELEGRAM_TOKEN", "")
    chat_id = os.environ.get("PILOT_TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        return
    if (
        not token.split(":", 1)[0].isdigit()
        or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-:" for c in token)
        or not chat_id.lstrip("-").isdigit()
    ):
        raise PilotError("Некорректные настройки уведомлений Telegram.")
    # Keep buyer messages, credentials, balance and delivery content out of Telegram.
    label = {
        "new_order": "Новый заказ",
        "order_status": "Изменился статус заказа",
        "unread_chat": "Новое непрочитанное сообщение",
    }.get(event["type"], "Событие")
    request = Request(
        "https://api.telegram.org/bot" + token + "/sendMessage",
        data=json.dumps({"chat_id": chat_id, "text": "FunPay Pilot: " + label}).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with build_opener(NoRedirect()).open(request, timeout=15) as response:
            if not json.loads(response.read()).get("ok"):
                raise PilotError("Telegram отклонил уведомление.")
    except (HTTPError, URLError, TimeoutError, OSError, ValueError):
        raise PilotError("Не удалось отправить уведомление Telegram.") from None


def main():
    parser = argparse.ArgumentParser(description="FunPay Pilot — мониторинг своего аккаунта")
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--interval", type=int, default=120)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--telegram", action="store_true")
    args = parser.parse_args()
    if os.environ.get("PILOT_READ_ALLOWED") != "1":
        parser.error("Разрешение на программное чтение аккаунта не подтверждено.")
    if args.interval < 60:
        parser.error("Минимальный интервал — 60 секунд.")
    try:
        config = json.loads(args.config.read_text(encoding="utf-8")) if args.config else {}
        if not isinstance(config, dict) or any(
            not isinstance(config.get(name, {}), dict) for name in ("reply_templates", "delivery_templates")
        ):
            raise PilotError("Ожидается JSON-объект с настройками шаблонов.")
        key = os.environ.get("PILOT_GOLDEN_KEY") or getpass.getpass("Golden key (ввод скрыт): ")
        client = FunPayClient(key, os.environ.get("PILOT_USER_AGENT", "FunPay-Pilot/1.0"))
        del key
        profile = client.profile()
        print(json.dumps({"profile": profile}, ensure_ascii=False), flush=True)
        plugins = EventPlugins(config)
        while True:
            orders = client.orders()
            chats = client.chats()
            if not args.watch:
                print(json.dumps({"orders": orders, "chats": chats}, ensure_ascii=False, indent=2))
                return 0
            for event in plugins.update(orders, chats):
                # Full details are not emitted to service logs.
                print(event["type"], flush=True)
                if args.telegram:
                    try:
                        telegram_notice(event)
                    except PilotError as exc:
                        print(str(exc), file=sys.stderr)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0
    except (PilotError, OSError, ValueError, EOFError) as exc:
        print(
            str(exc) if isinstance(exc, PilotError) else "Ошибка конфигурации или ввода.", file=sys.stderr
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
