"""Optional order messaging; derived from the published plugin feature sets.

Only explicitly delivered, still-paid seller orders are eligible. No automatic
retry after an ambiguous response. No balance, refund or lot mutation here.
"""
import http.cookiejar
import json
import os
import re
import time
from datetime import datetime
from html import escape
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPCookieProcessor, Request, build_opener

from .funpay import BASE, AccessDenied, Document, NoRedirect, PilotError
from .store import MSK

SUPPORT = "https://support.funpay.com"
ORDER_ID = re.compile(r"[A-Za-z0-9]{1,32}")
PRIVATE_NODE = re.compile(r"users-(\d{1,20})-(\d{1,20})")
LIMITS = {"reminder": 10, "support": 1}
MIN_AGE = {"reminder": 3600, "support": 86400}


def allowed(plugin):
    flag = {"reminder": "PILOT_BUYER_MESSAGES_ALLOWED", "support": "PILOT_SUPPORT_TICKETS_ALLOWED"}.get(plugin)
    return bool(flag and os.environ.get("PILOT_READ_ALLOWED") == "1" and os.environ.get(flag) == "1")


def request(opener, base, path, *, payload=None, headers=None):
    if (base, path) not in {
        (BASE, "/api/orders/get"), (BASE, "/runner/"),
        (SUPPORT, "/"), (SUPPORT, "/tickets/new/1"), (SUPPORT, "/tickets/create/1"),
    }:
        raise PilotError("Неизвестный маршрут.")
    try:
        with opener.open(Request(base + path, data=payload, headers=headers or {}), timeout=15) as result:
            raw = result.read(2_000_001)
    except HTTPError as exc:
        if exc.code in (401, 403, 429):
            raise AccessDenied("Запрос отклонён или ограничен.") from None
        raise PilotError("Не подтверждён результат запроса.") from None
    except (URLError, TimeoutError, OSError):
        raise PilotError("Не подтверждён результат запроса.") from None
    if len(raw) > 2_000_000:
        raise PilotError("Ответ слишком большой.")
    return raw.decode("utf-8", errors="replace")


def read_order(client, order_id):
    if not ORDER_ID.fullmatch(order_id):
        raise PilotError("Неверный ID заказа.")
    payload = json.dumps({"order_uids": [order_id], "include": ["users"]}).encode()
    raw = request(client.opener, BASE, "/api/orders/get", payload=payload, headers={
        "Content-Type": "application/json", "Accept": "application/json", "User-Agent": client.agent,
    })
    try:
        response = json.loads(raw)
        if response["status"] != "SUCCESS":
            raise ValueError
        item = response["data"][order_id]
        if item["order_uid"] != order_id or int(item["seller"]["user_id"]) != client.account["id"]:
            raise ValueError
        buyer = int(item["buyer"]["user_id"])
        node = item["chat"]["node_name"]
        match = PRIVATE_NODE.fullmatch(node)
        if buyer <= 0 or buyer == client.account["id"] or not match:
            raise ValueError
        if {int(match[1]), int(match[2])} != {buyer, client.account["id"]}:
            raise ValueError
        status = item["status"]
        if not isinstance(status, str):
            raise ValueError
        return status, node
    except (KeyError, ValueError, TypeError, AttributeError):
        raise PilotError("Заказ или чат покупателя не подтверждён.") from None


def send_reminder(client, node, text):
    if not allowed("reminder") or not client.csrf or not PRIVATE_NODE.fullmatch(node):
        raise PilotError("Отправка не разрешена.")
    if not isinstance(text, str) or not text.strip() or len(text) > 1500:
        raise PilotError("Некорректный шаблон.")
    form = {
        "objects": json.dumps([{"type": "chat_node", "id": node, "tag": "",
                                "data": {"node": node, "last_message": 0, "content": ""}}]),
        "request": json.dumps({"action": "chat_message", "data": {"node": node, "last_message": 0,
                                                                   "content": text}}),
        "csrf_token": client.csrf,
    }
    raw = request(client.opener, BASE, "/runner/", payload=urlencode(form).encode(), headers={
        "Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json",
        "X-Requested-With": "XMLHttpRequest", "User-Agent": client.agent,
        "Origin": BASE, "Referer": BASE + "/chat/",
    })
    try:
        result = json.loads(raw)
        answer = result["response"]
        if not isinstance(answer, dict) or answer.get("error"):
            raise ValueError
        # A success envelope alone is not a delivery receipt: require an echoed message.
        for obj in result.get("objects", []):
            data = obj.get("data") or {}
            if obj.get("type") != "chat_node" or data.get("node", {}).get("name") != node:
                continue
            for message in reversed(data.get("messages", [])):
                root = Document(message["html"]).root
                body = root.first(cls="chat-msg-text")
                if body is not None and body.text() == " ".join(text.split()):
                    return True
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    raise PilotError("Доставка сообщения не подтверждена.")


def send_ticket(client, key, order_id, text):
    if not allowed("support") or not ORDER_ID.fullmatch(order_id):
        raise PilotError("Отправка не разрешена.")
    # Exact support origin only, no redirect, no shared session with other hosts.
    if not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", key):
        raise PilotError("Неверная сессия.")
    jar = http.cookiejar.CookieJar()
    for name, value in (("golden_key", key), ("cookie_prefs", "1")):
        jar.set_cookie(http.cookiejar.Cookie(
            0, name, value, None, False, "support.funpay.com", False, False, "/",
            True, True, None, True, None, None, {}, False,
        ))
    opener = build_opener(NoRedirect(), HTTPCookieProcessor(jar))
    headers = {"User-Agent": client.agent}
    home = Document(request(opener, SUPPORT, "/", headers=headers)).root.first(tag="body")
    try:
        csrf = json.loads(home.attrs["data-app-config"])["csrfToken"]
        if not isinstance(csrf, str) or not csrf:
            raise ValueError
    except (AttributeError, KeyError, ValueError, TypeError):
        raise PilotError("Сессия поддержки не подтверждена.") from None
    form = Document(request(opener, SUPPORT, "/tickets/new/1", headers={
        **headers, "X-CSRF-Token": csrf, "Referer": SUPPORT + "/",
    })).root
    tokens = [x.attrs.get("value") for x in form.find(tag="input") if x.attrs.get("name") == "ticket[_token]"]
    if len(tokens) != 1 or not tokens[0]:
        raise PilotError("Форма обращения не подтверждена.")
    if not allowed("support"):
        raise PilotError("Отправка не разрешена.")
    data = {
        "ticket[fields][1]": client.account["username"], "ticket[fields][2]": order_id,
        "ticket[fields][3]": "2", "ticket[fields][5]": "201",
        "ticket[comment][body_html]": "<p>" + escape(text) + "</p>",
        "ticket[comment][attachments]": "", "ticket[_token]": tokens[0],
    }
    raw = request(opener, SUPPORT, "/tickets/create/1", payload=urlencode(data).encode(), headers={
        **headers, "X-Requested-With": "XMLHttpRequest", "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json", "Origin": SUPPORT,
    })
    try:
        result = json.loads(raw)
        if result.get("error"):
            raise ValueError
        url = urlsplit(result["action"]["url"])
        if url.netloc not in ("", "support.funpay.com") or url.scheme not in ("", "https"):
            raise ValueError
        match = re.fullmatch(r"/tickets/(\d{1,20})/?", url.path)
        if not match:
            raise ValueError
        return match[1]
    except (ValueError, KeyError, TypeError, AttributeError):
        raise PilotError("Номер созданного обращения не подтверждён.") from None


def process_one(store, client, key, generation, now=None):
    """Run at most one external attempt per monitor cycle, with durable claim."""
    now = int(time.time() if now is None else now)
    if store.demo or store.get("external_paused", False) or not any(allowed(p) for p in LIMITS):
        return False
    if store.get("generation", 0) != generation or store.get("sleep", False):
        return False
    day = datetime.fromtimestamp(now, MSK).strftime("%Y-%m-%d")
    with store.tx() as c:
        candidates = c.execute(
            """SELECT t.id,t.plugin,t.message,o.updated AS delivered_at FROM tasks t JOIN order_state o
               ON o.order_id=substr(t.id,instr(t.id,':')+1)
               WHERE t.state='pending' AND t.due<=? AND o.status='delivered'
               AND t.plugin IN ('reminder','support')
               AND NOT EXISTS(SELECT 1 FROM notices n WHERE n.task=t.id)
               ORDER BY t.due,t.id LIMIT 30""", (now,),
        ).fetchall()
        job = next((dict(j) for j in candidates if allowed(j["plugin"]) and store.enabled(j["plugin"])
                    and now - j["delivered_at"] >= MIN_AGE[j["plugin"]]
                    and store.get("external_limit:" + j["plugin"] + ":" + day, 0) < LIMITS[j["plugin"]]), None)
    if not job:
        return False
    plugin, task = job["plugin"], job["id"]
    order_id = task.split(":", 1)[1]
    if plugin == "reminder":
        template = store.get("reminder_template")
        if not isinstance(template, str) or not template.strip() or len(template) > 1400:
            return False
        message = f"Заказ #{order_id}\n{template}"
    else:
        message = (f"Здравствуйте! Прошу проверить заказ #{order_id}. "
                   "Товар отмечен как выданный. Если условия сделки выполнены, "
                   "пожалуйста, подтвердите заказ. Спасибо!")
    status, node = read_order(client, order_id)
    if status != "paid":
        if status in {"closed", "refunded", "partially_refunded"}:
            with store.tx() as c:
                if store.get("generation", 0) == generation:
                    c.execute("UPDATE tasks SET state='cancelled' WHERE id IN (?,?) AND state='pending'",
                              ("reminder:" + order_id, "support:" + order_id))
                    if status in {"closed", "refunded"}:
                        store.put_event("external-terminal:" + order_id + ":" + status,
                                        "confirmed" if status == "closed" else "cancelled", {"order_id": order_id})
        return False
    with store.tx() as c:
        if (store.get("generation", 0) != generation or store.get("sleep", False)
                or not allowed(plugin) or not store.enabled(plugin) or store.order_blocked(order_id)
                or store.get("account_id") != client.account["id"]):
            return False
        if not c.execute("UPDATE tasks SET state='sending' WHERE id=? AND state='pending'", (task,)).rowcount:
            return False
        limit = "external_limit:" + plugin + ":" + day
        store.set(limit, store.get(limit, 0) + 1)
    # A transport timeout can happen after the recipient received the request.
    # The durable claim is never returned to pending automatically.
    try:
        if store.get("generation", 0) != generation or not allowed(plugin):
            raise PilotError("Настройки изменились.")
        if plugin == "reminder":
            send_reminder(client, node, message)
            ticket_id = None
        else:
            ticket_id = send_ticket(client, key, order_id, message)
    except (PilotError, ValueError, OSError):
        with store.tx() as c:
            if store.get("account_id") == client.account["id"]:
                c.execute("UPDATE tasks SET state='unknown' WHERE id=? AND state='sending'", (task,))
        raise
    with store.tx() as c:
        if store.get("account_id") != client.account["id"]:
            return False
        c.execute("UPDATE tasks SET state='done' WHERE id=? AND state='sending'", (task,))
        if ticket_id:
            c.execute("""INSERT INTO tickets VALUES(?,?,'open',?,?)
                         ON CONFLICT(order_id) DO UPDATE SET external_id=excluded.external_id,
                         status='open',updated=excluded.updated""", (order_id, ticket_id, now, now))
        c.execute("INSERT OR REPLACE INTO stats VALUES(?,?,?)", (plugin, task, now))
    return True
