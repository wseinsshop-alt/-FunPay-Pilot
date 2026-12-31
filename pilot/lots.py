"""Seller visibility and optional, individually versioned lot changes."""

import hashlib
import json
import re
import time
from dataclasses import dataclass, field

from .funpay import (
    LOCAL_LINK,
    AccessDenied,
    Document,
    PilotError,
    RateLimited,
    SessionMissing,
    TemporaryError,
    WriteCancelled,
    parse_account,
)
from .inventory import valid_lot
from .market import require, result

SHOWCASE = "showcase"
LOT_BATCH_SIZE = 5


def use_showcase(store):
    """Unconfigured accounts use the account-wide switch, including on upgrade."""
    return store.pget("sleep_manage", True) and store.pget("sleep_showcase", True)


def profile_lots(html, account):
    """Called for the authenticated user’s own /users/<id>/ page only."""
    root = Document(html).root
    result = {}
    for group in root.find(cls="offer"):
        title = group.first(cls="offer-list-title") or group.first(cls="offer-list-title-container")
        link = title.first(tag="a") if title else None
        section = re.fullmatch(
            LOCAL_LINK + r"/lots/([1-9]\d{0,12})/", link.attrs.get("href", "") if link else ""
        )
        if not section:
            continue
        # Current seller profiles omit data-user. Only the matching management
        # link in this group can replace it. A conflicting owner always wins.
        trade = f"/lots/{section[1]}/trade"
        managed = any(
            re.fullmatch(LOCAL_LINK + trade, link.attrs.get("href", ""))
            for link in group.find(cls="btn-plus", tag="a")
        )
        for row in group.find(cls="tc-item", tag="a"):
            lot = re.fullmatch(LOCAL_LINK + r"/lots/offer\?id=([1-9]\d{0,18})", row.attrs.get("href", ""))
            owner = row.attrs.get("data-user")
            if not lot or row.has("warning") or row.has("disabled"):
                continue
            if (owner is None and not managed) or (owner is not None and owner != str(account)):
                continue
            result[lot[1]] = section[1]
    return result


def seller_page(client, path):
    html = client._request(path)
    user, csrf = parse_account(html)
    if user["id"] != client.account["id"]:
        raise PilotError("Страница принадлежит другому аккаунту.")
    if csrf:
        client.csrf = csrf
    return Document(html).root


def raise_target(client, section, listed):
    if not re.fullmatch(r"[1-9]\d{0,12}", section):
        raise PilotError("Неверный ID раздела.")
    root = seller_page(client, f"/lots/{section}/trade")
    button = root.first(cls="js-lot-raise")
    table = root.first(cls="showcase-table")
    if not button or not table or "disabled" in button.attrs or button.has("disabled"):
        return None
    game = button.attrs.get("data-game")
    if (
        not game
        or not re.fullmatch(r"[1-9]\d{0,12}", game)
        or button.attrs.get("data-node", section) != section
    ):
        return None
    for row in table.find(cls="tc-item", tag="a"):
        lot = row.attrs.get("data-offer")
        if not lot:
            link = re.fullmatch(LOCAL_LINK + r"/lots/offer\?id=([1-9]\d{0,18})", row.attrs.get("href", ""))
            lot = link[1] if link else None
        if (
            lot in listed
            and listed[lot] == section
            and not row.has("warning")
            and not row.has("disabled")
            and row.attrs.get("data-user", str(client.account["id"])) == str(client.account["id"])
        ):
            return game
    return None


@dataclass(frozen=True)
class LotForm:
    lot: str
    active: bool
    fields: tuple = field(repr=False)
    section: str | None = None

    def fingerprint(self, *, with_version=True):
        ignore = {"active", "csrf_token"}
        if not with_version:
            ignore.update({"version", "revision", "updated_at"})
        values = [x for x in self.fields if x[0] not in ignore]
        return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def inspect_lot(client, lot, section=None):
    if not valid_lot(lot):
        raise PilotError("Неверный ID лота.")
    if section is not None and not re.fullmatch(r"[1-9][0-9]{0,12}", str(section)):
        raise PilotError("Неверный ID раздела.")
    prefix = f"node={section}&" if section else ""
    root = seller_page(client, f"/lots/offerEdit?{prefix}offer={lot}")
    forms = [
        f
        for f in root.find(tag="form")
        if re.fullmatch(LOCAL_LINK + "/lots/offerSave", f.attrs.get("action", ""))
        and f.attrs.get("method", "").lower() == "post"
    ]
    if len(forms) != 1:
        raise PilotError("Не удалось подтвердить форму лота.")
    fields = []
    active = None
    for node in forms[0].find():
        attrs = node.attrs
        name = attrs.get("name")
        if not name or node.tag not in ("input", "textarea", "select") or "disabled" in attrs:
            continue
        kind = attrs.get("type", "").lower()
        if kind in {"submit", "button", "reset", "image"}:
            continue
        if kind == "file" or name in {"deleted", "delete"} and attrs.get("value") not in {"", "0"}:
            raise PilotError("Изменение этой формы небезопасно.")
        if name == "active":
            if active is not None or kind != "checkbox" or attrs.get("value", "on") != "on":
                raise PilotError("Неоднозначный статус лота.")
            active = "checked" in attrs
            continue
        if kind in {"checkbox", "radio"} and "checked" not in attrs:
            continue
        if node.tag == "select":
            choices = [opt for opt in node.find(tag="option") if "disabled" not in opt.attrs]
            selected = [opt for opt in choices if "selected" in opt.attrs]
            if not selected and "multiple" not in attrs:
                selected = choices[:1]
            fields.extend((name, opt.attrs.get("value", opt.text())) for opt in selected)
        elif node.tag == "textarea":
            if any(not isinstance(child, str) for child in node.children):
                raise PilotError("Не удалось проверить содержимое формы.")
            fields.append((name, "".join(node.children)))
        else:
            fields.append((name, attrs.get("value", "on" if kind == "checkbox" else "")))
    known = dict(fields)
    if (
        active is None
        or [v for k, v in fields if k == "offer_id"] != [lot]
        or (section and known.get("node_id", section) != section)
        or not known.get("csrf_token")
        or not any(known.get(k) for k in ("version", "revision", "updated_at"))
        or any(
            value and ("secret" in key.lower() or key in ("auto_delivery", "auto")) for key, value in fields
        )
    ):
        raise PilotError("Нет проверяемой версии или лот содержит автовыдачу площадки.")
    return LotForm(lot, active, tuple(fields), section)


def set_active(client, before, active):
    require(client, "sleep")
    if before.active == active:
        raise PilotError("Лот был изменён вручную.")
    fields = [*before.fields, ("active", "on" if active else "")]
    data = result(client._request("/lots/offerSave", fields, permission="sleep"))
    if data.get("errors") or data.get("error"):
        raise PilotError("Изменение не подтверждено.")
    after = inspect_lot(client, before.lot, before.section)
    if after.active != active or after.fingerprint(with_version=False) != before.fingerprint(
        with_version=False
    ):
        raise PilotError("Лот изменился. Нужна ручная сверка.")
    return after


def record_lot(store, lot, state, fingerprint=None):
    with store.tx() as c:
        c.execute(
            "INSERT OR REPLACE INTO sleep_lots VALUES(?,?,?,?,?)",
            (store.account(), lot, state, fingerprint, int(time.time())),
        )


def visibility_state(store):
    with store.tx(False) as c:
        row = c.execute(
            "SELECT state FROM sleep_lots WHERE account=? AND lot=?", (store.account(), SHOWCASE)
        ).fetchone()
        return row[0] if row else "restored"


def _legacy_trade_switch(root):
    """Compatibility with the older settings page without a named trade lock."""
    menu = root.first(cls="menu-item-trade", tag="a")
    lists = list(root.find(cls="setting-list", tag="div"))
    if not menu or not menu.first(cls="badge", tag="span") or len(lists) != 1:
        raise PilotError("Не удалось подтвердить настройки продавца.")
    groups = list(lists[0].find(cls="setting-group", tag="div"))
    if len(groups) < 2 or not groups[-1].first(cls="btn-notice-channel", tag="button"):
        raise PilotError("Неизвестный формат настроек.")
    return groups[-2]


def hidden(client):
    """The trade lock is scoped to the logged-in seller, not any other radio group."""
    root = seller_page(client, "/account/settings")
    boxes = list(root.find(cls="trade-lock-setting-box"))
    if boxes:
        if len(boxes) != 1 or boxes[0].attrs.get("data-user") != str(client.account["id"]):
            raise PilotError("Не удалось подтвердить владельца витрины.")
        controls = list(boxes[0].find(cls="megaswitch"))
        if len(controls) != 1:
            raise PilotError("Переключатель витрины не подтверждён.")
        control = controls[0]
    else:
        control = _legacy_trade_switch(root)
    switches = list(control.find(cls="megaswitch-radio"))
    active = [s for s in switches if s.has("active")]
    if (
        len(switches) != 2
        or {s.attrs.get("data-value") for s in switches} != {"0", "1"}
        or len(active) != 1
        or any(
            s.has("disabled")
            or s.has("megaswitch-locked")
            or s.has("megaswitch-disabled")
            or "disabled" in s.attrs
            or s.attrs.get("aria-disabled") == "true"
            for s in [*boxes, control, *switches]
        )
    ):
        raise PilotError("Показ предложений не подтверждён.")
    return active[0].attrs["data-value"] == "1"


def observe_visibility(store, client):
    """A read-only check never grants the right to reopen a manually hidden store."""
    if not client.account or getattr(client, "is_seller", None) is False:
        raise PilotError("Не подтверждены права продавца.")
    current = hidden(client)
    with store.tx():
        if not store.configured() or str(client.account["id"]) != store.account():
            raise PilotError("Аккаунт изменился.")
        store.pset("visibility_check", {"hidden": current, "time": int(time.time())})
    return current


def visibility_step(store, client, admins, sleeping):
    """Change only the visibility of the seller's storefront, never an offer's active bit."""
    require(client, "sleep")
    state = visibility_state(store)
    if state == "manual" and not sleeping:
        record_lot(store, SHOWCASE, "restored")
        return False
    if state not in {"restored", "disabled"} or (not sleeping and state == "restored"):
        return False
    before = observe_visibility(store, client)
    if sleeping and state == "disabled":
        if not before:
            record_lot(store, SHOWCASE, "manual")
            store.enqueue(
                [("plugins", "Витрина открыта вручную. Pilot не будет скрывать её повторно.")], admins
            )
        return False
    if before == sleeping:
        record_lot(store, SHOWCASE, "manual" if sleeping else "restored")
        if sleeping:
            store.enqueue([("plugins", "Витрина уже скрыта. При выходе из сна Pilot её не откроет.")], admins)
        return False
    if not client.csrf:
        raise PilotError("Нет подтверждённого токена формы витрины.")
    with store.tx():
        require(client, "sleep")
        if visibility_state(store) != state:
            return False
        record_lot(store, SHOWCASE, "disabling" if sleeping else "restoring")
    try:
        raw = client._request(
            "/trade/tradeLockSettings",
            {"csrf_token": client.csrf, "userId": client.account["id"], "mode": int(sleeping)},
            permission="sleep",
        )
        response = result(raw)
        if response.get("error") or response.get("errors") or response.get("success") is False:
            raise PilotError("Изменение видимости отклонено.")
        if observe_visibility(store, client) != sleeping:
            raise PilotError("Смена видимости не подтверждена.")
    except WriteCancelled:
        # The final guard rejected the operation before any request went out.
        record_lot(store, SHOWCASE, state)
        raise
    except Exception:
        with store.tx():
            record_lot(store, SHOWCASE, "unknown")
            text = (
                "⚠️ Видимость не подтверждена. Проверьте витрину в настройках FunPay. Автоповтор заблокирован."
            )
            store.enqueue([("plugins", text)], admins)
        raise
    with store.tx():
        record_lot(store, SHOWCASE, "disabled" if sleeping else "restored")
        text = (
            "🌙 Все предложения скрыты. Настройки лотов сохранены."
            if sleeping
            else "☀️ Показ витрины восстановлен."
        )
        store.enqueue([("plugins", text)], admins)
    return True


def sleep_step(store, client, admins, sleeping, listed, *, limit=1):
    """Bound work per tick. The recorded set survives restarts and profile changes."""
    require(client, "sleep")
    with store.tx(False) as c:
        saved = {
            r["lot"]: r
            for r in c.execute(
                "SELECT * FROM sleep_lots WHERE account=? AND lot!=?", (store.account(), SHOWCASE)
            )
        }
    if sleeping:
        candidates = [lot for lot in listed if lot not in saved or saved[lot]["state"] == "restored"]
    else:
        candidates = [lot for lot, r in saved.items() if r["state"] == "disabled"]
    if not candidates:
        return False
    # A missing or unversioned form must not starve all other offers.
    cursor = "sleep_cursor:" + ("pause" if sleeping else "restore")
    candidates.sort()
    last = store.pget(cursor, "")
    start = next((i for i, lot in enumerate(candidates) if lot > last), 0)
    changed = False
    for todo in (candidates[start:] + candidates[:start])[:limit]:
        require(client, "sleep")
        store.pset(cursor, todo)
        try:
            changed |= _switch_lot(store, client, admins, sleeping, listed, saved, todo)
        except (RateLimited, AccessDenied, SessionMissing, TemporaryError):
            raise
        except PilotError:
            if limit == 1:
                raise
            store.once(
                "plugins",
                f"sleep-form:{todo}:{int(time.time()) // 86400}",
                f"⚠️ Лот #{todo} не удалось проверить. Сверьте его вручную на FunPay.",
                admins,
            )
    return changed


def _switch_lot(store, client, admins, sleeping, listed, saved, todo):
    section = listed[todo] if sleeping else store.pget("sleep_section:" + todo)
    before = inspect_lot(client, todo, section)
    if sleeping and not before.active:
        return False
    if not sleeping and (before.active or before.fingerprint() != saved[todo]["fingerprint"]):
        record_lot(store, todo, "restored" if before.active else "conflict")
        store.once(
            "plugins",
            f"lot-conflict:{todo}:{saved[todo]['updated']}",
            f"Лот #{todo} изменён вручную. Pilot не включал его. Проверьте лот.",
            admins,
        )
        return True
    with store.tx() as c:
        require(client, "sleep")
        current = c.execute(
            "SELECT * FROM sleep_lots WHERE account=? AND lot=?", (store.account(), todo)
        ).fetchone()
        if current != saved.get(todo):
            return False
        if sleeping:
            store.pset("sleep_section:" + todo, section)
        record_lot(store, todo, "disabling" if sleeping else "restoring")
    try:
        after = set_active(client, before, not sleeping)
    except WriteCancelled:
        record_lot(store, todo, "restored" if sleeping else "disabled", before.fingerprint())
        raise
    except Exception:
        record_lot(store, todo, "unknown")
        raise
    record_lot(store, todo, "disabled" if sleeping else "restored", after.fingerprint())
    store.enqueue(
        [("plugins", f"Лот #{todo} " + ("приостановлен." if sleeping else "восстановлен."))], admins
    )
    return True
