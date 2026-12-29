"""Single-process automation. Only a committed claim can precede a remote mutation."""

import re
import time
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from . import lots, market, support
from .dashboard import fill_template
from .errors import InputError
from .funpay import AccessDenied, PilotError, RateLimited, TemporaryError
from .inventory import valid_order
from .orders import read_one
from .permissions import permitted
from .settings import sleeping

PLUGINS = {
    "raise": ("🚀 Автоподнятие лотов", "account"),
    "review": ("⭐ Автоответ на отзывы", "account"),
    "reminder": ("⏳ Автонапоминание", "account"),
    "support": ("🎫 Автообращение", "account"),
    "payout": ("💸 Автовывод", "account"),
    "delivery": ("📦 Автовыдача", "sales"),
}
INTERVALS = {"raise": (120, 10080), "reminder": (60, 43200), "support": (1440, 43200)}
DEFAULTS = {"raise_interval": 240, "reminder_interval": 1440, "reminder_limit": 1, "support_interval": 2880}
DAILY_LIMITS = {"support": 1, "reminder": 10}


def parse_option(name, raw):
    text = raw.strip()
    if name.endswith("_interval") or name == "reminder_limit":
        lo, hi = (1, 3) if name == "reminder_limit" else INTERVALS[name.removesuffix("_interval")]
        if not re.fullmatch(r"[0-9]{1,6}", text) or not lo <= int(text) <= hi:
            raise InputError(f"Допустимо целое число от {lo} до {hi}.")
        return int(text)
    if name == "payout_threshold":
        m = re.fullmatch(r"([0-9]{1,12}(?:[.,][0-9]{1,2})?)\s*(RUB|USD|EUR|₽|\$|€)", text.upper())
        if not m or Decimal(m[1].replace(",", ".")) <= 0:
            raise InputError("Введите положительную сумму и валюту, например 1500 RUB.")
        return {
            "currency": {"₽": "RUB", "$": "USD", "€": "EUR"}.get(m[2], m[2]),
            "amount": m[1].replace(",", "."),
        }
    if name == "balance_lot":
        if not re.fullmatch(r"[1-9][0-9]{0,14}", text):
            raise InputError("Введите ID существующего лота, от 1 до 15 цифр.")
        return text
    if name == "reminder_template" or re.fullmatch("review:[1-5]", name):
        if text == "-" and name.startswith("review:"):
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


def configure(store, name, value):
    with store.tx():
        store.pset(name, parse_option(name, value))
        if name == "payout_threshold":
            store.pset("above_threshold", False)
        if name == "balance_lot":
            store.pset("last:available_balances", {})
        store.pset("config_epoch", store.pget("config_epoch", 0) + 1)


def requirements(store, plugin, snap):
    if not store.configured() or store.account() == "0":
        return "Сначала подключите свой аккаунт."
    if not permitted(plugin):
        return "Операция недоступна без отдельного разрешения в конфигурации VPS."
    if store.pget("denied:" + plugin):
        return "Площадка отклонила запрос. Проверьте доступ и подключение."
    if (
        plugin in {"reminder", "delivery", "support"}
        and snap.get("_facts")
        and not any(type(row.get("disputed")) is bool for row in snap["_facts"].values())
    ):
        return "FunPay не подтвердил статус спора. Отправка недоступна."
    if plugin == "payout":
        target = store.pget("payout_threshold") or {}
        if not target.get("amount"):
            return "Укажите порог и валюту."
        if target.get("currency") not in (snap.get("available_balances") or {}):
            return "Доступная сумма не подтверждена. Укажите лот для чтения баланса."
    if plugin == "review" and not any(store.pget(f"review:{v}") for v in range(1, 6)):
        return "Настройте хотя бы один шаблон."
    if plugin == "reminder" and not store.pget("reminder_template"):
        return "Введите шаблон напоминания."
    if plugin == "delivery" and not store.bindings():
        return "Привяжите склад к ID лота."
    if (
        plugin in {"reminder", "support", "delivery", "review"}
        and "_facts" not in snap
        and snap.get("_orders")
    ):
        return "Сведения о заказах сейчас недоступны."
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


def options(store, snap, connected):
    with store.tx(False):
        settings = {name: store.pget(name, default) for name, default in DEFAULTS.items()}
        for name in (
            "balance_lot",
            "reminder_template",
            "payout_threshold",
            *(f"review:{i}" for i in range(1, 6)),
        ):
            settings[name] = store.pget(name)
        enabled = {p: store.enabled(p) for p in PLUGINS}
        reasons = {p: requirements(store, p, snap) for p in PLUGINS}
        active = {p for p in PLUGINS if connected and enabled[p] and not reasons[p]}
        if current_sleep(store):
            active.discard("raise")
        return {
            "enabled": enabled,
            "reasons": reasons,
            "active": active,
            "config": settings,
            "counters": store.counters(),
            "warehouses": store.warehouses(),
            "bindings": store.bindings(),
            "pending_lots": store.pending_lots(),
            "lot_access": permitted("sleep"),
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
        client.write_guard = self.allowed

    def now(self):
        return int(self.clock())

    def allowed(self, plugin):
        s = self.s
        with s.tx(False):
            if (
                not permitted(plugin)
                or s.snapshot()[:2] != (self.rev, True)
                or self.account != s.account()
                or s.pget("config_epoch", 0) != self.epoch
                or s.pget("denied:" + plugin)
                or s.get("blocked") == self.rev
                or s.get("rate_until", 0) > self.now()
            ):
                return False
            if plugin == "sleep":
                return self.sleep == current_sleep(s)
            return s.enabled(plugin) and (plugin != "raise" or not current_sleep(s))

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
        if row["state"] != "active" or row["disputed"] == 1:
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
            elif plugin == "support":
                text = None
            else:
                name = "reminder_template" if plugin == "reminder" else f"review:{order.review}"
                text = fill_template(parse_option(name, s.pget(name, "")), oid)
                if plugin == "reminder" and oid not in text:
                    text = f"Заказ #{oid}\n" + text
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
                ref = support.send_ticket(self.client, order, delivered, prepared)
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
        due = sorted((self.s.pget("raise_due:" + sec, 0), sec) for sec in set(listed.values()))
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
            eligible = [r["oid"] for r in rows if self._eligible(c, plugin, r)]
            if not eligible:
                return []
            start = self.s.pget("rotation:" + plugin, 0) % len(eligible)
            return (eligible[start:] + eligible[:start])[:2]

    def _run(self, plugin):
        if plugin == "raise":
            return self.raise_one()
        if plugin == "sleep":
            if self.sleep and not isinstance(self.client.listed, dict):
                raise PilotError("Список лотов не подтверждён.")
            return lots.sleep_step(self.s, self.client, self.admins, self.sleep, self.client.listed or {})
        candidates = self.candidates(plugin)
        for oid in candidates:
            self.s.pset("rotation:" + plugin, self.s.pget("rotation:" + plugin, 0) + 1)
            if self.perform(plugin, oid):
                return True
        return False

    def run(self):
        snap = self.s.snapshot()[2]
        for plugin in ("sleep", "delivery", "review", "support", "reminder", "raise"):
            if plugin in {"review", "support", "reminder", "delivery"} and "order_details" in snap.get(
                "_blocked_sources", []
            ):
                continue
            if not self.allowed(plugin) or (
                plugin == "sleep" and not self.sleep and not self.s.pending_lots()
            ):
                continue
            try:
                self._run(plugin)
            except RateLimited:
                raise
            except AccessDenied:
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
                    message = "Не удалось безопасно изменить лоты. Проверьте их вручную."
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
