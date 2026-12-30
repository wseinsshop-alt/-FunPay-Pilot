"""Support ticket form, only for an explicitly authorised, fulfilled order.

Adapted from Pilot 0.6.2. See docs/THIRD_PARTY_NOTICES.txt (Kewanmov).
"""

import http.cookiejar
import json
import re
import time
from datetime import datetime
from html import escape
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPCookieProcessor, Request, build_opener

from .funpay import AccessDenied, Document, NoRedirect, PilotError, RateLimited
from .inventory import valid_order
from .market import require
from .permissions import permitted
from .settings import MSK

SUPPORT = "https://support.funpay.com"
TICKET = re.compile(r"[1-9][0-9]{0,19}")
LABELS = {
    "open": "создано",
    "active": "открыто",
    "pending": "ожидает ответа",
    "resolved": "решено",
    "closed": "закрыто",
}


def request(opener, base, path, *, payload=None, headers=None):
    if (base, path) not in {
        (SUPPORT, "/"),
        (SUPPORT, "/tickets/new/1"),
        (SUPPORT, "/tickets/create/1"),
    } and not (base == SUPPORT and payload is None and re.fullmatch(r"/tickets/[1-9][0-9]{0,19}", path)):
        raise PilotError("Неизвестный маршрут.")
    if (path == "/tickets/create/1") != (payload is not None):
        raise PilotError("Недопустимый метод обращения.")
    try:
        with opener.open(Request(base + path, data=payload, headers=headers or {}), timeout=15) as result:
            raw = result.read(2_000_001)
    except HTTPError as exc:
        exc.close()
        if exc.code == 429:
            raise RateLimited((exc.headers or {}).get("Retry-After")) from None
        if exc.code in (401, 403):
            raise AccessDenied("Запрос отклонён или ограничен.") from None
        raise PilotError("Не подтверждён результат запроса.") from None
    except (URLError, TimeoutError, OSError, HTTPException):
        raise PilotError("Не подтверждён результат запроса.") from None
    if len(raw) > 2_000_000:
        raise PilotError("Ответ слишком большой.")
    return raw.decode("utf-8", errors="replace")


def session(key):
    # Exact support origin only, no redirect, no shared session with other hosts.
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", key):
        raise PilotError("Неверная сессия.")
    jar = http.cookiejar.CookieJar()
    for name, value in (("golden_key", key),):
        jar.set_cookie(
            http.cookiejar.Cookie(
                0,
                name,
                value,
                None,
                False,
                "support.funpay.com",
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
    return build_opener(NoRedirect(), HTTPCookieProcessor(jar))


def ticket_state(key, number, oid):
    """Only a stored ticket ID and a matching order in the ticket metadata are accepted."""
    if not permitted("support") or not TICKET.fullmatch(number) or not valid_order(oid):
        raise PilotError("Неизвестное обращение.")
    raw = request(session(key), SUPPORT, "/tickets/" + number, headers={"User-Agent": "FunPay-Pilot"})
    root = Document(raw).root
    records = [node for node in root.find() if node.attrs.get("data-ticket-id") == number]
    if len(records) != 1:
        raise PilotError("Статус обращения не подтверждён.")
    meta = records[0]
    order_id = meta.attrs.get("data-order-id", "").removeprefix("#")
    if order_id != oid:
        raise PilotError("Заказ обращения не подтверждён.")
    name = meta.attrs.get("data-status", "").casefold()
    if name == "open":
        name = "active"
    if name not in LABELS:
        raise PilotError("Неизвестный статус обращения.")
    return name


def prepare_ticket(client, key, order):
    require(client, "support")
    if not valid_order(order.oid) or not order.safe_paid or str(client.account["id"]) != order.seller:
        raise PilotError("Отправка не разрешена.")
    opener = session(key)
    headers = {"User-Agent": client.agent}
    home = Document(request(opener, SUPPORT, "/", headers=headers)).root.first(tag="body")
    try:
        csrf = json.loads(home.attrs["data-app-config"])["csrfToken"]
        if not isinstance(csrf, str) or not csrf:
            raise ValueError
    except (AttributeError, KeyError, ValueError, TypeError):
        raise PilotError("Сессия поддержки не подтверждена.") from None
    form = Document(
        request(
            opener,
            SUPPORT,
            "/tickets/new/1",
            headers={
                **headers,
                "X-CSRF-Token": csrf,
                "Referer": SUPPORT + "/",
            },
        )
    ).root
    tokens = [x.attrs.get("value") for x in form.find(tag="input") if x.attrs.get("name") == "ticket[_token]"]
    if len(tokens) != 1 or not tokens[0]:
        raise PilotError("Форма обращения не подтверждена.")
    return opener, tokens[0]


def body(order_id, delivered, note=None):
    stamp = datetime.fromtimestamp(delivered, MSK).strftime("%d.%m.%Y %H:%M")
    text = (
        f"Здравствуйте! Прошу проверить заказ #{order_id}. "
        f"Выдача отмечена продавцом {stamp} МСК. По данным FunPay заказ оплачен и ещё не завершён. "
        "Прошу проверить исполнение и сообщить, нужны ли дополнительные сведения."
    )
    return text + ("\n" + note if note else "")


def send_ticket(client, order, delivered, prepared, *, note=None):
    require(client, "support")
    if (
        not order.safe_paid
        or order.seller != str(client.account["id"])
        or not valid_order(order.oid)
        or type(delivered) is not int
        or delivered <= 0
        or time.time() - delivered < 86400
    ):
        raise PilotError("Заказ не подтверждён.")
    opener, token = prepared
    headers = {"User-Agent": client.agent}
    order_id = order.oid
    text = body(order_id, delivered, note)
    data = {
        "ticket[fields][1]": client.account["username"],
        "ticket[fields][2]": order_id,
        "ticket[fields][3]": "2",
        "ticket[fields][5]": "201",
        "ticket[comment][body_html]": "<p>" + escape(text) + "</p>",
        "ticket[comment][attachments]": "",
        "ticket[_token]": token,
    }
    raw = request(
        opener,
        SUPPORT,
        "/tickets/create/1",
        payload=urlencode(data).encode(),
        headers={
            **headers,
            "X-Requested-With": "XMLHttpRequest",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "Origin": SUPPORT,
        },
    )
    try:
        result = json.loads(raw)
        if result.get("error"):
            raise ValueError
        url = urlsplit(result["action"]["url"])
        if url.netloc not in ("", "support.funpay.com") or url.scheme not in ("", "https"):
            raise ValueError
        match = re.fullmatch(r"/tickets/([1-9][0-9]{0,19})/?", url.path)
        if not match:
            raise ValueError
        return match[1]
    except (ValueError, KeyError, TypeError, AttributeError):
        raise PilotError("Номер созданного обращения не подтверждён.") from None
