"""SQLite state shared by the Telegram service and local operator commands."""

import base64
import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet

from .catalog import NOTICE as NOTICE
from .catalog import NOTICES, PLUGINS
from .errors import InputError
from .inventory import Inventory, valid_id

TABLES = (
    "warehouses",
    "stock",
    "bindings",
    "reservations",
    "events",
    "tasks",
    "notices",
    "stats",
    "used_codes",
    "order_state",
    "tickets",
    "audit",
)
GLOBAL_KEYS = {
    "telegram_offset",
    "funpay_key_cipher",
    "funpay_pending_key_cipher",
    "funpay_live",
    "account_id",
    "generation",
    "branding_original",
    "update_notice",
    "update_request",
    "last_telegram_bot",
}
SCHEMA = Path(__file__).with_name("schema.sql")
MSK = ZoneInfo("Europe/Moscow")


class Store(Inventory):
    def __init__(self, path, key, *, demo=False):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.path.is_symlink():
            raise InputError("Недопустимый путь базы.")
        self.key = key
        self.cipher = Fernet(key)
        self.demo = demo
        self._local = threading.local()
        self._migrate()

    def _migrate(self):
        c = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            self.path.chmod(0o600)
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA secure_delete=ON")
            # No executescript inside a pre-existing transaction (it would implicitly commit).
            c.execute("BEGIN IMMEDIATE")
            version = c.execute("PRAGMA user_version").fetchone()[0]
            if version > 1:
                raise InputError("База требует более новой версии приложения.")
            if not version:
                for statement in SCHEMA.read_text(encoding="utf-8").split(";"):
                    if statement.strip():
                        c.execute(statement)
                if c.execute("PRAGMA index_list(warehouses)").fetchone():
                    # Old databases have UNIQUE(name). IDs and all references stay unchanged.
                    c.execute(
                        "CREATE TABLE warehouses_v1(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL)"
                    )
                    c.execute("INSERT INTO warehouses_v1 SELECT id,name FROM warehouses")
                    c.execute("DROP TABLE warehouses")
                    c.execute("ALTER TABLE warehouses_v1 RENAME TO warehouses")
                c.execute("""INSERT OR IGNORE INTO order_state(order_id,status,updated)
                             SELECT json_extract(payload,'$.order_id'),kind,created FROM events
                             WHERE kind IN ('confirmed','cancelled','disputed') AND json_valid(payload)
                             ORDER BY created DESC,rowid DESC""")
                c.execute("PRAGMA user_version=1")
            if c.execute("PRAGMA foreign_key_check").fetchone():
                raise InputError("Повреждены связи в базе.")
            c.commit()
        finally:
            c.close()

    @contextmanager
    def tx(self):
        # Nested store calls in a single synchronous operation share its atomic transaction.
        current = getattr(self._local, "connection", None)
        if current is not None:
            yield current
            return
        c = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        c.row_factory = sqlite3.Row
        try:
            c.execute("PRAGMA foreign_keys=ON")
            c.execute("PRAGMA secure_delete=ON")
            c.execute("BEGIN IMMEDIATE")
            self._local.connection = c
            yield c
            c.commit()
        except BaseException:
            c.rollback()
            raise
        finally:
            self._local.connection = None
            c.close()

    def check(self):
        with self.tx() as c:
            if c.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise InputError("Не пройдена проверка SQLite.")
            sample = c.execute("SELECT secret FROM stock LIMIT 1").fetchone()
            if sample:
                self.cipher.decrypt(sample[0])
            if secret := self.get("funpay_key_cipher"):
                self.cipher.decrypt(secret.encode("ascii"))

    def get(self, k, default=None):
        with self.tx() as c:
            r = c.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
            return json.loads(r[0]) if r else default

    def set(self, k, v):
        with self.tx() as c:
            c.execute(
                "INSERT INTO settings VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (k, json.dumps(v, ensure_ascii=False, allow_nan=False)),
            )

    def enabled(self, p):
        return bool(self.get("enabled:" + p, False))

    def toggle(self, p):
        if p not in PLUGINS:
            raise InputError("Неизвестный плагин.")
        with self.tx():
            enabled = not self.enabled(p)
            self.set("enabled:" + p, enabled)
            return enabled

    def notice(self, uid, kind):
        with self.tx():
            return self.get(f"notice:{uid}:{kind}", self.get("notice:" + NOTICES[kind], True))

    def set_notice(self, uid, kind, value):
        if kind not in NOTICES:
            raise InputError("Неизвестный тип события.")
        self.set(f"notice:{uid}:{kind}", bool(value))

    def session(self, uid):
        with self.tx() as c:
            row = c.execute("SELECT * FROM sessions WHERE admin=?", (uid,)).fetchone()
            return dict(row) if row else {"page": "home", "message": None, "last_input": 0}

    def save_session(self, uid, mid, page, last_input):
        with self.tx() as c:
            c.execute("INSERT OR REPLACE INTO sessions VALUES(?,?,?,?)", (uid, mid, page, last_input))

    def invalidate(self):
        with self.tx() as c:
            self.set("generation", self.get("generation", 0) + 1)
            c.execute("UPDATE sessions SET page='home'")

    def order_blocked(self, order):
        with self.tx() as c:
            return bool(
                c.execute(
                    """SELECT 1 FROM order_state
                WHERE order_id=? AND status IN ('cancelled','disputed','confirmed')""",
                    (order,),
                ).fetchone()
            )

    def put_event(self, event, kind, payload):
        if (
            not isinstance(payload, dict)
            or not isinstance(event, str)
            or not 1 <= len(event) <= 128
            or not event.isprintable()
        ):
            raise InputError("Некорректное событие.")
        with self.tx() as c:
            now = int(time.time())
            if c.execute("SELECT 1 FROM events WHERE id=?", (event,)).fetchone():
                return False
            if c.execute("SELECT 1 FROM events WHERE processed=0 LIMIT 1 OFFSET 4999").fetchone():
                raise InputError("Очередь событий заполнена. Повторите после обработки.")
            inserted = c.execute(
                "INSERT OR IGNORE INTO events(id,kind,payload,created) VALUES(?,?,?,?)",
                (event, kind, json.dumps(payload, ensure_ascii=False, allow_nan=False), now),
            ).rowcount
            if not inserted:
                return False
            if kind in {"paid_order", "delivered", "confirmed", "cancelled", "disputed"}:
                order = payload.get("order_id")
                if not valid_id(order):
                    raise InputError("Неверный номер заказа.")
                # Terminal state wins even when a delayed event appears later or in the next batch.
                c.execute(
                    """INSERT INTO order_state VALUES(?,?,?) ON CONFLICT(order_id)
                    DO UPDATE SET status=excluded.status,updated=excluded.updated
                    WHERE order_state.status NOT IN ('cancelled','confirmed')
                    AND (order_state.status!='disputed' OR excluded.status IN ('confirmed','cancelled'))
                    AND NOT (order_state.status='delivered' AND excluded.status='paid_order')""",
                    (order, kind, now),
                )
                if kind in {"confirmed", "cancelled", "disputed"}:
                    c.executemany(
                        "UPDATE tasks SET state='cancelled' WHERE state='pending' AND id=?",
                        [(p + ":" + order,) for p in ("reminder", "support", "delivery", "reserve")],
                    )
                    c.execute(
                        "UPDATE tickets SET status='cancelled',updated=? WHERE status='draft' AND order_id=?",
                        (now, order),
                    )
            return True

    def queue(self, item, plugin, due, message):
        with self.tx() as c:
            return bool(
                c.execute(
                    "INSERT OR IGNORE INTO tasks(id,plugin,due,message) VALUES(?,?,?,?)",
                    (item, plugin, int(due), message[:1900]),
                ).rowcount
            )

    def tasks(self):
        with self.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM tasks ORDER BY due DESC LIMIT 50")]

    def tickets(self):
        with self.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM tickets ORDER BY updated DESC,order_id")]

    def ticket(self, order, external_id=None):
        with self.tx() as c:
            if external_id is not None:
                if not valid_id(external_id) or self.order_blocked(order):
                    raise InputError("Нельзя привязать номер. Проверьте заказ и ID.")
                changed = c.execute(
                    """UPDATE tickets SET external_id=?,status='open',updated=?
                                WHERE order_id=? AND status='draft'""",
                    (external_id, int(time.time()), order),
                ).rowcount
            else:
                changed = c.execute(
                    """UPDATE tickets SET status='closed',updated=?
                                WHERE order_id=? AND status='open'""",
                    (int(time.time()), order),
                ).rowcount
            if not changed:
                raise InputError("Статус обращения изменился.")
            c.execute("UPDATE tasks SET state='done' WHERE id=?", ("support:" + order,))

    def stats(self, p, now=None):
        dt = datetime.fromtimestamp(time.time() if now is None else now, MSK)
        start = int(dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
        with self.tx() as c:
            epoch = self.get("stats_epoch", 0)
            cursor = self.get("stats_cursor", 0)
            return tuple(
                c.execute(
                    """SELECT COALESCE(SUM(CASE WHEN ts>=? THEN units ELSE 0 END),0),
                                      COALESCE(SUM(units),0) FROM (
                        SELECT s.ts,coalesce(r.qty,1) units FROM stats s LEFT JOIN reservations r
                        ON s.plugin='delivery' AND r.order_id=s.item
                        WHERE s.plugin=? AND s.ts>=? AND s.rowid>?)""",
                    (start, p, epoch, cursor),
                ).fetchone()
            )

    def reset_stats(self):
        # Row cursor also counts operations performed in the same second as the reset.
        with self.tx() as c:
            self.set("stats_cursor", c.execute("SELECT coalesce(max(rowid),0) FROM stats").fetchone()[0])
            self.set("stats_epoch", 0)

    def unfinished(self):
        with self.tx() as c:
            return {
                "резервы": c.execute("""SELECT count(*) FROM reservations
                    WHERE state NOT IN ('delivered','cancelled','retired')""").fetchone()[0],
                "заказы": c.execute("""SELECT count(*) FROM order_state WHERE status
                    IN ('paid_order','delivered','disputed')""").fetchone()[0],
                "обращения": c.execute("SELECT count(*) FROM tickets WHERE status='open'").fetchone()[0],
                "задания": c.execute("""SELECT count(*) FROM tasks t
                    WHERE (plugin IN ('reminder','support') OR id LIKE 'delivery:%')
                    AND (state='sending' OR (state='pending' AND NOT EXISTS(SELECT 1 FROM notices n WHERE n.task=t.id)))""").fetchone()[
                    0
                ],
            }

    def ensure_idle(self):
        outstanding = {k: v for k, v in self.unfinished().items() if v}
        if outstanding:
            raise InputError(
                "Завершите локальные операции. " + ", ".join(f"{k} — {v}" for k, v in outstanding.items())
            )

    def select_account(self, account, username):
        """Freeze the old profile atomically. Credentials and Telegram state are never archived."""
        if type(account) is not int or account <= 0:
            raise InputError("Не удалось подтвердить ID аккаунта.")
        with self.tx() as c:
            previous = self.get("account_id")
            legacy = self.get("funpay_live", {}).get("snapshot") or self.get("snapshot", {})
            if previous is None and legacy.get("account") and legacy["account"] != username:
                raise InputError("Ник старого профиля не совпадает. Сначала подтвердите прежний профиль.")
            if previous is not None and previous != account:
                self.ensure_idle()
                self._archive(c, previous)
                self._restore(c, account)
            self.set("account_id", account)
            self.invalidate()

    def _archive(self, c, account):
        for entity in (*TABLES, "settings"):
            for row in c.execute(f"SELECT * FROM {entity} ORDER BY rowid"):
                if entity == "settings" and (row["k"] in GLOBAL_KEYS or row["k"].startswith("notice:")):
                    continue
                values = list(row)
                if entity == "stock":
                    values[3] = base64.b64encode(values[3]).decode("ascii")
                sealed = self.cipher.encrypt(json.dumps(values).encode())
                c.execute("INSERT INTO profile_rows VALUES(?,?,?)", (account, entity, sealed))
        for entity in reversed(TABLES):
            c.execute(f"DELETE FROM {entity}")
        c.executemany(
            "DELETE FROM settings WHERE k=?",
            [
                (k,)
                for (k,) in c.execute("SELECT k FROM settings")
                if k not in GLOBAL_KEYS and not k.startswith("notice:")
            ],
        )

    def _restore(self, c, account):
        for entity in (*TABLES, "settings"):
            for (sealed,) in c.execute(
                "SELECT payload FROM profile_rows WHERE account=? AND entity=? ORDER BY rowid",
                (account, entity),
            ):
                values = json.loads(self.cipher.decrypt(sealed))
                if entity == "stock":
                    values[3] = base64.b64decode(values[3], validate=True)
                placeholders = ",".join("?" for _ in values)
                c.execute(f"INSERT INTO {entity} VALUES({placeholders})", values)
        c.execute("DELETE FROM profile_rows WHERE account=?", (account,))

    def factory_reset(self):
        with self.tx() as c:
            self.ensure_idle()
            offset = self.get("telegram_offset")
            report = self.get("update_notice")
            generation = self.get("generation", 0)
            for table in (*reversed(TABLES), "profile_rows", "settings"):
                c.execute(f"DELETE FROM {table}")
            if offset is not None:
                self.set("telegram_offset", offset)
            if report:
                self.set("update_notice", report)
            self.set("generation", generation)
            self.set("funpay_key_cipher", "")  # Do not fall back to an old environment secret.
            self.invalidate()
        self.checkpoint()

    def checkpoint(self):
        with sqlite3.connect(self.path, timeout=10) as c:
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        c.close()

    def backup(self, dest):
        from .backup import backup

        backup(self.path, Path(dest), self.key)


def load_key(path, *, create=True):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if create and not path.exists():
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(Fernet.generate_key())
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            pass
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o007:
        raise InputError("Проверьте доступ к файлу ключа.")
    value = path.read_bytes().strip()
    Fernet(value)
    return value
