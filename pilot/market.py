"""Narrow, opt-in operations on the authenticated seller's account."""

import json
import re

from .funpay import Document, PilotError, RateLimited, WriteCancelled
from .orders import read_one, timestamp
from .permissions import permitted


def require(client, action):
    if (
        not permitted(action)
        or not client.account
        or not client.write_guard
        or not client.write_guard(action)
    ):
        raise WriteCancelled("Нет разрешения на операцию.")


def result(raw):
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except (ValueError, TypeError):
        pass
    raise PilotError("Ответ площадки не распознан.")


def _chat(client, node, *, after=0, content=None, action=None):
    if not client.csrf or not re.fullmatch(r"users-[1-9]\d{0,19}-[1-9]\d{0,19}", node):
        raise PilotError("Чат не подтверждён.")
    if content is not None:
        if action not in ("delivery", "reminder"):
            raise PermissionError
        require(client, action)
    obj = {
        "type": "chat_node",
        "id": node,
        "tag": client.chat_tags.get(node, "") if after and isinstance(client.chat_tags, dict) else "",
        "data": {"last_message": after},
    }
    request = (
        False
        if content is None
        else {"action": "chat_message", "data": {"node": node, "last_message": after, "content": content}}
    )
    data = result(
        client._request(
            "/runner/",
            {"objects": json.dumps([obj]), "request": json.dumps(request), "csrf_token": client.csrf},
            permission=action,
        )
    )
    try:
        response = data.get("response")
        if data.get("error"):
            raise ValueError
        if content is not None:
            if not isinstance(response, dict) or not response or response.get("success") is False:
                raise ValueError
            if error := response.get("error"):
                if any(
                    word in str(error).casefold()
                    for word in ("слишком часто", "too frequently", "надто часто")
                ):
                    raise RateLimited(response.get("retry_after"))
                raise ValueError
        for item in data["objects"]:
            if item.get("type") != "chat_node" or str(item.get("id")) != node or item.get("error"):
                continue
            block = item["data"]
            if block is False:
                if isinstance(client.chat_tags, dict):
                    client.chat_tags.pop(node, None)
                raise PilotError("Чат заказа недоступен.")
            if (
                block["node"]["name"] != node
                or block["node"].get("silent")
                or not isinstance(block["messages"], list)
            ):
                continue
            if isinstance(client.chat_tags, dict):
                from .feed import token

                client.chat_tags[node] = token(item.get("tag"))
            return block["messages"]
    except (TypeError, KeyError, AttributeError, ValueError):
        pass
    raise PilotError("Не удалось подтвердить чат заказа.")


def _message(raw):
    text = re.sub(r"<br\s*/?>", "\n", raw, flags=re.I)
    body = Document(text).root.first(cls="chat-msg-text")
    if body is None:
        return None

    def inner(element):
        return "".join(x if isinstance(x, str) else inner(x) for x in element.children)

    return inner(body).strip().replace("\r\n", "\n")


def prepare_message(client, order, action):
    require(client, action)
    if (
        action not in ("reminder", "delivery")
        or not order.safe_paid
        or order.seller != str(client.account["id"])
    ):
        raise PilotError("Заказ не подходит для отправки.")
    messages = _chat(client, order.node)
    try:
        return max((int(i["id"]) for i in messages), default=0)
    except (KeyError, ValueError, TypeError):
        raise PilotError("Не удалось проверить историю чата.") from None


def send_message(client, order, action, text, after):
    if (
        not order.safe_paid
        or order.seller != str(client.account["id"])
        or not text.strip()
        or len(text.encode("utf-16-le")) // 2 > 1500
        or not isinstance(after, int)
        or after < 0
    ):
        raise PilotError("Нельзя подтвердить параметры сообщения.")
    messages = _chat(client, order.node, after=after, content=text, action=action)
    try:
        for msg in reversed(messages):
            if (
                int(msg["id"]) > after
                and str(msg["author"]) == order.seller
                and _message(msg["html"]) == text
            ):
                return str(msg["id"])
    except (KeyError, TypeError, ValueError, AttributeError):
        pass
    raise PilotError("Нет подтверждения нового исходящего сообщения.")


def reply(client, order, text):
    require(client, "review")
    if (
        not client.csrf
        or order.seller != str(client.account["id"])
        or not order.review
        or not order.visible
        or order.replied is not False
        or order.state != "completed"
        or not text.strip()
    ):
        raise PilotError("Не подтверждён отзыв без ответа.")
    response = result(
        client._request(
            "/orders/review",
            {
                "authorId": order.seller,
                "orderId": order.oid,
                "text": text,
                "rating": "",
                "csrf_token": client.csrf,
            },
            permission="review",
        )
    )
    if response.get("error") or response.get("errors") or response.get("success") is False:
        raise PilotError("Ответ не подтверждён.")
    latest = read_one(client, order.oid)
    if (
        latest.buyer != order.buyer
        or latest.seller != order.seller
        or latest.state != "completed"
        or latest.replied is not True
        or latest.review != order.review
    ):
        raise PilotError("Ответ не подтверждён.")
    if not latest.reply_text or latest.reply_text.replace("\r\n", "\n").strip() != text.strip():
        raise PilotError("Текст не удалось сверить.")
    return order.oid


def raise_group(client, game, sections):
    require(client, "raise")
    if (
        not client.csrf
        or not sections
        or not all(re.fullmatch(r"[1-9]\d{0,12}", str(v)) for v in [game, *sections])
    ):
        raise PilotError("Неизвестный раздел.")
    data = result(
        client._request(
            "/lots/raise",
            {
                "csrf_token": client.csrf,
                "game_id": game,
                "node_id": sections[0],
                "node_ids[]": list(sections),
            },
            permission="raise",
        )
    )
    wait = data.get("wait")
    if (
        type(wait) is not int
        or wait <= 0
        or data.get("url")
        or data.get("modal")
        or type(data.get("error")) is not bool
    ):
        raise PilotError("Не удалось проверить результат поднятия.")
    return not data["error"], wait, timestamp(data.get("unlock_at"))
