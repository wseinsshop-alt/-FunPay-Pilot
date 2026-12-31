"""Short-lived administrator prompts. Never persist free text or Telegram documents."""

import asyncio
import re
import secrets
import time
from dataclasses import dataclass
from html import escape

from . import branding, lots, plugins, support, ui, update_check
from . import plugin_ui as pu
from . import settings as cfg
from .errors import InputError
from .funpay import AccessDenied, PilotError, RateLimited
from .inventory import valid_order
from .permissions import permitted
from .telegram import TelegramError


@dataclass
class Dialog:
    action: str
    prompt: str
    revision: int
    expires: float
    value: object = None
    mode: str = "confirm"


def number(value):
    if not re.fullmatch(r"[1-9]\d{0,14}", value):
        raise InputError("Введите числовой номер склада.")
    return int(value)


class Dialogs:
    async def prompt(self, uid, action, message, value=None, mode="confirm"):
        self.dialogs[uid] = Dialog(
            action, message, self.store.snapshot()[0], time.monotonic() + 180, value, mode
        )
        await self.show(uid)

    async def reconcile(self, uid, kind):
        issues = plugins.unresolved(self.store, kind)
        if not issues:
            raise InputError("Все операции уже сверены.")
        subject, expected = next(iter(issues.items()))
        if kind == "raise":
            url = f"https://funpay.com/lots/{subject}/trade"
            hint = "Проверьте время последнего поднятия. После сверки возобновится обычное расписание."
            label = "Раздел"
        elif subject == lots.SHOWCASE:
            url = "https://funpay.com/account/settings"
            hint = "Проверьте видимость предложений и установите её вручную. Pilot снимет только отметку о проверке."
            label = "Витрина"
        else:
            url = f"https://funpay.com/lots/offerEdit?offer={subject}"
            hint = "Установите нужное состояние вручную. Pilot снимет отметку о паузе и не изменит лот."
            label = "Лот"
        await self.prompt(
            uid,
            "reconcile",
            f'<a href="{url}">{label}{"" if subject == lots.SHOWCASE else " #" + subject}</a> · осталось {len(issues)}.\n{hint}\n'
            "Подтвердите только после проверки на FunPay.",
            (kind, subject, expected),
        )

    async def plugin_action(self, uid, page, text):
        s = self.store
        if page == "history" and self.history.get(uid) == "support" and text.startswith(pu.TICKET_CHECK):
            await self.check_ticket(uid, text.removeprefix(pu.TICKET_CHECK))
            return
        if text == pu.STOP_ALL:
            with s.tx():
                snap = s.snapshot()[2]
                for name in plugins.PLUGINS:
                    plugins.toggle(s, name, False, snap)
            await self.show(uid, "Все семь плагинов выключены. Настройки, склады и режим сна сохранены.")
            return
        if text == pu.CHECK:
            note = await self.refresh_account(manual=True, check=True)
            if not note:
                note = "✅ Данные обновлены. Проверка не отправляет запросов на изменение FunPay.\n\n"
                note += ui.source_report(s.snapshot()[2])
            await self.show(uid, note)
            return
        if text == pu.PREVIEW:
            oid = "DEMO123"
            if page == "review":
                previews = []
                for i in range(1, 6):
                    message = plugins.message_for(s, page, oid, i)
                    if message:
                        value = message[:230] + ("…" if len(message) > 230 else "")
                        previews.append(f"{i} ⭐ · " + escape(value))
                sample = "\n".join(previews) or "Сначала добавьте ответ для нужной оценки."
            else:
                message = plugins.message_for(s, page, oid)
                if page == "support":
                    message = support.body(oid, int(time.time()) - 86400, message)
                sample = escape(message) or "Сначала сохраните шаблон."
            await self.show(uid, "<b>Пример · без отправки</b>\n" + sample)
            return
        if text == pu.MY_LOTS:
            self.lot_parents[uid] = page, self.offsets.get(uid, 0)
            self.pages[uid] = "listed"
            self.offsets[uid] = 0
        elif text in {pu.PREVIOUS, pu.NEXT}:
            self.offsets[uid] = max(
                0, self.offsets.get(uid, 0) + (pu.PAGE_SIZE if text == pu.NEXT else -pu.PAGE_SIZE)
            )
        elif text == pu.WAREHOUSES:
            self.pages[uid] = "warehouses"
            self.offsets[uid] = 0
        elif text == pu.HISTORY:
            self.history[uid] = page
            self.pages[uid] = "history"
            self.offsets[uid] = 0
        elif text in {pu.ENABLE, pu.DISABLE}:
            if page == "warehouses":
                page = "delivery"
            if text == pu.ENABLE:
                snapshot = s.snapshot()[2]
                starter = plugins.starter_template(s, page)
                if reason := plugins.requirements(s, page, snapshot):
                    if not starter or not s.configured() or not plugins.permitted(page):
                        raise InputError(reason)
                if not self.connected:
                    revision = s.snapshot()[0]
                    note = await self.refresh_account(manual=True, check=True)
                    if revision != s.snapshot()[0]:
                        raise InputError("Аккаунт изменился. Откройте плагин заново.")
                    if note or not self.connected:
                        raise InputError(note or "Сначала нажмите «Проверить».")
                    snapshot = s.snapshot()[2]
                waiting = plugins.pause_reason(s, page, snapshot, self.connected)
                prompt = f"Включить «{plugins.PLUGINS[page][0]}»?\n{pu.DESCRIPTIONS[page]}"
                if waiting:
                    prompt += "\n\nПлагин начнёт работу после снятия паузы. " + escape(waiting)
                if starter:
                    label = "Ответ только на 5 ⭐" if page == "review" else "Напоминание покупателю"
                    prompt += f"\n\n<b>{label}</b>\n{escape(starter[1])}"
                    await self.prompt(uid, "starter", prompt, (page, starter))
                else:
                    await self.prompt(uid, "enable", prompt, page)
                return
            plugins.toggle(s, page, False, s.snapshot()[2])
            await self.show(uid, "Плагин выключен. Настройки сохранены.")
            return
        elif text in pu.STARS or text in {pu.INTERVAL, pu.LIMIT, pu.TEMPLATE, pu.THRESHOLD, pu.BALANCE_LOT}:
            if text == pu.INTERVAL:
                lo, hi = plugins.INTERVALS[page]
                field = page + "_interval"
                example = {"raise": "4ч", "reminder": "1д", "support": "2д"}[page]
                msg = f"Интервал от {lo} до {hi} минут. Введите число минут или длительность, например {example}."
            elif text == pu.LIMIT:
                field = "reminder_limit"
                msg = "Сколько всего напоминаний отправлять по одному заказу? Укажите от 1 до 3."
            elif text == pu.THRESHOLD:
                field = "payout_threshold"
                msg = "Введите сумму и валюту, например 1500 RUB. Поддерживаются RUB, USD, EUR."
            elif text == pu.BALANCE_LOT:
                field = "balance_lot"
                msg = "ID или ссылка на лот для чтения баланса. Отправьте «-», чтобы убрать лот. Покупок не будет."
            else:
                field = pu.STARS.get(text, page + "_template")
                msg = (
                    "Введите дополнение к обращению." if page == "support" else f"Введите текст для «{text}»."
                )
                msg += (
                    " До 900 символов. {order_id} заменяется номером заказа. Чтобы очистить, отправьте «-»."
                )
                if current := s.pget(field):
                    msg += "\n\n<b>Сейчас</b>\n" + escape(current)
            await self.prompt(uid, "option", msg, field, "text")
            return
        elif text in {
            pu.ADD_DEPOT,
            pu.UPLOAD,
            pu.RENAME,
            pu.DELETE,
            pu.BIND,
            pu.UNBIND,
            pu.RESOLVE,
            pu.DELIVERED,
        }:
            msg = {
                pu.ADD_DEPOT: "Введите название склада.",
                pu.UPLOAD: "Укажите номер склада для загрузки TXT.",
                pu.RENAME: "Введите номер склада и новое название через пробел.",
                pu.DELETE: "Введите номер склада для удаления.",
                pu.BIND: "Введите номер склада и ID или ссылку на свой лот, например 1 12345.",
                pu.UNBIND: "Введите номер склада и ID лота через пробел.",
                pu.RESOLVE: "Введите ID заказа из истории с пометкой «нужна сверка». Сначала проверьте отправку в чате покупателя.",
                pu.DELIVERED: "Введите ID оплаченного заказа, по которому вы полностью выдали товар вручную.",
            }[text]
            await self.prompt(uid, "edit", msg, text, "text")
            return
        else:
            raise InputError("Откройте раздел заново.")
        await self.show(uid)

    async def check_ticket(self, uid, number):
        s = self.store
        if self.refresh_lock.locked():
            raise InputError("Идёт синхронизация. Повторите после её окончания.")
        async with self.refresh_lock:
            rev, key, snap = s.read()
            if (
                not (key and self.connected and permitted("support"))
                or s.get("blocked") == rev
                or (s.pget("denied:ticket_status") or s.pget("denied:support"))
            ):
                raise InputError("Проверка обращений недоступна. Сверьте номер на сайте поддержки.")
            if self.cooldown("ticket"):
                raise InputError("Проверка недавно выполнялась. Повторите позже.")
            with s.tx(False) as db:
                row = db.execute(
                    """SELECT subject FROM operations WHERE plugin='support' AND account=? AND state='done' AND ref=?""",
                    (str(snap["id"]), number),
                ).fetchone()
            if not row:
                raise InputError("Обращение этого продавца не найдено.")
            oid = row[0]
            s.set("next:ticket", int(time.time()) + 60)
            try:
                state = await asyncio.to_thread(support.ticket_state, key, number, oid)
            except RateLimited as exc:
                self.limit(exc)
                raise InputError("Действует ограничение частоты запросов FunPay.") from None
            except AccessDenied:
                s.pset("denied:ticket_status", True)
                raise InputError(
                    "Поддержка отклонила чтение статуса. Проверьте обращение на сайте."
                ) from None
            except PilotError:
                raise InputError(
                    "Новый статус не подтверждён. Сохранены прежние сведения. Откройте ссылку на обращение."
                ) from None
            with s.tx():
                if s.snapshot()[:2] != (rev, True):
                    raise InputError("Аккаунт изменился.")
                changed = s.pget("ticket:" + oid) != state
                s.pset("ticket:" + oid, state)
                s.pset("ticket_checked:" + oid, int(time.time()))
                if changed:
                    s.enqueue(
                        [("plugins", f"Обращение №{number} по заказу #{oid} · {support.LABELS[state]}.")],
                        self.admins - {uid},
                    )
        await self.show(uid, "✅ Статус обращения подтверждён.")

    async def edit(self, uid, kind, text):
        s = self.store
        if kind == pu.ADD_DEPOT:
            w = s.warehouse(text)
            return f"Создан склад №{w}."
        if kind in (pu.DELIVERED, pu.RESOLVE):
            oid = text.strip().removeprefix("#").upper()
            if not valid_order(oid):
                raise InputError("Введите ID заказа.")
            if kind == pu.DELIVERED:
                await self.prompt(
                    uid,
                    "delivered",
                    f"Заказ #{oid} действительно выдан полностью? После отметки возможны напоминания и обращения.",
                    oid,
                )
            else:
                with s.tx(False) as c:
                    row = c.execute(
                        """SELECT 1 FROM operations WHERE plugin='delivery' AND subject=?
                                   AND account=? AND state='unknown'""",
                        (oid, s.account()),
                    ).fetchone()
                if not row:
                    raise InputError("Не найден заказ с неизвестным результатом.")
                await self.prompt(
                    uid,
                    "settle",
                    f"Заказ #{oid}. После сверки подтвердите фактическую выдачу или спишите резерв. "
                    "Товары не вернутся в продажу. Повторной отправки не будет.",
                    oid,
                    "settle",
                )
            return None
        parts = text.strip().split(maxsplit=1)
        if not parts:
            raise InputError("Укажите склад.")
        w = number(parts[0])
        entry = next((x for x in s.warehouses() if x["id"] == w), None)
        if not entry:
            raise InputError("Склад не найден.")
        if kind == pu.UPLOAD:
            await self.prompt(
                uid,
                "txt",
                f"Склад №{w}. Пришлите TXT в UTF-8 документом, до 1 МБ. "
                "Одна строка — один законный цифровой товар без учётных данных. "
                "Загружайте только товары, не требующие дополнительных услуг. Telegram может сохранить копию файла.",
                w,
                "file",
            )
            return None
        if kind == pu.DELETE:
            await self.prompt(
                uid,
                "delete_depot",
                f"Удалить склад №{w} «{escape(entry['name'])}», "
                f"его привязки и {entry['available']} оставшихся товаров?",
                entry,
            )
            return None
        if len(parts) != 2:
            raise InputError("Укажите второе значение через пробел.")
        if kind == pu.RENAME:
            s.rename(w, parts[1])
            return "Название склада изменено."
        lot = plugins.lot_number(parts[1])
        if kind == pu.BIND:
            s.bind(lot, w)
            return "Лот привязан. Перед выдачей проверяются продавец, лот, оплата и чат."
        if kind == pu.UNBIND:
            s.unbind(lot, w)
            return "Привязка удалена."
        raise InputError("Действие недоступно.")

    async def dialog_input(self, uid, m):
        d = self.dialogs[uid]
        text = m.get("text") or ""
        deleted = await self.delete(uid, m.get("message_id"))
        if text in {ui.BACK, ui.CANCEL, "/start", "/cancel"} or time.monotonic() > d.expires:
            self.dialogs.pop(uid, None)
            if text == "/start":
                self.pages[uid] = "home"
            await self.show(uid)
            return
        if self.store.snapshot()[0] != d.revision:
            self.dialogs.pop(uid, None)
            await self.show(uid, "Аккаунт изменился. Откройте раздел заново.")
            return
        try:
            if d.action == "key":
                if not deleted:
                    raise InputError("Сообщение не удалось удалить. Удалите его вручную. Ключ не обработан.")
                await self.replace_key(uid, d, text)
                return
            if d.action == "avatar" and uid == self.primary:
                try:
                    image = await self.api.download_document(m.get("document"), (".jpg", ".jpeg"))
                except TelegramError:
                    raise InputError("Загрузка JPEG не подтверждена.") from None
                if self.store.snapshot()[0] != d.revision:
                    raise InputError("Аккаунт изменился.")
                import hashlib

                note = (
                    "Контрольная сумма совпала."
                    if hashlib.sha256(image).hexdigest() == branding.AVATAR_SHA256
                    else "Файл отличается от контрольной суммы прежней сборки. Подтверждайте только если это ваш оригинал."
                )
                await self.prompt(
                    uid,
                    "save_original",
                    note + " Сохранить присланный JPEG как оригинал Pilot на сервере?",
                    image,
                )
                return
            if d.action == "txt":
                if not deleted:
                    raise InputError("Не удалось удалить документ. Удалите его вручную. Импорт отменён.")
                try:
                    data = await self.api.download_txt(m.get("document"))
                except TelegramError:
                    raise InputError("Не удалось получить документ из Telegram.") from None
                added, dups = await asyncio.to_thread(
                    self.store.import_codes, d.value, data, revision=d.revision
                )
                note = f"Добавлено товаров · {added}. Пропущено повторов · {dups}."
            elif d.mode == "text":
                if not text:
                    raise InputError("Нужно текстовое сообщение.")
                if d.action == "edit":
                    note = await self.edit(uid, d.value, text)
                    if note is None:
                        return
                elif d.action == "schedule":
                    with self.store.tx():
                        if d.value != self.sleep_settings():
                            raise InputError("Настройки сна изменились. Откройте раздел заново.")
                        self.store.set("schedule", cfg.parse_schedule(text))
                        self.store.set("sleep_override", None)
                        self.sync_sleep()
                    note = "✅ Расписание сохранено."
                elif d.action == "option":
                    plugins.configure(self.store, d.value, text)
                    note = "✅ Настройка сохранена."
                    if d.value == "balance_lot":
                        note += " Нажмите «Проверить», чтобы обновить баланс."
                elif d.action in {"factory_word", "remove_word"}:
                    if text != d.value:
                        raise InputError("Фраза не совпала. Действие отменено.")
                    note = await self.confirm(uid, d)
                else:
                    raise InputError("Действие недоступно.")
            elif d.mode == "settle" and text in {pu.DELIVERED, pu.RETIRE}:
                await self.prompt(
                    uid,
                    "settle_final",
                    f"Заказ #{d.value}. Подтвердите «{text}». Действие необратимо.",
                    (d.value, text == pu.DELIVERED),
                )
                return
            elif d.mode == "confirm" and text == ui.CONFIRM:
                if d.action in {"factory", "remove"}:
                    word = (
                        ("СБРОС" if d.action == "factory" else "УДАЛИТЬ") + " " + secrets.token_hex(2).upper()
                    )
                    await self.prompt(
                        uid,
                        d.action + "_word",
                        "<b>Последнее подтверждение</b>\n"
                        f"Для необратимого действия введите точно <b>{word}</b>.",
                        word,
                        "text",
                    )
                    return
                note = await self.confirm(uid, d)
            else:
                await self.show(uid, "Используйте кнопки подтверждения или отмены.")
                return
        except InputError as exc:
            note = escape(str(exc))
        except ValueError:
            note = "Неверный формат. Проверьте ввод и повторите."
        self.dialogs.pop(uid, None)
        await self.show(uid, note)

    async def confirm(self, uid, d):
        if d.action in {"sleep_on", "sleep_off"}:
            # Stop raises immediately. The serialized market worker observes the
            # latest intent even if another synchronization is currently in flight.
            s = self.store
            with s.tx():
                if s.snapshot()[0] != d.revision or d.value != self.sleep_settings():
                    raise InputError("Настройки сна изменились. Откройте раздел заново.")
                s.set("sleep_override", cfg.manual_override(s.get("schedule"), d.action == "sleep_on"))
                self.sync_sleep()
            return "Режим изменён."
        async with self.refresh_lock:
            s = self.store
            if s.snapshot()[0] != d.revision:
                raise InputError("Аккаунт изменился. Начните заново.")
            if d.action == "disconnect":
                warning = " Сверьте приостановленные лоты вручную." if s.pending_lots() else ""
                self.market_session = None
                s.disconnect()
                self.connected = False
                return "✅ Ключ отключён." + warning
            if d.action == "save_original" and uid == self.primary:
                branding.save_original(s, d.value)
                return "Оригинал сохранён. Нажмите «Применить»."
            if d.action == "branding":
                snap = s.snapshot()[2]
                if not self.connected or not snap.get("account"):
                    raise InputError("Сначала проверьте подключение FunPay.")
                return await branding.apply(self.api, s, snap["account"])
            if d.action == "stats":
                s.reset_stats()
                return "✅ Счётчики сброшены."
            if d.action == "factory_word":
                result = await branding.restore(self.api, s)
                self.market_session = None
                s.factory_reset()
                self.connected = False
                self.dialogs.clear()
                self.pages.clear()
                return "✅ Настройки сброшены. " + result
            if d.action == "starter":
                page, starter = d.value
                with s.tx():
                    if not self.connected or plugins.starter_template(s, page) != starter:
                        raise InputError("Настройки изменились. Откройте плагин заново.")
                    plugins.configure(s, *starter)
                    plugins.toggle(s, page, True, s.snapshot()[2])
                return "✅ Плагин включён. Шаблон можно изменить в карточке."
            if d.action == "enable":
                if not self.connected:
                    raise InputError("Сначала проверьте подключение FunPay.")
                plugins.toggle(s, d.value, True, s.snapshot()[2])
                return "Плагин включён. Статус и настройки показаны ниже."
            if d.action == "reconcile":
                plugins.acknowledge(s, *d.value)
                return "Проверка отмечена. Запросов на изменение FunPay не было."
            if d.action == "delete_depot":
                with s.tx():
                    if d.value not in s.warehouses():
                        raise InputError("Содержимое склада изменилось. Повторите проверку.")
                    s.delete_warehouse(d.value["id"])
                return "Склад удалён."
            if d.action == "settle_final":
                s.settle_delivery(*d.value)
                return "Сверка записана. Товары исключены из повторной выдачи."
            if d.action == "delivered":
                plugins.record_manual_delivery(s, d.value)
                return "Факт ручной выдачи записан."
            if d.action in {"update", "remove_word"}:
                if self.maintenance_busy():
                    raise InputError("Обслуживание уже выполняется.")
                if d.action == "update" and s.get("update") != d.value:
                    raise InputError("Результат проверки изменился. Проверьте версию ещё раз.")
                job = update_check.request("update" if d.action == "update" else "remove", d.value)
                s.set("maintenance_pending", {"id": job, "time": int(time.time())})
                return "Запрос передан службе VPS. Дождитесь проверки результата."
            raise InputError("Действие недоступно.")
