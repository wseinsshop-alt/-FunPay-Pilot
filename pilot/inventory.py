"""Local stock. An exposed unit is never made available again."""

import hashlib
import hmac
import re
import time
import unicodedata

from .errors import InputError
from .telegram import MAX_TXT


def valid_lot(lot):
    return isinstance(lot, str) and bool(re.fullmatch(r"[1-9][0-9]{0,18}", lot))


def valid_order(oid):
    return isinstance(oid, str) and bool(re.fullmatch(r"[A-Za-z0-9]{1,32}", oid))


def clean_name(name):
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 48 or not name.isprintable():
        raise InputError("Название склада должно содержать 1–48 печатных символов.")
    return name.strip()


def codes(raw):
    if not isinstance(raw, bytes) or len(raw) > MAX_TXT:
        raise InputError("Нужен TXT не больше 1 МБ.")
    try:
        lines = raw.decode("utf-8-sig").replace("\r\n", "\n").split("\n")
    except UnicodeDecodeError:
        raise InputError("Сохраните файл в UTF-8.") from None
    if lines and not lines[-1]:
        lines.pop()
    if not 1 <= len(lines) <= 5000:
        raise InputError("Допустимо от 1 до 5000 строк.")
    for i, line in enumerate(lines, 1):
        if (
            not line.strip()
            or len(line) > 512
            or line.strip() != line
            or any(unicodedata.category(ch)[0] == "C" for ch in line)
            or re.search(
                r"(?i)(?:password|пароль|login|логин|golden_key|token)\s*[:=]|[\w.+-]+@[\w.-]+[:;|]", line
            )
        ):
            raise InputError(
                f"Строка {i} не подходит. Один товар до 512 символов, без пустых строк, пробелов по краям и учётных данных."
            )
    return lines


class Inventory:
    def _binding_changed(self):
        # A previous worker must never draw from a newly bound warehouse.
        self.pset("config_epoch", self.pget("config_epoch", 0) + 1)

    def warehouse(self, name):
        with self.tx() as c:
            if self.account() == "0":
                raise InputError("Сначала подключите аккаунт FunPay.")
            return c.execute(
                "INSERT INTO depots(account,name) VALUES(?,?)", (self.account(), clean_name(name))
            ).lastrowid

    def warehouses(self):
        with self.tx(False) as c:
            return [
                dict(r)
                for r in c.execute(
                    """SELECT d.id,d.name,
                count(CASE WHEN u.state='available' THEN 1 END) available,
                count(CASE WHEN u.state='reserved' THEN 1 END) reserved,
                count(CASE WHEN u.state='delivered' THEN 1 END) delivered,
                (SELECT count(*) FROM lot_map WHERE depot=d.id) bound
                FROM depots d LEFT JOIN units u ON d.id=u.depot
                WHERE d.account=? GROUP BY d.id ORDER BY d.id""",
                    (self.account(),),
                )
            ]

    def _depot(self, c, w):
        if not c.execute("SELECT 1 FROM depots WHERE id=? AND account=?", (w, self.account())).fetchone():
            raise InputError("Склад не найден в этом аккаунте.")

    def rename(self, w, name):
        with self.tx() as c:
            self._depot(c, w)
            c.execute("UPDATE depots SET name=? WHERE id=?", (clean_name(name), w))

    def delete_warehouse(self, w):
        with self.tx() as c:
            self._depot(c, w)
            if c.execute("SELECT 1 FROM units WHERE depot=? AND state='reserved'", (w,)).fetchone():
                raise InputError("Остались неподтверждённые выдачи. Сначала сверьте их.")
            c.execute(
                "INSERT OR IGNORE INTO spent SELECT digest FROM units WHERE depot=? AND state!='available'",
                (w,),
            )
            c.execute("DELETE FROM lot_map WHERE depot=?", (w,))
            c.execute("DELETE FROM units WHERE depot=?", (w,))
            c.execute("DELETE FROM depots WHERE id=?", (w,))
            self._binding_changed()

    def import_codes(self, w, raw, *, revision=None):
        items = codes(raw)
        with self.tx() as c:
            if revision is not None and revision != self.snapshot()[0]:
                raise InputError("Аккаунт изменился.")
            self._depot(c, w)
            added = 0
            account = self.account()
            for item in items:
                data = item.encode()
                digest = hmac.new(self.key, data, hashlib.sha256).hexdigest()
                if c.execute(
                    "SELECT 1 FROM spent WHERE digest=? UNION ALL SELECT 1 FROM units WHERE digest=?",
                    (digest, digest),
                ).fetchone():
                    continue
                c.execute(
                    "INSERT INTO units(account,depot,digest,secret,state) VALUES(?,?,?,?,'available')",
                    (account, w, digest, self.cipher.encrypt(data)),
                )
                added += 1
            return added, len(items) - added

    def bind(self, lot, w):
        if not valid_lot(lot):
            raise InputError("Нужен числовой ID лота.")
        with self.tx() as c:
            self._depot(c, w)
            if not c.execute(
                "INSERT OR IGNORE INTO lot_map VALUES(?,?,?)", (self.account(), lot, w)
            ).rowcount:
                raise InputError("Лот уже привязан. Сначала отвяжите его от прежнего склада.")
            self._binding_changed()

    def unbind(self, lot, w):
        with self.tx() as c:
            if not c.execute(
                "DELETE FROM lot_map WHERE account=? AND lot=? AND depot=?", (self.account(), lot, w)
            ).rowcount:
                raise InputError("Привязка не найдена или изменилась.")
            self._binding_changed()

    def bindings(self):
        with self.tx(False) as c:
            return {
                r[0]: r[1]
                for r in c.execute(
                    "SELECT lot,depot FROM lot_map WHERE account=? ORDER BY lot", (self.account(),)
                )
            }

    def history(self, plugin, limit=10, offset=0):
        with self.tx(False) as c:
            return [
                dict(r)
                for r in c.execute(
                    """SELECT subject,state,started,updated,ref,lot,qty,seq
                FROM operations WHERE account=? AND plugin=? ORDER BY id DESC LIMIT ? OFFSET ?""",
                    (self.account(), plugin, limit, offset),
                )
            ]

    def counters(self):
        with self.tx(False) as c:
            return dict(
                c.execute(
                    """SELECT plugin,count(*) FROM operations
                WHERE account=? AND state='done' AND id>? GROUP BY plugin""",
                    (self.account(), self.pget("stats_cursor", 0)),
                )
            )

    def _reserve(self, c, order):
        """Called only inside the same transaction as the unique delivery claim."""
        account = self.account()
        if (
            not order.safe_paid
            or order.seller != account
            or not valid_lot(order.lot)
            or not order.manual_lot
            or type(order.qty) is not int
            or not 1 <= order.qty <= 100
        ):
            raise InputError("Не подтверждены оплата, лот, количество или способ выдачи.")
        units = c.execute(
            """SELECT u.id,u.secret FROM lot_map m JOIN units u ON u.depot=m.depot
            WHERE m.account=? AND m.lot=? AND u.state='available' ORDER BY u.id LIMIT ?""",
            (account, order.lot, order.qty),
        ).fetchall()
        if len(units) != order.qty:
            raise InputError("Нет привязки или недостаточно товаров на складе.")
        data = "\n".join(self.cipher.decrypt(r[1]).decode() for r in units)
        if len(data.encode("utf-16-le")) // 2 > 1400:
            raise InputError("Весь заказ не помещается в одно сообщение. Нужна ручная выдача.")
        c.executemany(
            "UPDATE units SET state='reserved',oid=? WHERE id=? AND state='available'",
            ((order.oid, r[0]) for r in units),
        )
        return data

    def settle_delivery(self, oid, delivered, *, now=None):
        """Manual resolution after checking the actual chat. Never resend or free exposed units."""
        now = int(time.time()) if now is None else now
        with self.tx() as c:
            row = c.execute(
                """SELECT id,qty FROM operations WHERE account=? AND plugin='delivery'
                             AND subject=? AND state='unknown'""",
                (self.account(), oid),
            ).fetchone()
            if not row:
                raise InputError("Нет выдачи с неизвестным результатом по этому заказу.")
            self._finish_delivery(c, oid, row["qty"], delivered, now)
            c.execute(
                "UPDATE operations SET state=?,updated=? WHERE id=?",
                ("done" if delivered else "retired", now, row["id"]),
            )

    def _finish_delivery(self, c, oid, qty, delivered, now):
        changed = c.execute(
            "UPDATE units SET state=? WHERE account=? AND oid=? AND state='reserved'",
            ("delivered" if delivered else "retired", self.account(), oid),
        ).rowcount
        if changed != qty:
            raise InputError("Число товаров не совпадает с резервом.")
        if delivered:
            c.execute(
                "UPDATE buyers_orders SET delivered=? WHERE account=? AND oid=?", (now, self.account(), oid)
            )
