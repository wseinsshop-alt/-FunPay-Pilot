"""SQLite vault, monotonic Telegram offset and transactional notification outbox."""

import json
import os
import sqlite3
import stat
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from cryptography.fernet import Fernet

from .errors import InputError
from .inventory import Inventory
from .migration import migrate


class Store(Inventory):
    def __init__(self, path, key):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise InputError("Недопустимый путь базы.")
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if info.st_nlink != 1 or not stat.S_ISREG(info.st_mode):
                raise InputError("Нужен обычный файл базы.")
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        self.key = key
        self.cipher = Fernet(key)
        self.local = threading.local()
        with self.tx() as c:
            migrate(c, self.cipher)
            token = c.execute("SELECT secret FROM vault").fetchone()[0]
            if token:
                self.cipher.decrypt(token)
            sample = c.execute("SELECT secret FROM units LIMIT 1").fetchone()
            if sample:
                self.cipher.decrypt(sample[0])

    @contextmanager
    def tx(self, write=True):
        """Nested synchronous calls share the lock. Never await inside a transaction."""
        current = getattr(self.local, "db", None)
        if current is not None:
            yield current
            return
        c = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA foreign_keys=ON")
            c.execute("PRAGMA secure_delete=ON")
            c.execute("PRAGMA trusted_schema=OFF")
            c.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            self.local.db = c
            yield c
            c.commit()
        except BaseException:
            c.rollback()
            raise
        finally:
            self.local.db = None
            c.close()

    def check(self):
        with self.tx(False) as c:
            if (
                c.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                or c.execute("PRAGMA foreign_key_check").fetchone()
            ):
                raise InputError("Не пройдена проверка SQLite.")
            self.read()
            for row in c.execute("SELECT secret FROM units"):
                self.cipher.decrypt(row[0])

    def recover(self):
        """A previous process may have crashed after sending a request."""
        with self.tx() as c:
            changed = c.execute("UPDATE operations SET state='unknown' WHERE state='sending'").rowcount
            changed += c.execute(
                "UPDATE sleep_lots SET state='unknown' WHERE state IN ('disabling','restoring')"
            ).rowcount
            return changed

    def snapshot(self):
        with self.tx(False) as c:
            rev, on, raw = c.execute("SELECT revision,secret IS NOT NULL,snapshot FROM vault").fetchone()
            return rev, bool(on), json.loads(raw or "{}")

    def read(self):
        with self.tx(False) as c:
            rev, token, raw = c.execute("SELECT revision,secret,snapshot FROM vault").fetchone()
            return rev, self.cipher.decrypt(token).decode() if token else "", json.loads(raw or "{}")

    def configured(self):
        return self.snapshot()[1]

    def account(self):
        return self.get("last_account", "0")

    def connect(self, revision, key, snap):
        new = str(snap["id"])
        with self.tx() as c:
            if self.snapshot()[0] != revision:
                return False
            if (
                self.account() != new
                and c.execute(
                    "SELECT 1 FROM sleep_lots WHERE account=? AND state NOT IN ('restored','manual')",
                    (self.account(),),
                ).fetchone()
            ):
                raise InputError("Сначала проверьте лоты спящего режима.")
            c.execute(
                "UPDATE vault SET revision=revision+1,secret=?,snapshot=? WHERE id=1",
                (self.cipher.encrypt(key.encode()), json.dumps(snap, ensure_ascii=False)),
            )
            self.set("last_account", new)
            self.set("next:check", 0)
            self.pset("visibility_check", None)
            self.pset("online_last", None)
            self.pset("online_error", False)
            c.execute("DELETE FROM preferences WHERE owner=0 AND k LIKE ?", (f"fp:{new}:denied:%",))
            self.set("blocked", None)
            self.set("last_failure", None)
            self._forget_account_notices(c)
            from .observations import observe

            observe(self, snap, baseline=True)
            return True

    def refresh(self, revision, snap, events=(), admins=()):
        with self.tx() as c:
            if str(snap.get("id")) != self.account():
                return False
            ok = (
                c.execute(
                    "UPDATE vault SET snapshot=? WHERE revision=? AND secret IS NOT NULL",
                    (json.dumps(snap, ensure_ascii=False), revision),
                ).rowcount
                == 1
            )
            if ok:
                self._enqueue(c, events, admins)
            return ok

    def observe(self, revision, snap, admins):
        from .observations import observe

        with self.tx():
            if self.snapshot()[:2] != (revision, True) or self.account() != str(snap.get("id")):
                return False
            events = observe(self, snap)
            self.set("last_failure", None)
            self.set("blocked", None)
            return self.refresh(revision, snap, events, admins)

    @staticmethod
    def _forget_account_notices(c):
        c.execute("DELETE FROM outbox WHERE kind NOT IN ('system','update')")

    def disconnect(self):
        with self.tx() as c:
            c.execute("UPDATE vault SET revision=revision+1,secret=NULL,snapshot=NULL")
            self._forget_account_notices(c)
            self.set("blocked", None)

    def menu(self, admin):
        with self.tx(False) as c:
            row = c.execute("SELECT message FROM menus WHERE admin=?", (admin,)).fetchone()
            return row[0] if row else None

    def save_menu(self, admin, message):
        with self.tx() as c:
            c.execute("INSERT OR REPLACE INTO menus VALUES(?,?)", (admin, message))

    def offset(self, value=None):
        with self.tx(value is not None) as c:
            if value is not None:
                c.execute(
                    "INSERT INTO runtime VALUES('offset',?) ON CONFLICT(k) DO UPDATE SET v=max(v,excluded.v)",
                    (value,),
                )
            row = c.execute("SELECT v FROM runtime WHERE k='offset'").fetchone()
            return row[0] if row else 0

    def accept_update(self, uid, update_id):
        # Durable per-admin receipt, including destructive confirmations replayed in a batch.
        with self.tx() as c:
            return (
                c.execute(
                    """INSERT INTO runtime VALUES(?,?) ON CONFLICT(k) DO UPDATE
                SET v=excluded.v WHERE excluded.v>v""",
                    (f"received:{uid}", update_id),
                ).rowcount
                == 1
            )

    def get(self, k, default=None, owner=0):
        with self.tx(False) as c:
            row = c.execute("SELECT v FROM preferences WHERE owner=? AND k=?", (owner, k)).fetchone()
            return json.loads(row[0]) if row else default

    def set(self, k, value, owner=0):
        with self.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO preferences VALUES(?,?,?)",
                (owner, k, json.dumps(value, ensure_ascii=False, allow_nan=False)),
            )

    def pget(self, k, default=None):
        return self.get(f"fp:{self.account()}:{k}", default)

    def pset(self, k, value):
        with self.tx():
            self.set(f"fp:{self.account()}:{k}", value)

    def enabled(self, plugin):
        return self.pget("enabled:" + plugin, False) is True

    def notice(self, uid, kind):
        return self.get("notice:" + kind, True, uid) is True

    def notice_preferences(self, uid):
        with self.tx(False) as c:
            rows = c.execute("SELECT k,v FROM preferences WHERE owner=? AND k LIKE 'notice:%'", (uid,))
            return {k.removeprefix("notice:"): json.loads(v) is True for k, v in rows}

    def set_notices(self, uid, kinds, value):
        with self.tx() as c:
            for kind in kinds:
                self.set("notice:" + kind, bool(value), uid)
                if not value:
                    c.execute("DELETE FROM outbox WHERE admin=? AND kind=?", (uid, kind))

    def _enqueue(self, c, events, admins):
        from .settings import NOTICES

        for kind, text in events:
            if kind not in NOTICES:
                continue
            for uid in set(admins):
                if not self.notice(uid, kind):
                    continue
                c.execute(
                    """DELETE FROM outbox WHERE id IN (
                    SELECT o.id FROM outbox o JOIN notice_attempts a ON a.id=o.id
                    WHERE o.admin=? AND a.retry_at IS NULL ORDER BY o.id DESC LIMIT -1 OFFSET 20
                )""",
                    (uid,),
                )
                count = c.execute("SELECT count(*) FROM outbox WHERE admin=?", (uid,)).fetchone()[0]
                if count < 200:
                    c.execute("INSERT INTO outbox(admin,kind,text) VALUES(?,?,?)", (uid, kind, text[:1000]))
                elif count == 200 and self.notice(uid, "system"):
                    c.execute(
                        "INSERT INTO outbox(admin,kind,text) VALUES(?,?,?)",
                        (
                            uid,
                            "system",
                            "Очередь уведомлений переполнена. Проверьте последние события на FunPay.",
                        ),
                    )

    def enqueue(self, events, admins):
        with self.tx() as c:
            self._enqueue(c, events, admins)

    def once(self, kind, key, text, admins):
        with self.tx() as c:
            if c.execute(
                "INSERT OR IGNORE INTO event_keys VALUES(?,?,?,?)",
                (self.account(), kind, key, int(time.time())),
            ).rowcount:
                self._enqueue(c, [(kind, text)], admins)
                return True
            return False

    def next_notice(self, *, now=None):
        """Reserve a send. Telegram has no sendMessage idempotency key.

        A crash after reservation leaves the outcome unconfirmed. Keep that
        notification visible in the menu without sending it a second time.
        """
        now = int(time.time()) if now is None else now
        with self.tx() as c:
            row = c.execute(
                """SELECT o.id,o.admin,o.kind,o.text FROM outbox o
                LEFT JOIN notice_attempts a ON a.id=o.id
                WHERE (a.id IS NULL OR a.retry_at<=?)
                AND NOT EXISTS (
                    SELECT 1 FROM outbox other JOIN notice_attempts w ON w.id=other.id
                    WHERE other.admin=o.admin AND w.retry_at>?
                ) ORDER BY o.id LIMIT 1""",
                (now, now),
            ).fetchone()
            if row:
                c.execute(
                    """INSERT INTO notice_attempts VALUES(?,NULL,1,NULL)
                    ON CONFLICT(id) DO UPDATE SET retry_at=NULL,attempts=attempts+1,code=NULL""",
                    (row[0],),
                )
                return tuple(row)

    def defer_notice(self, ident, code, seconds=0):
        with self.tx() as c:
            row = c.execute("SELECT attempts FROM notice_attempts WHERE id=?", (ident,)).fetchone()
            if not row:
                return
            delay = None
            if code == 429 or code and 500 <= code <= 599:
                delay = int(time.time()) + max(seconds, min(600, 5 * 2 ** min(row[0] - 1, 7))) + 1
            c.execute("UPDATE notice_attempts SET retry_at=?,code=? WHERE id=?", (delay, code, ident))

    def notice_status(self, uid):
        with self.tx(False) as c:
            return [
                dict(row)
                for row in c.execute(
                    """SELECT o.kind,o.text,a.code,a.retry_at FROM outbox o JOIN notice_attempts a ON a.id=o.id
                   WHERE o.admin=? ORDER BY o.id DESC LIMIT 3""",
                    (uid,),
                )
            ]

    def finish_notice(self, ident, delivered):
        with self.tx() as c:
            if c.execute("DELETE FROM outbox WHERE id=?", (ident,)).rowcount and delivered:
                self.count_notice()

    def claim(self):
        with self.tx() as c:
            row = c.execute("SELECT id,admin,kind,text FROM outbox ORDER BY id LIMIT 1").fetchone()
            if row:
                c.execute("DELETE FROM outbox WHERE id=?", (row[0],))
                return row[1:]
        return None

    def count_notice(self):
        with self.tx() as c:
            c.execute("INSERT INTO runtime VALUES('notices_sent',1) ON CONFLICT(k) DO UPDATE SET v=v+1")

    def notice_count(self):
        with self.tx(False) as c:
            row = c.execute("SELECT v FROM runtime WHERE k='notices_sent'").fetchone()
            return row[0] if row else 0

    def reset_stats(self):
        with self.tx() as c:
            c.execute("DELETE FROM runtime WHERE k='notices_sent'")
            self.pset("stats_cursor", c.execute("SELECT coalesce(max(id),0) FROM operations").fetchone()[0])

    def pending_lots(self):
        with self.tx(False) as c:
            return c.execute(
                "SELECT count(*) FROM sleep_lots WHERE account=? AND state!='restored'", (self.account(),)
            ).fetchone()[0]

    def factory_reset(self):
        with self.tx() as c:
            c.execute("UPDATE vault SET revision=revision+1,secret=NULL,snapshot=NULL WHERE id=1")
            # Blind tombstones prevent future imports from recycling exposed codes.
            c.execute("INSERT OR IGNORE INTO spent SELECT digest FROM units WHERE state!='available'")
            for table in (
                "outbox",
                "legacy_archive",
                "lot_map",
                "units",
                "depots",
                "operations",
                "buyers_orders",
                "sleep_lots",
                "event_keys",
            ):
                c.execute(f"DELETE FROM {table}")
            c.execute("""DELETE FROM preferences WHERE k NOT IN ('avatar_digest','telegram_bot_id','rate_until',
                         'next:poll','next:candidate','maintenance_seen')""")
            c.execute("DELETE FROM runtime WHERE k!='offset' AND k NOT LIKE 'received:%'")
