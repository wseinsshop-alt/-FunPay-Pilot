import json
import time
from datetime import datetime, timedelta

from .catalog import PLUGINS
from .store import MSK
from .validation import date_value, format_minor


def review_group(stars):
    if type(stars) is not int or not 1 <= stars <= 5:
        raise ValueError("Оценка 1–5")
    return "positive" if stars >= 4 else "neutral" if stars == 3 else "negative"


def in_window(now, start, end, days):
    t = now.strftime("%H:%M")
    day = now.weekday()
    if start == end:
        return False
    if start < end:
        return day in days and start <= t < end
    return (day in days and t >= start) or ((day - 1) % 7 in days and t < end)


def next_end(local, schedule):
    """Manual override lasts until the next end of an actual selected interval."""
    hour, minute = map(int, schedule["end"].split(":"))
    overnight = schedule["start"] > schedule["end"]
    for delta in range(-1, 8):
        start = local + timedelta(days=delta)
        if start.weekday() in schedule["days"]:
            finish = (start + timedelta(days=int(overnight))).replace(
                hour=hour, minute=minute, second=0, microsecond=0
            )
            if finish > local:
                return int(finish.timestamp())
    raise ValueError("Нет дней расписания.")


def notice_kind(plugin):
    if plugin.startswith("notice:"):
        return plugin[7:]
    return "available" if plugin == "payout" else "plugins"


class Engine:
    """Single local scheduler. No marketplace requests or financial operations."""

    def __init__(self, store):
        self.s = store

    def _sleep(self, active, now):
        if self.s.get("sleep", False) == active:
            return
        self.s.set("sleep", active)
        seq = self.s.get("sleep_seq", 0) + 1
        self.s.set("sleep_seq", seq)
        text = "🌙 Локальные напоминания приостановлены." if active else "☀️ Спящий режим завершён."
        self.s.queue(f"sleep:{seq}", "sleep", now, text + " Лоты на сайте не изменены.")

    def manual_sleep(self, active, now=None):
        now = int(time.time() if now is None else now)
        with self.s.tx():
            schedule = self.s.get("sleep_schedule")
            until = (
                next_end(datetime.fromtimestamp(now, MSK), schedule)
                if schedule and schedule.get("enabled", True)
                else None
            )
            self.s.set("sleep_override", until)
            self._sleep(active, now)

    def set_schedule(self, schedule, now=None):
        now = int(time.time() if now is None else now)
        with self.s.tx():
            self.s.set("sleep_schedule", schedule)
            self.s.set("sleep_override", None)
            self._schedule(now)

    def _schedule(self, now):
        schedule = self.s.get("sleep_schedule")
        if not schedule or (self.s.get("sleep_override") or 0) > now:
            return
        if not schedule.get("enabled", True):
            if self.s.get("sleep_scheduled"):
                self._sleep(False, now)
                self.s.set("sleep_scheduled", False)
            return
        active = in_window(
            datetime.fromtimestamp(now, MSK), schedule["start"], schedule["end"], schedule["days"]
        )
        if self.s.get("sleep_scheduled") != active:
            self.s.set("sleep_scheduled", active)
        self._sleep(active, now)

    def _slot(self, c, p):
        section = p["section"]
        slots = self.s.get("raise_sections", {})
        if len(slots) >= 250 and section not in slots:
            raise ValueError("Слишком много разделов.")
        active = p.get("active", True) and p.get("supported", True)
        due = int(date_value(p["available_at"]).timestamp()) if active else None
        slot = {"active": active, "due": due, "lot": p.get("lot")}
        previous = slots.get(section)
        if previous == slot:
            return
        if previous:
            c.execute(
                "UPDATE tasks SET state='cancelled' WHERE state='pending' AND id=?",
                (f"raise:{section}:{previous['due']}",),
            )
        slots[section] = slot
        self.s.set("raise_sections", slots)

    def _raise(self, c, now):
        if not self.s.enabled("raise") or self.s.get("sleep", False):
            return
        slots = self.s.get("raise_sections", {})
        for name, slot in slots.items():
            if not slot["active"] or slot["due"] > now:
                continue
            item = f"raise:{name}:{slot['due']}"
            if (
                slot.get("lot")
                and not c.execute(
                    """SELECT 1 FROM bindings b JOIN stock s
                    ON s.warehouse=b.warehouse WHERE b.lot=? AND s.state='available'""",
                    (slot["lot"],),
                ).fetchone()
            ):
                c.execute("UPDATE tasks SET state='paused' WHERE id=? AND state='pending'", (item,))
                continue
            c.execute(
                "UPDATE tasks SET state='pending' WHERE id=? AND state IN ('paused','cancelled')", (item,)
            )
            self.s.queue(
                item,
                "raise",
                now,
                f"🚀 Раздел {name}. Проверьте доступность поднятия вручную. Бот лоты не менял.",
            )
        # Honor a pre-0.5 manual timer only when no per-section dates have been given.
        interval = self.s.get("raise_interval")
        if not slots and interval:
            due = self.s.get("raise_due")
            if not due:
                self.s.set("raise_due", now + interval * 60)
            elif now >= due:
                self.s.queue(
                    f"raise:{due}",
                    "raise",
                    now,
                    "🚀 Сработал локальный таймер. Проверьте доступность поднятия вручную.",
                )
                self.s.set("raise_due", now + interval * 60)

    def _review(self, c, eid, p, now):
        review = p.get("review_id", eid)
        item = "review:" + review
        if p.get("answered"):
            c.execute("UPDATE tasks SET state='cancelled' WHERE id=?", (item,))
            self.s.set("answered:" + review, True)
            return
        if not self.s.enabled("review") or self.s.get("answered:" + review):
            return
        text = self.s.get("review:" + review_group(p["stars"]))
        if text and self.s.queue(
            item, "review", now, "⭐ Черновик ответа на отзыв (не опубликован)\n" + text
        ):
            c.execute("INSERT OR IGNORE INTO stats VALUES(?,?,?)", ("review", item, now))

    def _delivered(self, c, order, created):
        if self.s.order_blocked(order):
            return
        for plugin in ("reminder", "support"):
            minutes = self.s.get(plugin + "_interval")
            if not self.s.enabled(plugin) or not minutes:
                continue
            if plugin == "support":
                if c.execute("SELECT 1 FROM tickets WHERE order_id=?", (order,)).fetchone():
                    continue
                message = (
                    f"Здравствуйте! Прошу проверить заказ #{order}. "
                    "Товар отмечен как выданный, но подтверждение ещё не поступило. "
                    "Пожалуйста, проверьте выполнение заказа и подтвердите его, если условия выполнены."
                )
            else:
                template = self.s.get("reminder_template")
                if not template:
                    continue
                # Buyer messages are not admin notifications. Keep the task for a
                # supported buyer-message transport; never misreport a delivery.
                message = template
            self.s.queue(plugin + ":" + order, plugin, created + minutes * 60, message)

    def _balance(self, eid, p, now):
        amount = p["amount_minor"]
        currency = p["currency"]
        self.s.set("available:" + currency, {"minor": amount, "at": now})
        self.check_threshold(eid, currency, now)

    def check_threshold(self, eid, currency, now=None):
        now = int(time.time() if now is None else now)
        with self.s.tx():
            threshold = self.s.get("payout_threshold")
            if not threshold or currency != threshold["currency"] or not self.s.enabled("payout"):
                return
            data = self.s.get("available:" + currency)
            if not data:
                return
            amount = data["minor"]
            above = amount >= threshold["minor"]
            flag = "payout_above:" + currency
            if above and not self.s.get(flag, False):
                method = self.s.get("payout_method") if self.s.demo else None
                text = (
                    "💸 Средства доступны к выводу · локальные сведения\n"
                    f"Доступно {format_minor(amount, currency)} · порог {format_minor(threshold['minor'], currency)}\n"
                    + (f"Демо · {method}\n" if method else "")
                    + "Перевод не выполнен. Данные требуют проверки в официальном кабинете."
                )
                self.s.queue("payout:" + eid, "payout", now, text)
            self.s.set(flag, above)

    def _event(self, c, r, now):
        p = json.loads(r["payload"])
        eid, kind = r["id"], r["kind"]
        order = p.get("order_id")
        if kind == "review":
            self._review(c, eid, p, now)
        elif kind == "raise_slot":
            self._slot(c, p)
        elif kind == "paid_order" and self.s.enabled("delivery") and not self.s.order_blocked(order):
            if not c.execute("SELECT 1 FROM reservations WHERE order_id=?", (order,)).fetchone():
                self.s.queue(
                    "delivery:" + order,
                    "delivery",
                    now,
                    f"📦 Заказ #{order}. Сверьте оплату, лот и количество перед ручным резервом.",
                )
        elif kind == "delivered":
            self._delivered(c, order, r["created"])
        elif kind in ("confirmed", "cancelled", "disputed"):
            labels = {
                "confirmed": "Завершение заказа",
                "cancelled": "Отмена заказа",
                "disputed": "Открытие спора",
            }
            self.s.queue(
                f"order:{kind}:{order}",
                "notice:" + kind,
                now,
                f"{labels[kind]} #{order} · локальная отметка.",
            )
        elif kind == "balance":
            self._balance(eid, p, now)

    def _drafts(self, c, now):
        if not self.s.enabled("support") or self.s.get("sleep", False):
            return
        # Replace legacy draft text only for unsent support notifications.
        pending = c.execute(
            """SELECT id FROM tasks WHERE plugin='support' AND state='pending' AND due<=?
               AND (message LIKE '🎫 Черновик%' OR message LIKE '🎫 Требуется внимание администратора%')
               AND NOT EXISTS(SELECT 1 FROM notices WHERE task=tasks.id)""",
            (now,),
        ).fetchall()
        for row in pending:
            order = row[0].removeprefix("support:")
            c.execute(
                "UPDATE tasks SET message=? WHERE id=?",
                (
                    f"Здравствуйте! Прошу проверить заказ #{order}. "
                    "Товар отмечен как выданный, но подтверждение ещё не поступило. "
                    "Пожалуйста, проверьте выполнение заказа и подтвердите его, если условия выполнены.",
                    row[0],
                ),
            )
        rows = c.execute(
            """SELECT t.id FROM tasks t LEFT JOIN tickets k ON k.order_id=substr(t.id,9)
                         WHERE t.plugin='support' AND t.state='pending' AND t.due<=? AND k.order_id IS NULL
                         ORDER BY t.due LIMIT 100""",
            (now,),
        ).fetchall()
        for row in rows:
            order = row[0].removeprefix("support:")
            if self.s.order_blocked(order):
                c.execute("UPDATE tasks SET state='cancelled' WHERE id=?", (row[0],))
                continue
            c.execute("INSERT INTO tickets VALUES(?,NULL,'draft',?,?)", (order, now, now))
            c.execute("INSERT OR IGNORE INTO stats VALUES(?,?,?)", ("support", row[0], now))

    def tick(self, now=None):
        now = int(time.time() if now is None else now)
        with self.s.tx() as c:
            self._schedule(now)
            rows = c.execute(
                "SELECT * FROM events WHERE processed=0 ORDER BY created,rowid LIMIT 200"
            ).fetchall()
            for row in rows:
                try:
                    self._event(c, row, now)
                except (KeyError, ValueError, TypeError):
                    self.s.queue(
                        "invalid:" + row["id"],
                        "notice:system",
                        now,
                        "⚠️ Локальное событие пропущено из-за неверного формата.",
                    )
                c.execute("UPDATE events SET processed=1 WHERE id=?", (row["id"],))
            self._raise(c, now)
            self._drafts(c, now)

    def due(self, admin, now=None):
        now = int(time.time() if now is None else now)
        with self.s.tx() as c:
            paused = self.s.get("sleep", False)
            active = [
                p for p in PLUGINS
                if p not in {"reminder", "support"} and self.s.enabled(p)
                and (not paused or p in ("delivery", "payout"))
            ]
            active.append("sleep")
            params = ",".join("?" for _ in active)
            rows = c.execute(
                f"""SELECT t.* FROM tasks t LEFT JOIN notices n ON n.task=t.id AND n.admin=?
                WHERE n.task IS NULL AND t.state='pending' AND t.due<=?
                AND (t.plugin IN ({params}) OR t.plugin LIKE 'notice:%')
                ORDER BY t.due,t.rowid LIMIT 20""",
                (admin, now, *active),
            ).fetchall()
            return [dict(r) for r in rows]

    def ack(self, admin, task, *, sent=True, now=None):
        now = int(time.time() if now is None else now)
        with self.s.tx() as c:
            if c.execute("INSERT OR IGNORE INTO notices VALUES(?,?)", (task, admin)).rowcount and sent:
                c.execute(
                    """INSERT OR IGNORE INTO stats SELECT plugin,id,? FROM tasks
                           WHERE id=? AND plugin IN ('raise','reminder','payout')""",
                    (now, task),
                )
                c.execute("INSERT OR IGNORE INTO stats VALUES('notices',?,?)", (f"{admin}:{task}", now))
