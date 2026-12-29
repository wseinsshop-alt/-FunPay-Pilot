"""Short-lived, admin-bound input and confirmation steps for the existing reply keyboard."""

import asyncio
import re
import time
from dataclasses import dataclass

from . import adapter, branding, updater
from . import views as v
from .catalog import GROUPS, METHODS, NOTICES
from .errors import InputError
from .funpay import PilotError, TemporaryError
from .inventory import clean_name, valid_id, valid_lot
from .validation import CLOCK, day_numbers, preview_template, threshold

CLEAR = "🗑 Очистить шаблон"
DAY_CHOICES = {
    "Каждый день": list(range(7)),
    "Будни": list(range(5)),
    "Выходные": [5, 6],
    "Выбрать дни": None,
}
TEMPLATES = {
    "📝 Шаблон выдачи": "delivery_template",
    "📝 Шаблон напоминания": "reminder_template",
    **{label: "review:" + key for key, label in GROUPS},
}
INTERVALS = {"🕒 Время ожидания": "support_interval", "🕒 Настроить интервал": "reminder_interval"}
BIND_ACTIONS = {
    "➕ Добавить привязку": "add",
    "✏️ Изменить привязку": "edit",
    "🗑 Удалить привязку": "delete",
}
CANCEL_ROWS = [[v.no(v.CANCEL)]]
CONFIRM_ROWS = [[v.yes(v.CONFIRM)], [v.no(v.CANCEL)]]
DAY_ROWS = [
    [v.nav("Каждый день")],
    [v.nav("Будни"), v.nav("Выходные")],
    [v.nav("Выбрать дни")],
    *CANCEL_ROWS,
]


@dataclass
class Prompt:
    actor: int
    generation: int
    expires: float
    kind: str
    text: str
    rows: list
    data: dict

    def valid(self, uid, store):
        return (
            self.actor == uid
            and self.expires > time.monotonic()
            and store.get("generation", 0) == self.generation
        )


class Dialogs:
    async def prompt(self, uid, kind, text, *, rows=None, data=None, ttl=300):
        previous = self.pending.get(uid)
        self.pending[uid] = Prompt(
            uid,
            self.s.get("generation", 0),
            previous.expires if previous else time.monotonic() + ttl,
            kind,
            text,
            rows or CANCEL_ROWS,
            data or {},
        )
        await self.show(uid)

    async def confirm(self, uid, action, text, **data):
        await self.prompt(uid, "confirm", text, rows=CONFIRM_ROWS, data={**data, "action": action}, ttl=120)

    async def finish(self, uid, message="", page=None):
        self.pending.pop(uid, None)
        if page:
            self.move(uid, page)
        await self.show(uid, message)

    async def begin(self, uid, t):
        """Begin a dialog only for an action on the current keyboard."""
        s = self.s
        selected = self.selected.get(uid)
        if t in (v.ADD, v.REPLACE):
            if not adapter.permitted():
                await self.show(
                    uid,
                    "Не отправляйте ключ. Без подтверждённого разрешения доступно только локальное меню.",
                )
            elif not adapter.chat_input_allowed():
                await self.show(
                    uid, "Ввод ключа в чате отключён. Используйте защищённую команду key на VPS."
                )
            else:
                await self.prompt(
                    uid,
                    "gold_key",
                    "<b>🔑 Проверка ключа</b>\nВведите ключ только своего аккаунта. "
                    "В чатах Telegram с ботами нет сквозного шифрования. Удаление не гарантирует исчезновение копий. "
                    "Безопаснее использовать локальный ввод на VPS.\nПрежний ключ сохранится до успешной проверки.",
                    ttl=120,
                )
        elif t == v.DISCONNECT:
            await self.confirm(
                uid, "disconnect", "Отключить ключ и остановить чтение? Склады и настройки сохранятся."
            )
        elif t == v.INSTALL:
            target = self.targets[uid]
            await self.confirm(
                uid,
                "install",
                f"Установить версию <b>{target.version}</b> из main · {target.commit[:10]}?\n"
                "Перед сменой версии служба создаст зашифрованную резервную копию.",
                target=target,
            )
        elif t == v.SLEEP_ON:
            await self.confirm(
                uid, "sleep", "Приостановить локальные напоминания? Расписание и таймеры сохранятся."
            )
        elif t == "✏️ Настроить расписание":
            await self.prompt(uid, "start", "Укажите начало сна в формате ЧЧ:ММ МСК.")
        elif t == v.RESET_STATS:
            await self.confirm(
                uid,
                "stats",
                "Сбросить локальную статистику? Данные заказов, настройки и таймеры сохранятся.",
            )
        elif t in (v.FACTORY, v.REMOVE):
            s.ensure_idle()
            action = "factory" if t == v.FACTORY else "remove"
            if action == "remove" and not s.demo and not updater.installed():
                await self.show(uid, "Служба локального удаления не установлена. Ничего не удалено.")
                return True
            consequences = (
                "Будут удалены локальные профили, ключ, товары, шаблоны, настройки и расписания. "
                "Реальные лоты останутся. "
            )
            consequences += (
                "Служба, токен и администраторы сохранятся."
                if action == "factory"
                else "Будут удалены код, службы, конфигурация, база и копии проекта. Бот остановится."
            )
            await self.confirm(
                uid,
                action,
                "<b>Подтверждение 1 из 2</b>\n"
                + consequences
                + "\nПеред продолжением сохраните нужную защищённую копию отдельно.",
            )
        elif t in TEMPLATES:
            key = TEMPLATES[t]
            hint = (
                " Обязательно {product} один раз. Дополнительно {buyer}, {order_id}, {quantity}, {lot}."
                if key == "delivery_template"
                else ""
            )
            rows = ([[v.no(CLEAR)]] if s.get(key) else []) + CANCEL_ROWS
            await self.prompt(
                uid,
                "template",
                "Введите текст до 1500 символов. Не отправляйте секреты." + hint,
                rows=rows,
                data={"key": key, "original": s.get(key)},
            )
        elif t in INTERVALS:
            await self.prompt(
                uid,
                "interval",
                "Укажите время ожидания после доставки в минутах от 1 до 10080.",
                data={"key": INTERVALS[t]},
            )
        elif t == "💰 Минимальная сумма":
            await self.prompt(
                uid,
                "threshold",
                "Укажите порог оповещения и валюту, например 500.00 RUB. "
                "Не присылайте реквизиты. Переводы не выполняются.",
            )
        elif t == "➕ Создать склад":
            await self.prompt(uid, "warehouse", "Введите название склада до 60 символов.")
        elif t == "✏️ Переименовать склад":
            await self.prompt(
                uid, "rename", "Введите новое название склада до 60 символов.", data={"w": selected}
            )
        elif t == "➕ Пополнить TXT":
            await self.ask_file(uid, {"w": selected})
        elif t == "🗑 Удалить склад":
            w = s.get_warehouse(selected)
            if w["reserved"]:
                raise InputError("Есть незавершённые резервы. Склад не удалён.")
            await self.confirm(
                uid,
                "delete_stock",
                f"Удалить склад №{selected} и {w['available']} товаров? "
                f"Будет снято привязок: {w['bound']}. История выдач сохранится.",
                warehouse=w,
            )
        elif t in BIND_ACTIONS:
            if not s.warehouses():
                raise InputError("Сначала создайте склад.")
            mode = BIND_ACTIONS[t]
            if mode == "add":
                self.move(uid, "select", selected={"mode": "add"})
                await self.show(uid)
            else:
                await self.prompt(uid, "bound_lot", "Введите ID привязанного лота.", data={"mode": mode})
        elif t == "➕ Создать резерв":
            await self.prompt(
                uid,
                "reserve",
                "Сначала самостоятельно проверьте оплату, лот и количество в заказе. "
                "Введите ID заказа, ID лота и количество через пробел. Данные покупателя не нужны.",
            )
        elif t in {"✅ Отметить выдачу", "🚫 Отменить резерв", "❓ Результат неизвестен"}:
            action = {
                "✅ Отметить выдачу": "issued",
                "🚫 Отменить резерв": "release",
                "❓ Результат неизвестен": "unknown",
            }[t]
            note = {
                "issued": "Подтвердите уже выполненную ручную выдачу. Бот товар не отправляет.",
                "release": "Товар вернётся в остаток. Подтвердите, что коды не передавались.",
                "unknown": "Товар останется в резерве до ручной сверки.",
            }[action]
            await self.confirm(uid, action, f"Заказ #{v.esc(selected)}. {note}", order=selected)
        elif t == "📝 Указать номер обращения":
            await self.prompt(
                uid, "ticket", "Введите номер уже поданного вручную обращения.", data={"order": selected}
            )
        elif t == "✅ Отметить закрытие":
            await self.confirm(
                uid,
                "close",
                "Закрыть локальную запись обращения? Статус заказа не изменится.",
                order=selected,
            )
        elif t == "🗑 Удалить способ":
            await self.confirm(
                uid,
                "method",
                "Удалить только локальное предпочтение?",
                method=selected or s.get("payout_method"),
            )
        else:
            return False
        return True

    async def ask_file(self, uid, data):
        await self.prompt(
            uid,
            "file",
            "<b>📦 Импорт TXT</b>\nПришлите один UTF-8 TXT до 1 МБ, не более 5000 строк. "
            "Только собственные разрешённые коды. Логины и пароли запрещены. "
            "В чате нет сквозного шифрования, удаление не гарантирует уничтожения копий. "
            "Безопаснее импортировать на VPS.",
            data=data,
        )

    async def input(self, uid, prompt, t, document=None):
        if uid not in self.admins or not prompt.valid(uid, self.s):
            await self.finish(uid, "Время ввода истекло или настройки изменились. Начните заново.", "home")
            return
        s = self.s
        d = prompt.data
        kind = prompt.kind
        if kind == "confirm":
            if t != v.CONFIRM:
                await self.finish(uid, "Действие отменено.")
                return
            await self.confirmed(uid, d)
            return
        if kind == "remove_word":
            if t != "УДАЛИТЬ":
                await self.finish(uid, "Отвязка отменена.")
                return
            s.ensure_idle()
            if s.demo:
                await self.finish(uid, "Демонстрация завершена. Файлы и службы не изменены.", "home")
                return
            if not updater.installed() or not updater.request_removal():
                raise InputError("Служба удаления недоступна или уже занята. Проверьте статус.")
            await self.finish(
                uid, "Запрос локального удаления передан службе. Результат проверьте на VPS.", "home"
            )
            return
        if kind == "gold_key":
            if not adapter.chat_input_allowed() or s.demo:
                await self.finish(uid, "Ввод секретов отключён.", "gold")
                return
            try:
                snap = await asyncio.to_thread(adapter.replace_key, s, t.strip(), prompt.generation)
            except TemporaryError:
                await self.show(uid, "Нет связи. Ключ не заменён. Повторите ввод позже или отмените.")
                return
            except PilotError:
                await self.show(
                    uid, "Доступ не подтверждён. Прежний ключ не изменён. Повторите ввод или отмените."
                )
                return
            self.key_changed.set()
            await self.finish(
                uid,
                "✅ Аккаунт FunPay успешно подключён!\n"
                + v.SEP
                + f"\n👤 Аккаунт: {snap['account']}\n⭐ Рейтинг: {v.rating(snap)}\n🔌 Статус: 🟢 Активен",
                "gold",
            )
            return
        if kind == "file":
            if not document:
                raise InputError("Нужен документ TXT.")
            raw = await self.api.download_txt(document)
            if not prompt.valid(uid, s):
                raise InputError("Срок загрузки истёк.")
            count, dups = s.preview_codes(raw)
            if not count:
                raise InputError("Все коды уже были загружены. Данные не изменены.")
            await self.confirm(
                uid,
                "import",
                f"Строк: {count + dups} · новых: {count} · дубликатов: {dups}.\nИмпортировать?",
                **d,
                sealed=s.cipher.encrypt(raw),
                expected=(count, dups),
            )
            return
        if document or not t:
            raise InputError("Введите текст или отмените действие.")
        if t == CLEAR and kind == "template" and d["original"]:
            await self.confirm(uid, "template", "Очистить этот шаблон?", **d, value=None)
            return
        if (
            t in v.PAGES
            or t in TEMPLATES
            or t in INTERVALS
            or t in BIND_ACTIONS
            or t in METHODS
            or t in NOTICES.values()
            or t.startswith(("📦 №", "🎫 #", "🧾 #"))
            or t
            in {
                v.ON,
                v.OFF,
                v.REMOVE,
                v.REPLACE,
                v.DISCONNECT,
                v.ADD,
                v.APPLY,
                v.INSTALL,
                v.CONFIRM,
                v.FACTORY,
                v.RESET_STATS,
                v.SLEEP_ON,
                v.SLEEP_OFF,
                v.CHECK,
                v.RETRY,
                v.PREVIOUS,
                v.NEXT,
                "➕ Создать склад",
                "✏️ Переименовать склад",
                "➕ Пополнить TXT",
                "🗑 Удалить склад",
                "➕ Создать резерв",
                "🚫 Отменить резерв",
                "✅ Отметить выдачу",
                "❓ Результат неизвестен",
                "📝 Указать номер обращения",
                "✅ Отметить закрытие",
                "💰 Минимальная сумма",
                "⭐ Сделать основным",
                "🗑 Удалить способ",
                "✏️ Настроить расписание",
                "🟢 Включить расписание",
                "🔴 Выключить расписание",
                "🔔 Включить всё",
                "🔕 Выключить всё",
                CLEAR,
                "УДАЛИТЬ",
            }
        ):
            raise InputError("Эта кнопка не относится к текущему вводу.")
        if kind == "template":
            preview = preview_template(d["key"], t)
            await self.confirm(
                uid,
                "template",
                "<b>Предпросмотр</b>\n" + v.esc(preview, 1600) + "\n\nСохранить шаблон?",
                **d,
                value=t,
            )
            return
        if kind == "interval":
            if not re.fullmatch(r"[1-9][0-9]{0,4}", t) or int(t) > 10080:
                raise InputError("Укажите от 1 до 10080 минут.")
            s.set(d["key"], int(t))
        elif kind == "threshold":
            value = threshold(t)
            with s.tx():
                if s.get("payout_threshold") != value:
                    s.set("payout_threshold", value)
                    s.set("payout_above:" + value["currency"], False)
                    self.engine.check_threshold("settings:" + str(time.time_ns()), value["currency"])
        elif kind == "warehouse":
            await self.ask_file(uid, {"name": clean_name(t)})
            return
        elif kind == "rename":
            s.rename(d["w"], t)
        elif kind in {"bound_lot", "new_lot"}:
            if not valid_lot(t):
                raise InputError("ID лота — 1–20 цифр, без начального нуля.")
            current = next((x for x in s.bindings() if x["lot"] == t), None)
            if kind == "new_lot":
                if current:
                    raise InputError("Такой лот уже привязан. Используйте изменение привязки.")
                await self.confirm(
                    uid,
                    "bind",
                    f"Привязать собственный лот #{t} к складу №{d['w']}?",
                    lot=t,
                    w=d["w"],
                    old=None,
                )
            elif not current:
                raise InputError("Такой привязки нет.")
            elif d["mode"] == "delete":
                await self.confirm(
                    uid,
                    "unbind",
                    f"Снять привязку лота #{t}? Склад и резерв сохранятся.",
                    lot=t,
                    old=current["id"],
                )
            else:
                self.pending.pop(uid, None)
                self.move(uid, "select", selected={"mode": "edit", "lot": t, "old": current["id"]})
                await self.show(uid)
            return
        elif kind == "reserve":
            parts = t.split()
            if (
                len(parts) != 3
                or not valid_id(parts[0])
                or not valid_lot(parts[1])
                or not re.fullmatch(r"[1-9][0-9]{0,2}", parts[2])
                or int(parts[2]) > 100
            ):
                raise InputError("Нужны номер заказа, ID лота и количество от 1 до 100.")
            order, lot, qty = parts
            await self.confirm(
                uid,
                "reserve",
                f"Проверена оплата заказа #{order}, лот #{lot}, {qty} шт.? "
                "Создать только локальный резерв?",
                order=order,
                lot=lot,
                qty=int(qty),
            )
            return
        elif kind == "ticket":
            if not valid_id(t):
                raise InputError("Введите ID из латинских букв, цифр, дефиса или подчёркивания.")
            await self.confirm(
                uid, "open", f"Отметить обращение #{t} открытым? Ничего не отправляется.", **d, number=t
            )
            return
        elif kind in {"start", "end", "days", "custom"}:
            await self.schedule_input(uid, kind, d, t)
            return
        else:
            raise InputError("Неизвестный шаг.")
        await self.finish(uid, "✅ Локальные настройки сохранены.")

    async def schedule_input(self, uid, kind, d, t):
        if kind in {"start", "end"} and not CLOCK.fullmatch(t):
            raise InputError("Укажите время в формате ЧЧ:ММ.")
        if kind == "start":
            await self.prompt(uid, "end", "Укажите окончание сна в формате ЧЧ:ММ МСК.", data={"start": t})
        elif kind == "end":
            if d["start"] == t:
                raise InputError("Начало и конец должны различаться.")
            await self.prompt(
                uid, "days", "В какие дни должен начинаться сон?", rows=DAY_ROWS, data={**d, "end": t}
            )
        elif kind == "days" and t not in DAY_CHOICES:
            raise InputError("Выберите вариант на клавиатуре.")
        elif kind == "days" and t == "Выбрать дни":
            await self.prompt(uid, "custom", "Дни через запятую. Понедельник — 1, воскресенье — 7.", data=d)
        else:
            days = DAY_CHOICES[t] if kind == "days" else day_numbers(t)
            self.engine.set_schedule({**d, "days": days, "enabled": True})
            await self.finish(uid, "✅ Расписание сохранено.")

    async def confirmed(self, uid, d):
        action = d["action"]
        s = self.s
        page = None
        message = "✅ Локальные настройки сохранены."
        if action in ("remove", "factory"):
            s.ensure_idle()
            await self.confirm(
                uid, action + "_final", "<b>Подтверждение 2 из 2</b>\nЭто действие необратимо. Продолжить?"
            )
            return
        if action == "remove_final":
            s.ensure_idle()
            await self.prompt(uid, "remove_word", "Для полной локальной отвязки введите слово УДАЛИТЬ.")
            return
        if action == "factory_final":
            s.ensure_idle()
            if not s.demo and updater.busy():
                raise InputError("Дождитесь окончания обслуживания.")
            warnings = (
                await branding.restore(self.api, s) if not s.demo else "Демонстрационная база сброшена."
            )
            if not self.pending[uid].valid(uid, s):
                raise InputError("Настройки изменились. Проверьте оформление.")
            s.factory_reset()
            self.key_changed.set()
            self.pending.clear()
            self.retry_fields.clear()
            self.targets.clear()
            message = "Заводской сброс выполнен. " + warnings
            if not s.demo:
                try:
                    purge = updater.installed() and updater.request_purge()
                except OSError:
                    purge = False
                message += (
                    " Очистка копий передана службе."
                    if purge
                    else "Проверьте старые резервные копии на VPS."
                )
            page = "home"
        elif action == "stats":
            s.reset_stats()
            message = "✅ Локальная статистика сброшена."
        elif action == "disconnect":
            adapter.disconnect(s)
            self.key_changed.set()
            self.retry_fields.clear()
            message = "Ключ отключён."
        elif action == "install":
            target = d["target"]
            if self.targets.get(uid) != target or not updater.installed() or s.demo:
                raise InputError("Нужна новая проверка версии и установленная служба.")
            result = updater.request_update(target)
            if result:
                s.set("update_request", result)
                self.targets.clear()
                message = "Запрос принят. Итог установки появится после ответа службы."
            else:
                message = "Запрос уже ожидает обработки."
        elif action == "sleep":
            self.engine.manual_sleep(True)
            message = "🌙 Спящий режим включён."
        elif action == "template":
            with s.tx():
                if s.get(d["key"]) != d["original"]:
                    raise InputError("Шаблон изменил другой администратор.")
                s.set(d["key"], d["value"])
        elif action == "import":
            with s.tx():
                w = d["w"] if "w" in d else s.warehouse(d["name"])
                counts = s.import_codes(w, s.cipher.decrypt(d["sealed"]))
                if counts != d["expected"]:
                    raise InputError("Остатки изменились. Повторите импорт.")
            message = f"✅ Добавлено {counts[0]} · дубликатов {counts[1]}."
        elif action == "delete_stock":
            with s.tx():
                w = d["warehouse"]
                if s.get_warehouse(w["id"]) != w:
                    raise InputError("Склад изменён. Проверьте остаток снова.")
                s.delete_warehouse(w["id"])
            page = "warehouses"
        elif action == "bind":
            s.bind(d["lot"], d["w"], expected=d["old"])
            page = "bindings"
        elif action == "unbind":
            s.unbind(d["lot"], expected=d["old"])
            page = "bindings"
        elif action == "reserve":
            if not s.reserve(d["order"], d["lot"], d["qty"]):
                raise InputError("Заказ уже зарегистрирован.")
            message = "✅ Локальный резерв создан. Покупателю ничего не отправлено."
        elif action == "issued":
            if not s.record_delivery(d["order"]):
                raise InputError("Нет незавершённого резерва.")
            message = "✅ Сохранена ручная отметка выдачи."
        elif action in ("release", "unknown"):
            s.mark_reservation(d["order"], "cancelled" if action == "release" else "unknown")
        elif action == "open":
            s.ticket(d["order"], d["number"])
        elif action == "close":
            s.ticket(d["order"])
        elif action == "method":
            with s.tx():
                if s.get("payout_method") == d["method"]:
                    s.set("payout_method", None)
                s.set("saved_methods", [m for m in s.get("saved_methods", []) if m != d["method"]])
            page = "methods"
        else:
            raise InputError("Неизвестный шаг подтверждения.")
        await self.finish(uid, message, page)
