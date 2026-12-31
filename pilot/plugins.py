"""Single-process automation. Only a committed claim can precede a remote mutation."""

import os
import re
import time
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from . import lots, market, support
from .dashboard import fill_template
from .errors import InputError
from .funpay import AccessDenied, PilotError, RateLimited, SessionMissing, TemporaryError
from .inventory import valid_order
from .orders import read_one
from .permissions import FLAGS, permitted
from .settings import sleeping

PLUGINS = {
    "online": ("🌐 Вечный онлайн", "account"),
    "raise": ("🚀 Автоподнятие лотов", "account"),
    "review": ("⭐ Автоответ на отзывы", "account"),
    "reminder": ("⏳ Автонапоминание", "account"),
    "support": ("🎫 Автообращение", "account"),
    "payout": ("💸 Автовывод", "account"),
    "delivery": ("📦 Автовыдача", "sales"),
}
INTERVALS = {"raise": (120, 10080), "reminder": (60, 43200), "support": (1440, 43200)}
DEFAULTS = {"raise_interval": 240, "reminder_interval": 1440, "reminder_limit": 1, "support_interval": 2880}
ORDER_PLUGINS = {"reminder", "delivery", "support", "review"}
DAILY_LIMITS = {"support": 1, "reminder": 10}


def parse_option(name, raw):
    text = raw.strip()
    if name in {f"{p}_interval" for p in INTERVALS} or name == "reminder_limit":
        lo, hi = (1, 3) if name == "reminder_limit" else INTERVALS[name.removesuffix("_interval")]
        match = re.fullmatch(r"([0-9]{1,6})\s*(мин|м|ч|д|m|h|d)?", text.casefold())
        if not match or (name == "reminder_limit" and match[2]):
            raise InputError(f"Введите целое число от {lo} до {hi}.")
        minutes = int(match[1]) * {"ч": 60, "h": 60, "д": 1440, "d": 1440}.get(match[2], 1)
        if not lo <= minutes <= hi:
            raise InputError(f"Допустимо целое число от {lo} до {hi}.")
        return minutes
    if name == "payout_threshold":
        m = re.fullmatch(r"([0-9]{1,12}(?:[.,][0-9]{1,2})?)\s*(RUB|USD|EUR|₽|\$|€)", text.upper())
        if not m or Decimal(m[1].replace(",", ".")) <= 0:
            raise InputError("Введите положительную сумму и валюту, например 1500 RUB.")
        return {
            "currency": {"₽": "RUB", "$": "USD", "€": "EUR"}.get(m[2], m[2]),
            "amount": m[1].replace(",", "."),
        }
    if name == "balance_lot":
        return "" if text == "-" else lot_number(text)
    if name in {"reminder_template", "support_template"} or re.fullmatch("review:[1-5]", name):
        if text == "-":
            return ""
        if (
            not text
            or len(text.encode("utf-16-le")) // 2 > 900
            or any(not ch.isprintable() and ch != "\n" for ch in text)
            or re.search(r"[{}]", text.replace("{order_id}", ""))
        ):
            raise InputError("Нужен текст до 900 символов. Поддерживается только {order_id}.")
        return text
    raise InputError("Неизвестная настройка.")


def lot_number(text):
    m = re.fullmatch(
        r"(?:#|https://funpay\.com/lots/(?:offer\?id=|offerEdit\?(?:node=[1-9][0-9]{0,12}&)?offer=))?"
        r"([1-9][0-9]{0,18})",
        text.strip(),
    )
    if not m:
        raise InputError("Укажите числовой ID лота или ссылку на предложение FunPay.")
    return m[1]


def configure(store, name, value):
    with store.tx():
        if store.account() == "0":
            raise InputError("Сначала подключите FunPay в настройках.")
        parsed = parse_option(name, value)
        if store.pget(name) == parsed:
            return
        store.pset(name, parsed)
        if name == "payout_threshold":
            store.pset("above_threshold", False)
        if name == "balance_lot":
            store.pset("last:available_balances", {})
        store.pset("config_epoch", store.pget("config_epoch", 0) + 1)


def message_for(store, plugin, oid, stars=None):
    """The preview and the actual operation must use the same template."""
    name = f"review:{stars}" if plugin == "review" else plugin + "_template"
    template = store.pget(name)
    if not template:
        return ""
    text = fill_template(parse_option(name, template), oid)
    if plugin == "reminder" and oid not in text:
        text = f"Заказ #{oid}\n" + text
    if len(text.encode("utf-16-le")) // 2 > 1500:
        raise InputError("После подстановки номера текст слишком длинный. Сократите шаблон.")
    return text


def starter_template(store, plugin):
    if plugin == "review" and not any(store.pget(f"review:{v}") for v in range(1, 6)):
        return "review:5", "Спасибо за покупку и высокую оценку!"
    if plugin == "reminder" and not store.pget("reminder_template"):
        return (
            "reminder_template",
            "Заказ #{order_id} выдан. Если всё в порядке, подтвердите получение на FunPay. Если нужна помощь, напишите в чат.",
        )
    return None


def requirements(store, plugin, snap):
    """Only setup errors prevent opting in. Live availability is checked separately."""
    if not store.configured() or store.account() == "0":
        return "Подключите FunPay в разделе «Настройки → Golden Key»."
    if not permitted(plugin):
        flag = FLAGS[plugin] if permitted("read") else FLAGS["read"]
        return f"Отключено на сервере. Проверьте {flag} в bot.env."
    if plugin == "payout" and not (store.pget("payout_threshold") or {}).get("amount"):
        return "Нажмите «Порог» и укажите сумму с валютой."
    if plugin == "review" and not any(store.pget(f"review:{v}") for v in range(1, 6)):
        return "Нажмите «Включить» для готового ответа на 5 ⭐ или выберите оценку."
    if plugin == "reminder" and not store.pget("reminder_template"):
        return "Нажмите «Включить» для готового напоминания или задайте свой шаблон."
    if plugin == "delivery" and not store.bindings():
        return "Откройте «Склады», создайте склад, загрузите TXT и привяжите лот."
    return ""


def unresolved(store, kind):
    """Only explicit manual reconciliation can release an ambiguous action."""
    with store.tx(False) as c:
        if kind == "raise":
            rows = c.execute(
                """SELECT subject,id FROM operations WHERE account=? AND plugin='raise'
                   AND state='unknown' ORDER BY id""",
                (store.account(),),
            )
        elif kind == "sleep":
            rows = c.execute(
                """SELECT lot,updated FROM sleep_lots WHERE account=? AND state IN ('unknown','conflict')
                   ORDER BY updated,lot""",
                (store.account(),),
            )
        else:
            raise InputError("Неизвестный тип проверки.")
        return dict(rows)


def acknowledge(store, kind, subject, expected):
    with store.tx() as c:
        if unresolved(store, kind).get(subject) != expected:
            raise InputError("Состояние уже изменилось. Откройте раздел заново.")
        now = int(time.time())
        if kind == "sleep":
            if current_sleep(store):
                raise InputError("Сначала выйдите из спящего режима.")
            lots.record_lot(store, subject, "restored")
        else:
            c.execute(
                "UPDATE operations SET state='retired',updated=? WHERE account=? AND id=?",
                (now, store.account(), expected),
            )
            # Preserve the existing cooldown. No remote request is made on acknowledgement.
        store.pset("config_epoch", store.pget("config_epoch", 0) + 1)


def pause_reason(store, plugin, snap, connected):
    if plugin not in {"online", "payout"} and snap.get("_seller") is False:
        return "FunPay не подтвердил доступ продавца для этого профиля."
    if store.pget("denied:" + plugin):
        return "FunPay отклонил запрос. Проверьте доступ и повторно подключите ключ."
    if store.get("rate_until", 0) > time.time():
        return "Действует ограничение FunPay. Проверка возобновится автоматически."
    if not connected or store.get("blocked") == store.snapshot()[0]:
        return "Проверьте подключение в разделе «Настройки → Golden Key»."
    if plugin in {"delivery", "reminder"} and (
        os.getenv("PILOT_CHAT_READ_ALLOWED", "1") != "1" or "chats" in snap.get("_blocked_sources", [])
    ):
        return "Чтение чата недоступно. Нельзя подтвердить получателя и результат отправки."
    if plugin in {"delivery", "reminder", "online"}:
        if "runner" in snap.get("_blocked_sources", []):
            return "FunPay не разрешил доступ к сеансу. Проверьте подключение."
        if snap.get("_runner_recheck"):
            return "FunPay запросил повторную проверку сеанса. Дождитесь следующей синхронизации."
    if plugin == "online":
        last = store.pget("online_last")
        if store.pget("online_error") or (last and time.time() - last > 180):
            return "FunPay не подтвердил связь. Бот повторит проверку автоматически."
    if plugin == "raise":
        if current_sleep(store):
            return "Поднятие возобновится после выхода из спящего режима."
        if store.pending_lots():
            return "Ожидаю восстановления или ручной сверки лотов после сна."
        if os.getenv("PILOT_PROFILE_ALLOWED", "1") != "1":
            return "Чтение профиля отключено на сервере."
        if "_lots" not in snap:
            return "Не удалось получить список предложений. Нажмите «Проверить»."
        if not snap["_lots"]:
            return "Пока нет подтверждённых активных лотов."
        if set(snap["_lots"].values()).issubset(unresolved(store, "raise")):
            return "Сверьте последнее поднятие на FunPay и отметьте проверку в боте."
    if plugin in ORDER_PLUGINS:
        if os.getenv("PILOT_ORDER_DETAILS_ALLOWED", "1") != "1":
            return "Чтение деталей заказов отключено на сервере."
        if {"orders", "order_details"}.intersection(snap.get("_blocked_sources", [])):
            return "FunPay ограничил доступ к заказам. Нажмите «Проверить» после восстановления доступа."
        if "_orders" not in snap or (snap["_orders"] and not snap.get("_facts")):
            return "Ожидаю подтверждённые данные о продажах."
        if plugin != "review":
            paid = [oid for oid, state in snap["_orders"].items() if state == "active"]
            if paid and not any(snap["_facts"].get(oid, {}).get("disputed") is False for oid in paid):
                return "Пока нет оплаченных заказов с подтверждённым отсутствием спора."
    if plugin == "delivery" and not any(w["available"] and w["bound"] for w in store.warehouses()):
        return "На привязанных складах нет товаров. Загрузите TXT."
    if plugin == "payout":
        currency = (store.pget("payout_threshold") or {}).get("currency")
        if currency not in (snap.get("available_balances") or {}):
            return "Доступная сумма не подтверждена. Укажите лот для баланса и нажмите «Проверить»."
    return ""


def toggle(store, plugin, enabled, snap, now=None):
    if plugin not in PLUGINS:
        raise InputError("Нет такого плагина.")
    with store.tx():
        if enabled and (reason := requirements(store, plugin, snap)):
            raise InputError(reason)
        if store.enabled(plugin) == enabled:
            return
        store.pset("enabled:" + plugin, enabled)
        if plugin == "online":
            store.pset("online_error", False)
            store.pset("online_last", None)
        store.pset("config_epoch", store.pget("config_epoch", 0) + 1)
        if enabled:
            store.pset("enabled_at:" + plugin, int(time.time() if now is None else now))
            if plugin == "payout":
                store.pset("above_threshold", False)
            if plugin in ("delivery", "review"):
                # No automation backlog on opt-in, or after a deliberate pause.
                field = "fresh" if plugin == "delivery" else "new_review"
                with store.tx() as c:
                    c.execute(f"UPDATE buyers_orders SET {field}=0 WHERE account=?", (store.account(),))


def current_sleep(store):
    return sleeping(store.get("schedule"), store.get("sleep_override"))


def sleep_problem(store):
    """Explain the actual restriction before an administrator confirms a change."""
    rev, configured, snap = store.snapshot()
    if not configured:
        return "Подключите FunPay в разделе «Настройки → Golden Key»."
    if not permitted("sleep"):
        flag = FLAGS["sleep"] if permitted("read") else FLAGS["read"]
        return f"Управление лотами отключено на сервере. Проверьте {flag} в bot.env."
    if snap.get("_seller") is False:
        return "FunPay не подтвердил права продавца."
    if store.get("blocked") == rev:
        return "Доступ приостановлен. Проверьте Golden Key."
    if store.pget("denied:sleep"):
        return "FunPay отклонил изменение. Проверьте доступ и повторно подключите ключ."
    if not lots.use_showcase(store) and os.getenv("PILOT_PROFILE_ALLOWED", "1") != "1":
        return "Чтение лотов отключено на сервере. Проверьте PILOT_PROFILE_ALLOWED."
    return ""


def options(store, snap, connected):
    with store.tx(False):
        settings = {name: store.pget(name, default) for name, default in DEFAULTS.items()}
        for name in (
            "balance_lot",
            "reminder_template",
            "support_template",
            "payout_threshold",
            *(f"review:{i}" for i in range(1, 6)),
        ):
            settings[name] = store.pget(name)
        enabled = {p: store.enabled(p) for p in PLUGINS}
        setup = {p: requirements(store, p, snap) for p in PLUGINS}
        reasons = {p: setup[p] or pause_reason(store, p, snap, connected) for p in PLUGINS}
        active = {p for p in PLUGINS if enabled[p] and not reasons[p]}
        if not store.pget("online_last"):
            active.discard("online")
        listed = snap.get("_lots") or {}
        unknown = unresolved(store, "raise")
        due = [store.pget("raise_due:" + sec, 0) for sec in set(listed.values()) - unknown.keys()]
        return {
            "enabled": enabled,
            "online_last": store.pget("online_last"),
            "profile_online": snap.get("_online") if connected else None,
            "unknown_raise": unknown,
            "unknown_sleep": unresolved(store, "sleep"),
            "listed": listed,
            "section_names": snap.get("_section_names", {}),
            "raise_due": min(due, default=0),
            "balances": snap.get("available_balances") or {},
            "sleep_lots": store.pget("sleep_manage", True),
            "showcase": lots.use_showcase(store),
            "visibility": lots.visibility_state(store),
            "visibility_check": store.pget("visibility_check"),
            "sleep_problem": sleep_problem(store),
            "sleep_limited": store.get("rate_until", 0) > time.time(),
            "sleep_override": store.get("sleep_override"),
            "reasons": reasons,
            "active": active,
            "config": settings,
            "counters": store.counters(),
            "warehouses": store.warehouses(),
            "bindings": store.bindings(),
            "pending_lots": store.pending_lots(),
            "lot_access": permitted("sleep") and store.configured(),
        }


class Engine:
    """One bounded run per fresh account snapshot. No scheduled tasks per buyer."""

    def __init__(self, store, client, key, revision, admins, clock=time.time):
        self.s = store
        self.client = client
        self.key = key
        self.rev = revision
        self.admins = admins
        self.account = str(client.account["id"])
        self.clock = clock
        self.epoch = store.pget("config_epoch", 0)
        self.sleep = current_sleep(store)
        self.manage_lots = store.pget("sleep_manage", True)
        self.showcase = lots.use_showcase(store)
        client.write_guard = self.allowed

    def now(self):
        return int(self.clock())

    def allowed(self, plugin):
        s = self.s
        with s.tx(False):
            pending = s.get("maintenance_pending") or {}
            if (
                not permitted(plugin)
                or getattr(self.client, "is_seller", None) is False
                or (pending and self.now() - pending.get("time", 0) < 1800)
                or s.snapshot()[:2] != (self.rev, True)
                or self.account != s.account()
                or s.pget("config_epoch", 0) != self.epoch
                or s.pget("denied:" + plugin)
                or s.get("blocked") == self.rev
                or s.get("rate_until", 0) > self.now()
            ):
                return False
            if plugin == "sleep":
                return (
                    self.sleep == current_sleep(s)
                    and self.manage_lots == s.pget("sleep_manage", True)
                    and self.showcase == lots.use_showcase(s)
                    and (not self.sleep or self.manage_lots)
                    and (self.showcase or os.getenv("PILOT_PROFILE_ALLOWED", "1") == "1")
                )
            if plugin in ORDER_PLUGINS and os.getenv("PILOT_ORDER_DETAILS_ALLOWED", "1") != "1":
                return False
            if plugin in {"delivery", "reminder"} and os.getenv("PILOT_CHAT_READ_ALLOWED", "1") != "1":
                return False
            if plugin == "raise" and os.getenv("PILOT_PROFILE_ALLOWED", "1") != "1":
                return False
            return s.enabled(plugin) and (
                plugin != "raise" or (not current_sleep(s) and not s.pending_lots())
            )

    def _daily(self, c, plugin):
        if plugin not in DAILY_LIMITS:
            return True
        start = int(
            datetime.fromtimestamp(self.now(), ZoneInfo("Europe/Moscow"))
            .replace(hour=0, minute=0, second=0, microsecond=0)
            .timestamp()
        )
        return (
            c.execute(
                """SELECT count(*) FROM operations WHERE account=? AND plugin=? AND started>=?""",
                (self.account, plugin, start),
            ).fetchone()[0]
            < DAILY_LIMITS[plugin]
        )

    def _eligible(self, c, plugin, row):
        if not row or not self.allowed(plugin) or not self._daily(c, plugin):
            return None
        return self._sequence(c, plugin, row)

    def _sequence(self, c, plugin, row):
        oid = row["oid"]
        last = c.execute(
            """SELECT * FROM operations WHERE account=? AND subject=? AND plugin=?
            ORDER BY seq DESC LIMIT 1""",
            (self.account, oid, plugin),
        ).fetchone()
        if last and (plugin != "reminder" or last["state"] != "done"):
            return None
        if plugin == "review":
            if (
                row["new_review"]
                and row["review"]
                and row["state"] == "completed"
                and self.s.pget(f"review:{row['review']}")
            ):
                return 1
            return None
        if row["state"] != "active" or row["disputed"] != 0:
            return None
        if plugin == "delivery":
            if (
                row["fresh"]
                and not row["delivered"]
                and row["lot"]
                and row["qty"]
                and c.execute(
                    "SELECT 1 FROM lot_map WHERE account=? AND lot=?", (self.account, row["lot"])
                ).fetchone()
            ):
                return 1
            return None
        if not row["delivered"] or row["delivered"] <= 0:
            return None
        if plugin == "reminder" and (
            not self.s.pget("reminder_template")
            or c.execute(
                "SELECT 1 FROM operations WHERE account=? AND plugin='support' AND subject=?",
                (self.account, oid),
            ).fetchone()
        ):
            return None
        name = plugin + "_interval"
        interval = max(INTERVALS[plugin][0], int(self.s.pget(name, DEFAULTS[name]))) * 60
        if self.now() - (last["updated"] if last else row["delivered"]) < interval:
            return None
        if last and last["seq"] >= min(self.s.pget("reminder_limit", 1), 3):
            return None
        return last["seq"] + 1 if last else 1

    def _match(self, row, order, plugin):
        if (
            order.seller != self.account
            or row["oid"] != order.oid
            or row["buyer"] != order.buyer
            or (row["lot"] and row["lot"] != order.lot)
            or (row["qty"] and row["qty"] != order.qty)
        ):
            return False
        if plugin == "review":
            return (
                order.state == "completed"
                and order.review == row["review"]
                and order.visible
                and order.replied is False
                and order.disputed is not True
            )
        if not order.safe_paid:
            return False
        if plugin == "delivery":
            return (
                order.manual_lot
                and not order.native_delivery
                and order.paid_at is not None
                and self.s.pget("enabled_at:delivery", row["first_seen"]) <= order.paid_at <= self.now()
            )
        return bool(row["delivered"] and (not order.paid_at or order.paid_at <= row["delivered"]))

    def _claim(self, plugin, order):
        oid = order.oid
        s = self.s
        with s.tx() as c:
            row = c.execute(
                "SELECT * FROM buyers_orders WHERE account=? AND oid=?", (self.account, oid)
            ).fetchone()
            seq = self._eligible(c, plugin, row)
            if not seq or not self._match(row, order, plugin):
                return None
            if plugin == "delivery":
                text = f"Заказ #{oid}\n" + s._reserve(c, order)
            else:
                text = message_for(s, plugin, oid, order.review)
                if not text and plugin != "support":
                    return None
            now = self.now()
            cursor = c.execute(
                """INSERT INTO operations(account,plugin,subject,seq,started,state,updated,lot,qty)
                             VALUES(?,?,?,?,?,'sending',?,?,?)""",
                (self.account, plugin, oid, seq, now, now, order.lot, order.qty),
            )
            return cursor.lastrowid, text, row["delivered"]

    def _finish(self, op, plugin, order, ref):
        with self.s.tx() as c:
            now = self.now()
            if not c.execute(
                """UPDATE operations SET state='done',updated=?,ref=?
                        WHERE account=? AND id=? AND state='sending'""",
                (now, str(ref), self.account, op),
            ).rowcount:
                raise InputError("Операция изменилась.")
            if plugin == "delivery":
                self.s._finish_delivery(c, order.oid, order.qty, True, now)
            if plugin == "support":
                self.s.pset("ticket:" + order.oid, "open")
            note = f"{PLUGINS[plugin][0]} · #{order.oid}."
            if plugin == "support":
                note += f" Обращение №{ref} зарегистрировано."
            if plugin == "delivery":
                note += f" Выдано {order.qty} шт."
            self.s.enqueue([("plugins", note)], self.admins)

    def perform(self, plugin, oid):
        if plugin not in {"review", "reminder", "support", "delivery"} or not valid_order(oid):
            return False
        with self.s.tx(False) as c:
            row = c.execute(
                "SELECT * FROM buyers_orders WHERE account=? AND oid=?", (self.account, oid)
            ).fetchone()
            if not self._eligible(c, plugin, row):
                return False
        order = read_one(self.client, oid)
        if not self._match(row, order, plugin):
            self.s.once(
                "plugins",
                f"unsafe:{plugin}:{oid}",
                f"Заказ #{oid} пропущен. Проверьте оплату, спор, лот, выдачу и чат покупателя.",
                self.admins,
            )
            return False
        if plugin == "support":
            prepared = support.prepare_ticket(self.client, self.key, order)
        elif plugin in {"delivery", "reminder"}:
            after = market.prepare_message(self.client, order, plugin)
        if plugin != "review":
            # Preparing the form/chat can take time. Re-read before exposing units or sending.
            order = read_one(self.client, oid)
        claim = self._claim(plugin, order)
        if not claim:
            return False
        op, text, delivered = claim
        try:
            if not self.allowed(plugin):
                raise PermissionError
            if plugin == "review":
                ref = market.reply(self.client, order, text)
            elif plugin == "support":
                ref = support.send_ticket(self.client, order, delivered, prepared, note=text)
            else:
                ref = market.send_message(self.client, order, plugin, text, after)
            if not ref:
                raise PilotError("Ответ не подтверждён.")
            self._finish(op, plugin, order, ref)
            return True
        except Exception:
            self.unknown(op, plugin, oid)
            raise

    def unknown(self, op, plugin, subject):
        with self.s.tx() as c:
            if c.execute(
                "UPDATE operations SET state='unknown',updated=? WHERE id=? AND state='sending'",
                (self.now(), op),
            ).rowcount:
                self.s.enqueue(
                    [
                        (
                            "plugins",
                            f"{PLUGINS[plugin][0]} · #{subject}. Результат неизвестен. "
                            "Автоповтор заблокирован. Сверьте операцию вручную.",
                        )
                    ],
                    self.admins,
                )

    def raise_one(self):
        if not self.allowed("raise"):
            return False
        listed = self.client.listed
        if not isinstance(listed, dict):
            raise PilotError("Не удалось проверить активные лоты.")
        sections = set(listed.values()) - unresolved(self.s, "raise").keys()
        due = sorted((self.s.pget("raise_due:" + sec, 0), sec) for sec in sections)
        if not due or due[0][0] > self.now():
            return False
        section = due[0][1]
        game = lots.raise_target(self.client, section, listed)
        if not game:
            self.s.pset("raise_due:" + section, self.now() + 900)
            return False
        with self.s.tx() as c:
            if not self.allowed("raise") or self.s.pget("raise_due:" + section, 0) > self.now():
                return False
            now = self.now()
            last = c.execute(
                """SELECT * FROM operations WHERE account=? AND plugin='raise' AND subject=?
                              ORDER BY seq DESC LIMIT 1""",
                (self.account, section),
            ).fetchone()
            if last and last["state"] in {"unknown", "sending"}:
                self.s.pset("raise_due:" + section, now + 86400)
                return False
            interval = max(120, self.s.pget("raise_interval", 240)) * 60
            op = c.execute(
                """INSERT INTO operations(account,plugin,subject,seq,started,state,updated)
                  VALUES(?,'raise',?,?,?,'sending',?)""",
                (self.account, section, last["seq"] + 1 if last else 1, now, now),
            ).lastrowid
            self.s.pset("raise_due:" + section, now + interval)
        try:
            ok, wait, unlock = market.raise_group(self.client, game, [section])
            with self.s.tx() as c:
                next_time = max(self.now() + wait, unlock or 0, now + interval)
                self.s.pset("raise_due:" + section, next_time)
                c.execute(
                    "UPDATE operations SET state=?,updated=?,ref=? WHERE id=?",
                    ("done" if ok else "limited", self.now(), str(next_time), op),
                )
                if ok:
                    self.s.enqueue([("plugins", f"Подняты активные лоты раздела #{section}.")], self.admins)
            return ok
        except Exception:
            self.unknown(op, "raise", section)
            raise

    def candidates(self, plugin):
        with self.s.tx(False) as c:
            # This read transaction sees one stable snapshot; check the global
            # guards once here and again inside the final write transaction.
            if not self.allowed(plugin) or not self._daily(c, plugin):
                return []
            condition = {
                "delivery": "fresh=1 AND delivered IS NULL AND state='active'",
                "review": "new_review=1 AND state='completed'",
                "support": "delivered IS NOT NULL AND state='active'",
                "reminder": "delivered IS NOT NULL AND state='active'",
            }[plugin]
            rows = c.execute(
                f"""SELECT * FROM buyers_orders WHERE account=? AND {condition}
                                ORDER BY updated DESC,oid""",
                (self.account,),
            )
            eligible = [r["oid"] for r in rows if self._sequence(c, plugin, r)]
            if not eligible:
                return []
            start = self.s.pget("rotation:" + plugin, 0) % len(eligible)
            return (eligible[start:] + eligible[:start])[:2]

    def _run(self, plugin):
        if plugin == "raise":
            return self.raise_one()
        if plugin == "sleep":
            if self.sleep:
                if self.showcase:
                    return lots.visibility_step(self.s, self.client, self.admins, True)
                if not isinstance(self.client.listed, dict):
                    raise PilotError("Список лотов не подтверждён.")
                return lots.sleep_step(
                    self.s, self.client, self.admins, True, self.client.listed, limit=lots.LOT_BATCH_SIZE
                )
            # On upgrade, the previous release may have paused individual lots
            # before the new account-wide default took effect. Preserve its journal.
            changed = lots.visibility_step(self.s, self.client, self.admins, False)
            if self.s.pending_lots() and os.getenv("PILOT_PROFILE_ALLOWED", "1") == "1":
                return (
                    lots.sleep_step(self.s, self.client, self.admins, False, {}, limit=lots.LOT_BATCH_SIZE)
                    or changed
                )
            return changed
        candidates = self.candidates(plugin)
        for oid in candidates:
            self.s.pset("rotation:" + plugin, self.s.pget("rotation:" + plugin, 0) + 1)
            if self.perform(plugin, oid):
                return True
        return False

    def run(self, *, sleep_only=False):
        snap = self.s.snapshot()[2]
        actions = (
            ("sleep",) if sleep_only else ("sleep", "delivery", "review", "support", "reminder", "raise")
        )
        for plugin in actions:
            if not self.allowed(plugin) or (
                plugin == "sleep" and not self.sleep and not self.s.pending_lots()
            ):
                continue
            if plugin != "sleep" and (
                requirements(self.s, plugin, snap) or pause_reason(self.s, plugin, snap, True)
            ):
                continue
            try:
                self._run(plugin)
            except (RateLimited, SessionMissing):
                raise
            except AccessDenied as exc:
                if getattr(exc, "status", None) == 401:
                    raise SessionMissing("Сеанс FunPay истёк.") from None
                self.s.pset("denied:" + plugin, True)
                self.s.enqueue(
                    [
                        (
                            "plugins",
                            "Площадка отклонила операцию. Остановлено — "
                            + (PLUGINS[plugin][0] if plugin in PLUGINS else "управление лотами"),
                        )
                    ],
                    self.admins,
                )
                return
            except PermissionError:
                return
            except (InputError, PilotError, TemporaryError, ValueError, OSError) as exc:
                if plugin == "sleep":
                    if lots.visibility_state(self.s) == "unknown":
                        continue  # The visibility journal already sent a specific warning.
                    message = "⚠️ Не удалось подтвердить состояние предложений. Проверьте витрину на FunPay."
                else:
                    message = (
                        PLUGINS[plugin][0]
                        + " · "
                        + (
                            str(exc)
                            if isinstance(exc, InputError)
                            else "Операция не подтверждена. Проверьте данные и доступ."
                        )
                    )
                self.s.once("plugins", f"fault:{plugin}:{self.now() // 3600}", message, self.admins)
                if isinstance(exc, TemporaryError):
                    return


def record_manual_delivery(store, oid, now=None):
    """Explicit local fulfilment attestation. Messaging still requires live order checks."""
    oid = oid.strip().lstrip("#").upper()
    if not valid_order(oid):
        raise InputError("Неверный ID заказа.")
    now = int(time.time() if now is None else now)
    with store.tx() as c:
        account = store.account()
        if (
            not store.configured()
            or c.execute(
                "SELECT 1 FROM operations WHERE account=? AND plugin='delivery' AND subject=?", (account, oid)
            ).fetchone()
            or not c.execute(
                """UPDATE buyers_orders SET delivered=?,fresh=0 WHERE account=? AND oid=?
                         AND state='active' AND buyer IS NOT NULL AND delivered IS NULL
                         AND disputed=0 AND updated>=?""",
                (now, account, oid, now - 300),
            ).rowcount
        ):
            raise InputError(
                "Нужен проверенный оплаченный заказ без спора или предыдущей выдачи. Обновите данные."
            )
        c.execute(
            """INSERT INTO operations(account,plugin,subject,started,state,ref,updated)
                     VALUES(?,'manual',?,?,'done','manual',?)""",
            (account, oid, now, now),
        )
