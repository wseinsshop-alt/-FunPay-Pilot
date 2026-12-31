"""Allowlisted marketplace transport. No redirects, retries, or secrets in diagnostics."""

from __future__ import annotations

import http.cookiejar
import json
import random
import re
import sys
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import (
    HTTPCookieProcessor,
    HTTPRedirectHandler,
    Request,
    build_opener,
)

from . import __version__

BASE = "https://funpay.com"
USER_AGENT = f"Python-urllib/{sys.version_info.major}.{sys.version_info.minor}"
CLIENT_ID = f"FunPay-Pilot/{__version__}"
LOCAL_LINK = r"(?:https://funpay\.com)?(?:/(?:en|uk))?"
VOID = set("area base br col embed hr img input link meta param source track wbr".split())


class PilotError(Exception):
    pass


class WriteCancelled(PermissionError):
    """Local permission changed before any request was sent."""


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


class RateLimited(PilotError):
    def __init__(self, value=None):
        try:
            delay = int(value)
        except (ValueError, TypeError):
            try:
                delay = int(parsedate_to_datetime(value).timestamp() - time.time()) + 1
            except (TypeError, ValueError, OverflowError, AttributeError):
                delay = 900
        self.retry_after = max(120, delay)
        super().__init__("Лимит запросов FunPay.")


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


def csrf_value(value):
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or not value.isprintable() or not value.strip() or len(value) > 1024:
        raise ProfileError("Некорректный токен формы FunPay.")
    return value


def parse_account(html):
    root = Document(html).root
    body = root.first(tag="body")
    try:
        data = json.loads(body.attrs["data-app-data"]) if body and "data-app-data" in body.attrs else {}
        links = [
            node for node in root.find(tag="a", cls="user-link-dropdown") if node.first(cls="user-link-name")
        ]
        link = links[0] if len(links) == 1 else None
        match = re.fullmatch(
            LOCAL_LINK + r"/users/([1-9][0-9]{0,19})/", link.attrs.get("href", "") if link else ""
        )
        raw_id = data.get("userId", match[1] if match else None)
        if "userId" not in data and not match:
            raise ValueError
        if raw_id in (None, False, 0, "0", ""):
            raise SessionMissing("На странице нет активного сеанса.")
        if type(raw_id) not in (str, int) or not re.fullmatch(r"[1-9][0-9]{0,19}", str(raw_id)):
            raise ValueError
        if len(links) > 1 or (match and match[1] != str(raw_id)):
            raise ValueError
        user_id = int(raw_id)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ProfileError("Не удалось распознать страницу профиля.") from None
    username = value(link or root, "user-link-name")
    if not username or user_id <= 0:
        raise ProfileError("Не удалось подтвердить имя и ID профиля.")
    return {
        "id": user_id,
        "username": username,
        "balance": value(root, "badge-balance"),
        "sales": value(root, "badge-trade"),
    }, csrf_value(data.get("csrf-token"))


def api_envelope(payload):
    """All four API 0.4 endpoints return a SUCCESS envelope with object data."""
    try:
        envelope = payload if isinstance(payload, dict) else json.loads(payload)
        if isinstance(envelope, dict) and envelope.get("status") in ("UNAUTHORIZED", "UNAUTHENTICATED"):
            raise SessionMissing("Сеанс FunPay не подтверждён.")
        if (
            isinstance(envelope, dict)
            and envelope.get("status") == "SUCCESS"
            and isinstance(envelope.get("data"), dict)
        ):
            return envelope
    except (ValueError, TypeError):
        pass
    raise PilotError("Неверный ответ FunPay API.")


def parse_api_account(payload):
    """Validate the account response before trusting any financial fields."""
    data = api_envelope(payload)["data"]
    try:
        raw_id = data["user_id"]
        if raw_id in (None, 0, "0", ""):
            raise SessionMissing("На странице нет активного сеанса.")
        username = data["username"]
        if type(raw_id) not in (int, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", str(raw_id)):
            raise ValueError
        if (
            not isinstance(username, str)
            or not username.strip()
            or len(username) > 80
            or not username.isprintable()
        ):
            raise ValueError
        if data.get("banned"):
            raise AccessDenied("Аккаунт ограничен площадкой.")
        return data, {"id": int(raw_id), "username": username}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise ProfileError("FunPay не подтвердил профиль.") from None


def decimal_amount(raw, *, signed=False):
    if raw is None or isinstance(raw, bool):
        return None
    try:
        amount = Decimal(str(raw))
        if (
            amount.is_finite()
            and (signed or amount >= 0)
            and amount.copy_abs() <= Decimal("1e15")
            and -8 <= amount.as_tuple().exponent <= 15
        ):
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
            if (amount := decimal_amount(raw, signed=True)) is not None:
                totals[code] = amount
    result = {}
    currency = currency_code(data.get("currency"))
    if currency in {"RUB", "USD", "EUR"}:
        result["currency"] = currency
    if type(data.get("review_count")) is int and data["review_count"] >= 0:
        result["review_count"] = data["review_count"]
    rating = decimal_amount(data.get("rating"))
    if rating is not None and Decimal(rating) <= 5:
        result["rating"] = rating
    deal = data.get("deal")
    if isinstance(deal, dict) and isinstance(deal.get("balances"), dict):
        held = {}
        for code in ("RUB", "USD", "EUR"):
            entry = deal["balances"].get(code)
            if (
                isinstance(entry, dict)
                and (amount := decimal_amount(entry.get("amount"), signed=True)) is not None
            ):
                held[code] = amount
        if held:
            result["deal_balances"] = held
    # A wallet total or money in escrow is never a withdrawable amount.
    available = {}
    for code in ("RUB", "USD", "EUR"):
        entry = balances.get(code) if isinstance(balances, dict) else None
        if isinstance(entry, dict) and (amount := decimal_amount(entry.get("available"))) is not None:
            available[code] = amount
    if available:
        result["available_balances"] = available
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
    for output_name, prefix in (("balances", "data-balance-total-"), ("available_balances", "data-balance-")):
        values = {}
        for code in ("RUB", "USD", "EUR"):
            if (
                amount := decimal_amount(attrs.get(prefix + code.lower()), signed=output_name == "balances")
            ) is not None:
                values[code] = amount
        if values:
            result[output_name] = values
    return result


def parse_rating(html):
    root = Document(html).root
    for cls in ("rating-value", "rating-score", "rating-number"):
        block = root.first(cls=cls)
        if block is None:
            continue
        text = value(block, "big") or block.text()
        if re.fullmatch(r"[0-5](?:[.,]\d{1,2})?", text):
            score = Decimal(text.replace(",", "."))
            if score <= 5:
                return str(score)
    return ""


def review_count(root):
    candidates = []
    for group in root.find(cls="param-item"):
        if group.has("mb10") and group.first(cls="rating-value"):
            candidates.append(value(group, "mb5"))
    header = root.first(cls="profile-header-col-rating")
    if header:
        candidates.append(value(header, "rating-full-count"))
    for label in candidates:
        numbers = re.findall(r"[0-9]+", re.sub(r"\s+", "", label))
        if len(numbers) == 1 and len(numbers[0]) <= 10:
            return int(numbers[0])
    return None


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
    root = Document(html).root if isinstance(html, str) else html
    result = []
    for row in root.find(cls="tc-item"):
        order_id = value(row, "tc-order").lstrip("#").strip()
        if not order_id:
            link = re.fullmatch(LOCAL_LINK + r"/orders/([A-Za-z0-9]{1,32})/?", row.attrs.get("href", ""))
            if link:
                order_id = link[1]
        if not re.fullmatch(r"[a-zA-Z0-9]{1,32}", order_id):
            continue
        desc = row.first(cls="order-desc")
        title = desc.first(tag="div") if desc else None
        status = value(row, "tc-status")
        if status.casefold() in {"спор", "disputed", "dispute", "арбитраж", "arbitration"}:
            status = "disputed"
        else:
            style = row.first(cls="tc-status")
            if row.has("warning") or (style and style.has("text-warning")):
                status = "refunded"
            elif row.has("info") or (style and style.has("text-primary")):
                status = "paid"
            elif style and style.has("text-success"):
                status = "closed"
        result.append(
            {
                "id": order_id,
                "title": title.text() if title else value(row, "order-desc"),
                "buyer": value(row, "media-user-name"),
                "status": status,
                "price": value(row, "tc-price"),
                "date_text": value(row, "tc-date-time"),
                **({"date": date} if (date := value(row, "tc-date-left")) else {}),
            }
        )
    return result


def parse_chats(html):
    root = Document(html).root
    result = []
    for row in root.find(cls="contact-item"):
        # A chat can have a name before a numeric ID exists. A legacy ID is
        # only a local bookmark key, never a chat_node address.
        node = row.attrs.get("data-name") or row.attrs.get("data-id", "")
        if node:
            result.append(
                {
                    "id": node,
                    "user": value(row, "media-user-name"),
                    "message": value(row, "contact-item-message"),
                    "time": value(row, "contact-item-time"),
                    "last_id": row.attrs.get("data-node-msg"),
                    "unread": row.has("unread"),
                }
            )
    return result


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class FunPayClient:
    def __init__(self, key, user_agent=USER_AGENT):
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
        self.agent = USER_AGENT if "funpay-pilot" in user_agent.lower() else user_agent
        self._next_request = 0
        self._failures = 0
        self.online_tag = ""
        self.events_started = False
        self.chat_tags = {}
        self._reset_profile()

    def _reset_profile(self):
        """Only cookies, request pacing and Runner tags survive a fresh profile read."""
        self.account = None
        self.csrf = ""
        self._profile_payload = None
        self.orders_confirmed = False
        self.more_sales = True
        self.write_guard = None
        self.listed = None
        self.online = None
        self.locale = ""
        self.review_count = None
        self.is_seller = None

    def _request(self, path, form=None, *, json_body=None, permission=None):
        from .permissions import permitted

        if path not in (
            "/",
            "/orders/trade",
            "/runner/",
            "/api/account/get",
            "/api/orders/get",
            "/api/catalog/get",
            "/api/events/get",
            "/account/settings",
            "/trade/tradeLockSettings",
            "/lots/raise",
            "/lots/offerSave",
            "/orders/review",
        ) and not re.fullmatch(
            r"(?:/api/events/get\?after=(?:[a-zA-Z0-9._~-]|%[0-9A-F]{2}){1,4096}|/users/\d+/|"
            r"/orders/[A-Z0-9]{8}/|/lots/offer\?id=[1-9]\d{0,18}|"
            r"/lots/offerEdit\?(?:node=[1-9]\d{0,12}&)?offer=[1-9]\d{0,18}|/lots/[1-9]\d{0,12}/trade)",
            path,
        ):
            raise PilotError("Неизвестный маршрут.")
        writes = {
            "/lots/raise": "raise",
            "/lots/offerSave": "sleep",
            "/trade/tradeLockSettings": "sleep",
            "/orders/review": "review",
        }
        if path in writes:
            required = writes[path]
            if permission != required or not form:
                raise PermissionError
            if path == "/trade/tradeLockSettings" and (
                not self.account
                or not isinstance(form, dict)
                or set(form) != {"csrf_token", "userId", "mode"}
                or not self.csrf
                or form["csrf_token"] != self.csrf
                or type(form["userId"]) is not int
                or form["userId"] != self.account["id"]
                or type(form["mode"]) is not int
                or form["mode"] not in (0, 1)
            ):
                raise PermissionError
        elif path == "/runner/":
            if not isinstance(form, dict) or (
                form.get("request") != "false" and permission not in {"reminder", "delivery"}
            ):
                raise PermissionError
        elif form is not None and path != "/orders/trade":
            raise PermissionError
        if (json_body is not None) != (path == "/api/orders/get"):
            raise PermissionError
        wait = self._next_request - time.monotonic()
        if wait > 12:
            # Do not keep the bot's session lock for minutes on repeated errors.
            raise TemporaryError("Действует пауза после ошибки FunPay.")
        if wait > 0:
            time.sleep(wait)
        if permission and (
            not permitted(permission) or not self.write_guard or not self.write_guard(permission)
        ):
            raise WriteCancelled
        self._next_request = time.monotonic() + 1
        try:
            raw = self._send(path, form, json_body)
        except PilotError as exc:
            # Pace the next request, never retry a write here.
            delay = min(300, 5 * 2**self._failures)
            self._failures = min(6, self._failures + 1)
            self._next_request = time.monotonic() + max(
                delay + random.uniform(0, delay * 0.1), getattr(exc, "retry_after", 0)
            )
            raise
        self._failures = 0
        return raw

    def _send(self, path, form, json_body):
        headers = {
            "User-Agent": self.agent,
            "FunPay-Client": CLIENT_ID,
            "Accept": "text/html,application/json",
        }
        localized = self.locale if not path.startswith("/api/") else ""
        if path.startswith("/api/"):
            headers.update({"Accept": "application/json", "Accept-Language": "ru"})
        data = None
        if json_body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(json_body).encode()
        elif form is not None:
            data = urlencode(form, doseq=True).encode()
            headers.update(
                {
                    "Content-Type": "application/x-www-form-urlencoded",
                    "X-Requested-With": "XMLHttpRequest",
                    "Origin": BASE,
                    "Referer": BASE
                    + localized
                    + {
                        "/runner/": "/chat/",
                        "/trade/tradeLockSettings": "/account/settings",
                    }.get(path, "/"),
                }
            )
        try:
            with self.opener.open(
                Request(BASE + localized + path, data=data, headers=headers), timeout=20
            ) as r:
                if path.startswith("/api/") and getattr(r, "status", 200) != 200:
                    raise ResponseError(r.status)
                body = r.read(8 * 1024 * 1024 + 1)
        except HTTPError as exc:
            exc.close()
            if 300 <= exc.code < 400:
                # Recognize the site's login wall but never follow a redirect with credentials.
                destination = (exc.headers or {}).get("Location") or ""
                if re.fullmatch(LOCAL_LINK + r"/account/(?:login|blocked)/?(?:[?#].*)?", destination):
                    raise SessionMissing("FunPay запросил повторный вход.") from None
            if exc.code == 429:
                raise RateLimited((exc.headers or {}).get("Retry-After")) from None
            if exc.code in (401, 403):
                error = AccessDenied("Чтение отклонено или ограничено.")
                error.status = exc.code
                raise error from None
            if 500 <= exc.code < 600:
                raise TemporaryError("Сервис временно недоступен.") from None
            raise ResponseError(exc.code) from None
        except (URLError, TimeoutError, OSError, HTTPException):
            raise TemporaryError("Ошибка сети FunPay.") from None
        if len(body) > 8 * 1024 * 1024:
            raise ProfileError("Ответ слишком большой.")
        raw = body.decode("utf-8", errors="replace")
        return api_envelope(raw) if path.startswith("/api/") else raw

    def profile(self):
        self._reset_profile()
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
        if data.get("locale") in ("en", "uk"):
            self.locale = "/" + data["locale"]
        if type(data.get("is_seller")) is bool:
            self.is_seller = data["is_seller"]
        session = data.get("session")
        self.csrf = csrf_value(session.get("csrf_token")) if isinstance(session, dict) else ""
        self._profile_payload = payload
        return profile

    def ensure_session(self):
        if self.csrf or not self.account:
            return
        user, token = parse_account(self._request("/"))
        if user["id"] != self.account["id"]:
            raise SessionMissing("Аккаунты сайта и API не совпадают.")
        self.csrf = token

    def details(self):
        if self.account is None:
            self.profile()
        if self._profile_payload is None:
            return {}
        return parse_account_details(self._profile_payload, self.account["id"])

    def catalog(self, sections):
        """Only keep names of seller sections. Chip and lot IDs can collide."""
        games = api_envelope(self._request("/api/catalog/get"))["data"].get("games")
        if not isinstance(games, list):
            raise PilotError("Не удалось прочитать каталог FunPay.")
        names = {}
        for game in games:
            if not isinstance(game, dict) or not isinstance(game.get("sections"), list):
                continue
            for entry in game["sections"]:
                if not isinstance(entry, dict) or entry.get("type_id") != "lot":
                    continue
                ident = str(entry.get("local_id"))
                if ident not in sections:
                    continue
                labels = (game.get("name"), entry.get("name"))
                if all(isinstance(s, str) and s.strip() and s.isprintable() for s in labels):
                    names[ident] = " · ".join(s.strip()[:70] for s in labels)
        return names

    def lot_balance(self, lot_id):
        if not re.fullmatch(r"[1-9]\d{0,18}", str(lot_id)):
            raise ValueError("Неверный ID лота.")
        if self.account is None:
            self.profile()
        return parse_lot_balance(self._request("/lots/offer?id=" + str(lot_id)), self.account["id"])

    def rating(self):
        if self.account is None:
            self.profile()
        html = self._request(f"/users/{self.account['id']}/")
        current, token = parse_account(html)
        if current["id"] != self.account["id"]:
            raise ProfileError("Чужой профиль.")
        self.csrf = token or self.csrf
        from .lots import profile_lots

        root = Document(html).root
        header = root.first(cls="profile-header")
        self.review_count = review_count(root)
        if header and value(header, "mr4") == self.account["username"]:
            name = header.first(tag="h1")
            if name and name.has("mb40"):
                self.online = name.has("online")
        self.listed = profile_lots(html, current["id"])
        return parse_rating(html)

    def orders(self):
        if self.account is None:
            self.profile()
        html = self._request("/orders/trade")
        profile, csrf = parse_account(html)
        root = Document(html).root
        header = value(root, "page-header").casefold()
        if profile["id"] != self.account["id"] or not any(
            header.startswith(s) for s in ("мои продажи", "my sales", "мої продажі")
        ):
            raise ProfileError("Не удалось подтвердить продажи этого профиля.")
        self.csrf = csrf or self.csrf
        orders = parse_orders(root)
        row_count = sum(1 for _ in root.find(cls="tc-item"))
        if row_count and not orders:
            raise ProfileError("Изменился формат заказов.")
        self.orders_confirmed = True
        self.more_sales = row_count != len(orders) or any(
            x.attrs.get("name") == "continue" and x.attrs.get("value") for x in root.find(tag="input")
        )
        return orders

    def keep_online(self):
        """Read the seller's counters using the normal runner session."""
        self.ensure_session()
        if not self.account or not self.csrf:
            raise PilotError("Сессия не подтверждена.")
        uid = self.account["id"]
        obj = {"type": "orders_counters", "id": uid, "tag": self.online_tag}
        raw = self._request(
            "/runner/",
            {
                "objects": json.dumps([obj]),
                "request": "false",
                "csrf_token": self.csrf,
            },
            permission="online",
        )
        try:
            reply = json.loads(raw)
            if reply.get("error"):
                raise ValueError
            for item in reply["objects"]:
                if item.get("type") != obj["type"] or str(item.get("id")) != str(uid):
                    continue
                if item.get("data") is False:
                    self.online_tag = ""
                    raise PilotError("Нужно заново проверить профиль FunPay.")
                if isinstance(item.get("data"), dict) and not item.get("error"):
                    from .feed import token

                    self.online_tag = token(item.get("tag"))
                    return
            if self.online_tag and reply["objects"] == []:
                return
        except (ValueError, KeyError, TypeError, AttributeError):
            pass
        raise PilotError("FunPay не подтвердил сеанс.")
