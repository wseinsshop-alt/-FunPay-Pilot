"""Read-only account monitor, running inside the Telegram service."""

import asyncio
import hashlib
import hmac
import json
import os
import re
import time
from datetime import UTC, datetime

from cryptography.fernet import InvalidToken

from .catalog import NOTICES
from .errors import InputError
from .funpay import (
    AccessDenied,
    EventPlugins,
    FunPayClient,
    PilotError,
    ProfileError,
    ResponseError,
    SessionMissing,
    TemporaryError,
    order_counts,
)
from .external_orders import process_one
from .profile_stats import page_summary


def permitted():
    return os.environ.get("PILOT_READ_ALLOWED") == "1"


def chat_input_allowed():
    return os.environ.get("PILOT_KEY_CHAT", "1") == "1"


def active(live, now=None):
    checked = live.get("checked_at")
    return (
        live.get("connected") is True
        and type(checked) in (float, int)
        and 0 <= (time.time() if now is None else now) - checked < 300
    )


def key_failure(exc):
    """Never include raw response bodies, exception text or candidate credentials."""
    if isinstance(exc, ResponseError):
        if 300 <= exc.status < 400:
            return f"FunPay вернул перенаправление (HTTP {exc.status}). Проверка остановлена."
        return f"Ошибка ответа FunPay (HTTP {exc.status})."
    if isinstance(exc, SessionMissing):
        return "FunPay не подтвердил активный сеанс. Проверьте вход в свой аккаунт."
    if isinstance(exc, ProfileError):
        return "Не удалось распознать профиль на странице FunPay. Корректность ключа неизвестна."
    if isinstance(exc, TemporaryError):
        return "Сеть или сервер FunPay временно недоступны. Повторите позже."
    if isinstance(exc, AccessDenied):
        return {
            401: "FunPay не подтвердил авторизацию (HTTP 401).",
            403: "FunPay запретил чтение (HTTP 403). Проверка остановлена.",
            429: "FunPay ограничил частоту запросов (HTTP 429). Дождитесь снятия лимита.",
        }.get(getattr(exc, "status", None), "FunPay отклонил запрос.")
    return "Доступ не подтверждён."


def validate_key(key):
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", key):
        raise InputError("Неверный формат ключа.")


def save_key(store, key):
    """Only for importing an already installed legacy key. All user input goes through replace_key."""
    validate_key(key)
    with store.tx():
        if store.get("funpay_key_cipher") is not None:
            raise InputError("Ключ уже настроен или был отключён.")
        store.set("funpay_key_cipher", store.cipher.encrypt(key.encode()).decode("ascii"))
        store.invalidate()


def load_key(store):
    encrypted = store.get("funpay_key_cipher")
    if encrypted is None:
        return os.environ.get("PILOT_GOLDEN_KEY", "")
    if encrypted == "":
        return ""
    try:
        return store.cipher.decrypt(encrypted.encode("ascii")).decode("ascii")
    except (InvalidToken, ValueError, UnicodeError, AttributeError):
        raise PilotError("Не удалось прочитать ключ.") from None


def local_key_pending(store):
    return bool(store.get("funpay_pending_key_cipher"))


def key_configured(store):
    if local_key_pending(store):
        return True
    value = store.get("funpay_key_cipher")
    return bool(os.environ.get("PILOT_GOLDEN_KEY")) if value is None else bool(value)


def disconnect(store):
    with store.tx():
        store.set("funpay_key_cipher", "")
        store.set("funpay_pending_key_cipher", "")
        store.set("funpay_live", {"connected": False, "reason": "Ключ отключён."})
        store.invalidate()


def reader(key):
    if not permitted():
        raise PilotError("Разрешение на чтение не подтверждено.")
    validate_key(key)
    return FunPayClient(key, os.environ.get("PILOT_USER_AGENT", "FunPay-Pilot/1.0"))


def profile_snapshot(profile, orders, details, now):
    username = profile.get("username")
    if (
        type(profile.get("id")) is not int
        or profile["id"] <= 0
        or not isinstance(username, str)
        or not username.strip()
        or len(username) > 80
        or not username.isprintable()
    ):
        raise ProfileError("Профиль не подтверждён.")
    snap = {
        "account": username,
        "scope": "page",
        "observed_at": datetime.fromtimestamp(now, UTC).isoformat(),
    }
    # A missing badge or an unrecognised empty order page is not evidence of zero.
    badge = profile.get("balance")
    if type(badge) in (float, int):
        badge = str(badge)
    if isinstance(badge, str) and badge.strip():
        snap["balance"] = badge.strip()[:80]
        for symbol, code in (
            ("₽", "RUB"),
            ("€", "EUR"),
            ("$", "USD"),
            ("RUB", "RUB"),
            ("EUR", "EUR"),
            ("USD", "USD"),
        ):
            if symbol in badge:
                snap["currency"] = code
                break
    if orders:
        snap.update(order_counts(orders))
        snap["sales_summary"] = page_summary(orders)
    for k in ("balance", "currency", "available", "rating", "reviews"):
        value = details.get(k)
        if value is not None and not isinstance(value, bool) and str(value).strip():
            if k == "currency" and snap.get("currency", value) != value and "balance" not in details:
                continue
            snap[k] = value
    return snap


def normalize_key(key):
    if isinstance(key, str):
        key = key.strip()
        if key.startswith("golden_key="):
            key = key.removeprefix("golden_key=").removesuffix(";").strip()
    validate_key(key)
    return key


def save_local_key(store, key, expected_generation=None):
    """Encrypt a candidate locally, with no FunPay request or account change."""
    generation = store.get("generation", 0) if expected_generation is None else expected_generation
    key = normalize_key(key)
    with store.tx():
        if generation != store.get("generation", 0):
            raise InputError("Настройки изменились. Начните заново.")
        store.set("funpay_pending_key_cipher", store.cipher.encrypt(key.encode()).decode("ascii"))
        store.set("funpay_live", {"connected": False, "reason": "Ключ сохранён локально. Не проверен."})
        store.invalidate()
    return {}


def pending_key(store):
    try:
        return store.cipher.decrypt(store.get("funpay_pending_key_cipher").encode("ascii")).decode("ascii")
    except (InvalidToken, ValueError, UnicodeError, AttributeError):
        raise PilotError("Не удалось прочитать сохранённый ключ.") from None


def enter_key(store, key, expected_generation=None):
    if not permitted():
        return save_local_key(store, key, expected_generation)
    return replace_key(store, key, expected_generation)


def replace_key(store, key, expected_generation=None):
    """Call the existing profile check before committing any credential or switching state."""
    generation = store.get("generation", 0) if expected_generation is None else expected_generation
    key = normalize_key(key)
    client = reader(key)
    profile = client.profile()
    now = time.time()
    snap = profile_snapshot(profile, None, {}, now)
    with store.tx():
        if generation != store.get("generation", 0):
            raise InputError("Настройки изменились. Начните заново.")
        store.select_account(profile["id"], profile["username"])
        store.set("funpay_key_cipher", store.cipher.encrypt(key.encode()).decode("ascii"))
        store.set("funpay_pending_key_cipher", "")
        store.set(
            "funpay_live",
            {
                "connected": True,
                "checked_at": now,
                "snapshot": snap,
                "reason": "Профиль проверен. Сведения обновляются.",
            },
        )
    return snap


def fetch(client, optional_blocked):
    """Keep the original reader's requests. An optional field must not discard a valid profile."""
    profile = client.profile()
    orders = client.orders()
    chats = client.chats()
    details = {}
    for name in ("details", "rating"):
        if name in optional_blocked:
            continue
        try:
            if name == "details":
                details.update(client.details())
            elif rating := client.rating():
                details["rating"] = rating
        except AccessDenied:
            raise
        except TemporaryError:
            continue
        except PilotError:
            optional_blocked.add(name)
    return profile, orders, chats, details


def _events(store, plugins, orders, chats, old, snap, now):
    for event in plugins.update(orders, chats):
        kind = event["type"]
        item = event.get("order") or event.get("chat")
        if kind == "order_status":
            counts = order_counts([item])
            kind = "confirmed" if counts["completed"] else "cancelled" if counts["cancelled"] else "plugins"
        # Save only a keyed fingerprint, never buyer names, chat contents or product data.
        raw = json.dumps(
            [kind, item["id"], item.get("status"), item.get("time"), item.get("message")]
        ).encode()
        digest = hmac.new(store.key, raw, hashlib.sha256).hexdigest()
        label = NOTICES[kind] if kind != "plugins" else "Изменился статус заказа. Проверьте его на сайте."
        store.queue("read:" + digest, "notice:" + kind, now, label)
    for field in ("balance", "rating"):
        if field in old and field in snap and old[field] != snap[field]:
            store.queue(f"{field}:{now}", "notice:" + field, now, NOTICES[field])


def observe(store, plugins, result, generation, now=None):
    now = now if now is not None else time.time()
    profile, orders, chats, details = result
    snap = profile_snapshot(profile, orders, details, now)
    with store.tx():
        if generation != store.get("generation", 0):
            return False
        previous = store.get("account_id")
        if previous is None:
            store.select_account(profile["id"], profile["username"])
        elif previous != profile["id"]:
            raise PilotError("Изменился ID профиля. Подтвердите смену ключа.")
        old = store.get("funpay_live", {}).get("snapshot", {})
        store.set(
            "funpay_live",
            {
                "connected": True,
                "checked_at": now,
                "snapshot": snap,
                "reason": "Доступ для чтения подтверждён.",
            },
        )
        _events(store, plugins, orders, chats, old, snap, now)
        return True


def paused(store, reason, kind=None):
    with store.tx():
        live = store.get("funpay_live", {})
        if not live.get("connected") and live.get("reason") == reason:
            return
        store.set("funpay_live", {**live, "connected": False, "reason": reason})
        if kind:
            store.queue(
                f"{kind}:{store.get('generation', 0)}:{int(time.time())}",
                "notice:" + kind,
                time.time(),
                NOTICES[kind] + "\n" + reason,
            )


async def monitor(store, api, admins, stop, changed):
    """One reader. A generation check discards stale work after local or Telegram changes."""
    generation = None
    client = None
    plugins = EventPlugins()
    optional_blocked = set()
    failures = 0
    blocked = False
    while not stop.is_set():
        changed.clear()
        current = store.get("generation", 0)
        if current != generation:
            generation = current
            client = None
            plugins = EventPlugins()
            optional_blocked.clear()
            failures = 0
            blocked = False
        delay = 120
        try:
            if not key_configured(store):
                paused(store, "Ключ не настроен.")
                blocked = True
            elif not permitted():
                paused(store, "Ключ сохранён локально. Сетевое подключение отключено." if local_key_pending(store) else "Сетевое подключение отключено.")
                blocked = True
            if not blocked:
                if local_key_pending(store):
                    await asyncio.to_thread(replace_key, store, pending_key(store), generation)
                    generation = store.get("generation", 0)
                    client = None
                if client is None:
                    client = reader(load_key(store))
                result = await asyncio.to_thread(fetch, client, optional_blocked)
                if changed.is_set() or stop.is_set() or not observe(store, plugins, result, generation):
                    continue
                generation = store.get("generation", 0)
                failures = 0
                if not stop.is_set() and not changed.is_set():
                    try:
                        await asyncio.to_thread(process_one, store, client, load_key(store), generation)
                    except (PilotError, ValueError, OSError):
                        with store.tx():
                            if store.get("generation", 0) == generation:
                                store.set("external_paused", True)
                                store.queue(
                                    f"external-paused:{generation}:{int(time.time())}", "notice:system", time.time(),
                                    "Отправка FunPay приостановлена: проверьте заказ и результат в личном кабинете. "
                                    "Неопределённые запросы не повторяются автоматически.",
                                )
        except TemporaryError:
            if generation != store.get("generation", 0):
                continue
            failures += 1
            paused(store, "Связь временно недоступна. Показывается последний снимок.", "system")
            delay = min(1800, 120 * 2 ** min(failures, 4))
        except (PilotError, ValueError):
            if generation != store.get("generation", 0):
                continue
            paused(store, "Доступ не подтверждён. Проверьте разрешение и ключ.", "key")
            blocked = True
            client = None
        # The local CLI is a different process. Check only the local generation while waiting.
        deadline = time.monotonic() + delay
        while not stop.is_set() and not changed.is_set() and generation == store.get("generation", 0):
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                await asyncio.wait_for(changed.wait(), timeout=min(10, left))
            except TimeoutError:
                pass
