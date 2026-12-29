"""Encrypted local inventory. A reserve is bound to the original units even after rebinding a lot."""

import hashlib
import hmac
import re
import time
import unicodedata

from .errors import InputError
from .telegram import MAX_TXT


def valid_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", value))


def valid_lot(lot):
    return isinstance(lot, str) and bool(re.fullmatch(r"[1-9][0-9]{0,19}", lot))


def clean_name(name):
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60 or not name.isprintable():
        raise InputError("Название склада должно содержать 1–60 печатных символов.")
    return name.strip()


class Inventory:
    def warehouse(self, name):
        with self.tx() as c:
            return c.execute("INSERT INTO warehouses(name) VALUES(?)", (clean_name(name),)).lastrowid

    def warehouses(self):
        with self.tx() as c:
            return [
                dict(r)
                for r in c.execute("""
                SELECT w.id, w.name,
                  count(CASE WHEN s.state='available' THEN 1 END) available,
                  count(CASE WHEN s.state='reserved' THEN 1 END) reserved,
                  count(CASE WHEN s.state='delivered' THEN 1 END) delivered,
                  (SELECT count(*) FROM bindings b WHERE b.warehouse=w.id) bound
                FROM warehouses w LEFT JOIN stock s ON s.warehouse=w.id
                GROUP BY w.id ORDER BY w.id
            """)
            ]

    def get_warehouse(self, w):
        row = next((r for r in self.warehouses() if r["id"] == w), None)
        if not row:
            raise InputError("Склад уже недоступен.")
        return row

    def rename(self, w, name):
        with self.tx() as c:
            if not c.execute("UPDATE warehouses SET name=? WHERE id=?", (clean_name(name), w)).rowcount:
                raise InputError("Склад не найден.")

    def delete_warehouse(self, w):
        with self.tx() as c:
            if self.get_warehouse(w)["reserved"]:
                raise InputError("На складе есть резервы или неподтверждённые выдачи.")
            # Keep digests of delivered units so a deleted warehouse cannot reissue an old code.
            c.execute(
                """INSERT OR IGNORE INTO used_codes SELECT digest FROM stock
                         WHERE warehouse=? AND state='delivered'""",
                (w,),
            )
            c.execute("DELETE FROM bindings WHERE warehouse=?", (w,))
            c.execute("DELETE FROM stock WHERE warehouse=?", (w,))
            c.execute("DELETE FROM warehouses WHERE id=?", (w,))

    @staticmethod
    def parse_codes(raw):
        if not isinstance(raw, bytes) or len(raw) > MAX_TXT:
            raise InputError("Нужен TXT не больше 1 МБ.")
        try:
            lines = raw.decode("utf-8-sig").replace("\r\n", "\n").split("\n")
        except UnicodeDecodeError:
            raise InputError("Требуется UTF-8.") from None
        lines = [line for line in lines if line.strip()]
        if not 1 <= len(lines) <= 5000:
            raise InputError("Нужно от 1 до 5000 непустых строк.")
        for line in lines:
            if (
                len(line) > 256
                or any(unicodedata.category(ch)[0] == "C" for ch in line)
                or any(ch in line for ch in (":", "|", ";", "@"))
                or re.search(r"(?i)(?:password|пароль|login|логин|golden_key)\s*=", line)
            ):
                raise InputError("Допустимы только отдельные лицензионные коды без данных для входа.")
        return lines

    def _new_codes(self, c, raw):
        codes = self.parse_codes(raw)
        unique = {}
        for code in codes:
            data = code.encode()
            digest = hmac.new(self.key, data, hashlib.sha256).hexdigest()
            if (
                digest not in unique
                and not c.execute(
                    "SELECT 1 FROM stock WHERE digest=? UNION ALL SELECT 1 FROM used_codes WHERE digest=?",
                    (digest, digest),
                ).fetchone()
            ):
                unique[digest] = data
        return unique, len(codes) - len(unique)

    def preview_codes(self, raw):
        with self.tx() as c:
            unique, dups = self._new_codes(c, raw)
            return len(unique), dups

    def import_codes(self, w, raw):
        with self.tx() as c:
            if not c.execute("SELECT 1 FROM warehouses WHERE id=?", (w,)).fetchone():
                raise InputError("Склад не найден.")
            unique, dups = self._new_codes(c, raw)
            c.executemany(
                "INSERT INTO stock(warehouse,digest,secret) VALUES(?,?,?)",
                ((w, digest, self.cipher.encrypt(data)) for digest, data in unique.items()),
            )
            if unique:
                c.execute(
                    "UPDATE tasks SET state='cancelled' WHERE plugin='delivery' AND id LIKE ?",
                    (f"empty:{w}:%",),
                )
            return len(unique), dups

    def bind(self, lot, w, *, expected="any"):
        if not valid_lot(lot):
            raise InputError("ID лота — 1–20 цифр, без начального нуля.")
        with self.tx() as c:
            self.get_warehouse(w)
            current = c.execute("SELECT warehouse FROM bindings WHERE lot=?", (lot,)).fetchone()
            if expected != "any" and (current[0] if current else None) != expected:
                raise InputError("Привязка уже существует или была изменена.")
            c.execute(
                "INSERT INTO bindings VALUES(?,?) ON CONFLICT(lot) DO UPDATE SET warehouse=excluded.warehouse",
                (lot, w),
            )

    def unbind(self, lot, *, expected=None):
        with self.tx() as c:
            if (
                not valid_lot(lot)
                or not c.execute(
                    "DELETE FROM bindings WHERE lot=? AND (? IS NULL OR warehouse=?)",
                    (lot, expected, expected),
                ).rowcount
            ):
                raise InputError("Лот не найден или привязка изменилась.")

    def bindings(self):
        with self.tx() as c:
            return [
                dict(r)
                for r in c.execute("""
                SELECT b.lot,w.name,w.id FROM bindings b JOIN warehouses w ON w.id=b.warehouse ORDER BY b.lot
            """)
            ]

    def reserve(self, order, lot, qty):
        """The explicit local reserve command is the owner's confirmation of order data."""
        if not valid_id(order) or not valid_lot(lot) or type(qty) is not int or not 1 <= qty <= 100:
            raise InputError("Неверный ID заказа, лота или количество.")
        with self.tx() as c:
            old = c.execute("SELECT lot,qty FROM reservations WHERE order_id=?", (order,)).fetchone()
            if old:
                if tuple(old) != (lot, qty):
                    raise InputError("Есть резерв с другими параметрами.")
                return False
            if (
                self.order_blocked(order)
                or c.execute(
                    "SELECT 1 FROM order_state WHERE order_id=? AND status='delivered'", (order,)
                ).fetchone()
            ):
                raise InputError("Заказ уже доставлен, закрыт или оспаривается.")
            row = c.execute("SELECT warehouse FROM bindings WHERE lot=?", (lot,)).fetchone()
            if not row:
                raise InputError("Нет привязки.")
            w = row[0]
            ids = [
                x[0]
                for x in c.execute(
                    "SELECT id FROM stock WHERE warehouse=? AND state='available' ORDER BY id LIMIT ?",
                    (w, qty),
                )
            ]
            if len(ids) != qty:
                raise InputError("Недостаточно товара. Резерв не создан.")
            now = int(time.time())
            c.execute("INSERT INTO reservations VALUES(?,?,?,?,?)", (order, lot, qty, "reserved", now))
            c.executemany(
                "UPDATE stock SET state='reserved',order_id=? WHERE id=?", [(order, i) for i in ids]
            )
            self.audit(order, "reserved")
            c.execute("UPDATE tasks SET state='cancelled' WHERE id=?", ("delivery:" + order,))
            self.queue(
                "reserve:" + order,
                "delivery",
                now,
                f"📦 Заказ #{order} · резерв {qty} шт. Проверьте доставку вручную.",
            )
            if not c.execute(
                "SELECT 1 FROM stock WHERE warehouse=? AND state='available'", (w,)
            ).fetchone():
                self.queue(
                    f"empty:{w}:{order}",
                    "delivery",
                    now,
                    f"📦 Склад №{w} пуст. Проверьте остаток вручную. Лоты на сайте не изменены.",
                )
            return True

    def reservations(self):
        with self.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM reservations ORDER BY created DESC,order_id")]

    def audit(self, order, action):
        with self.tx() as c:
            c.execute(
                "INSERT INTO audit(order_id,action,ts) VALUES(?,?,?)", (order, action, int(time.time()))
            )

    def mark_reservation(self, order, state):
        """Only release never-exposed units. Ambiguous/manual sends require reconciliation."""
        transitions = {
            "sending": {"reserved"},
            "unknown": {"sending"},
            "error": {"sending"},
            "cancelled": {"reserved"},
            "retired": {"unknown", "error", "sending"},
        }
        with self.tx() as c:
            r = c.execute("SELECT state FROM reservations WHERE order_id=?", (order,)).fetchone()
            if not r or r[0] not in transitions.get(state, set()):
                raise InputError("Нельзя повторить действие. Проверьте результат вручную.")
            if state == "sending" and self.order_blocked(order):
                raise InputError("Заказ закрыт или оспаривается.")
            c.execute("UPDATE reservations SET state=? WHERE order_id=?", (state, order))
            if state == "retired":
                # Exposed codes can be retired manually, never made available again.
                c.execute(
                    """INSERT OR IGNORE INTO used_codes SELECT digest FROM stock
                    WHERE order_id=? AND state='reserved'""",
                    (order,),
                )
                c.execute("DELETE FROM stock WHERE order_id=? AND state='reserved'", (order,))
                c.execute("UPDATE tasks SET state='cancelled' WHERE id=?", ("reserve:" + order,))
            if state == "cancelled":
                c.execute(
                    "UPDATE stock SET state='available',order_id=NULL WHERE order_id=? AND state='reserved'",
                    (order,),
                )
                c.execute("UPDATE tasks SET state='cancelled' WHERE id=?", ("reserve:" + order,))
                c.execute("UPDATE tasks SET state='cancelled' WHERE id GLOB ?", ("empty:*:" + order,))
            self.audit(order, state)

    def record_delivery(self, order):
        with self.tx() as c:
            r = c.execute("SELECT * FROM reservations WHERE order_id=?", (order,)).fetchone()
            if not r or r["state"] not in ("reserved", "sending", "error", "unknown"):
                return False
            if self.order_blocked(order):
                raise InputError("Заказ закрыт или оспаривается. Сверьте резерв вручную.")
            w = c.execute(
                "SELECT warehouse FROM stock WHERE order_id=? AND state='reserved'", (order,)
            ).fetchone()
            n = c.execute(
                "UPDATE stock SET state='delivered' WHERE order_id=? AND state='reserved'", (order,)
            ).rowcount
            if n != r["qty"]:
                raise InputError("Не совпало количество товаров в резерве.")
            c.execute("UPDATE reservations SET state='delivered' WHERE order_id=?", (order,))
            now = int(time.time())
            c.execute("INSERT OR IGNORE INTO stats VALUES(?,?,?)", ("delivery", order, now))
            self.audit(order, "delivered")
            self.put_event("delivered:" + order, "delivered", {"order_id": order})
            c.execute("UPDATE tasks SET state='cancelled' WHERE id=?", ("reserve:" + order,))
            ws = self.get_warehouse(w[0])
            self.queue(
                "issued:" + order,
                "delivery",
                now,
                f"📦 Ручная выдача подтверждена\nЗаказ #{order} · лот #{r['lot']}\n"
                f"Склад №{w[0]} · выдано {n} шт. · остаток {ws['available']} шт.",
            )
            return True

    def get_reserved_codes(self, order):
        with self.tx() as c:
            if self.order_blocked(order):
                raise InputError("Заказ закрыт или оспаривается.")
            return [
                self.cipher.decrypt(r[0]).decode()
                for r in c.execute(
                    """
                SELECT secret FROM stock s JOIN reservations r ON s.order_id=r.order_id
                WHERE s.order_id=? AND s.state='reserved' AND r.state='reserved' ORDER BY s.id
            """,
                    (order,),
                )
            ]
