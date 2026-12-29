"""Private Telegram UI. Marketplace actions are never simulated as successes."""

import asyncio
import json
import logging
import os
import sqlite3
import tempfile
import time

from . import __version__, adapter, branding, updater
from . import views as v
from .catalog import NOTICES, PLUGINS, available_methods, missing
from .dialogs import Dialogs
from .errors import InputError
from .release import ReleaseError
from .telegram import TelegramError
from .views import BACK as BACK
from .views import MENU as MENU
from .views import SETTINGS as SETTINGS
from .views import display_time as display_time
from .views import render
from .workflows import Engine, notice_kind

LOG = logging.getLogger("pilot")


def buttons(rows):
    return {item[0] if isinstance(item, tuple) else item for row in rows for item in row}


class Bot(Dialogs):
    def __init__(self, store, api, admins):
        self.s = store
        self.api = api
        self.admins = set(admins)
        self.engine = Engine(store)
        self.pages = {}
        self.pending = {}
        self.messages = {}
        self.last_input = {}
        self.last_view = {}
        self.generation = {}
        self.selected = {}
        self.index = {}
        self.return_to = {}
        self.targets = {}
        self.errors = {}
        self.retry_fields = {}
        self.key_changed = asyncio.Event()
        self.lock = asyncio.Lock()

    def move(self, uid, page, *, selected=None):
        self.pages[uid] = page
        self.index[uid] = 0
        self.selected[uid] = selected
        if page != "branding":
            self.retry_fields.pop(uid, None)
        if page != "update":
            self.targets.pop(uid, None)
            self.errors.pop(uid, None)

    def view(self, uid):
        if uid in self.pending:
            p = self.pending[uid]
            return p.text, p.rows
        return render(
            self.s,
            self.pages.get(uid, "home"),
            uid,
            index=self.index.get(uid, 0),
            selected=self.selected.get(uid),
            target=self.targets.get(uid),
            check_error=self.errors.get(uid, ""),
            retry=bool(self.retry_fields.get(uid)),
        )

    async def delete(self, uid, mid):
        if not mid:
            return False
        try:
            return await self.api.call("deleteMessage", chat_id=uid, message_id=mid) is True
        except TelegramError:
            return False

    async def delete_quick(self, uid, mid):
        """Non-secret cleanup must not hold menu navigation for a slow API request."""
        try:
            return await asyncio.wait_for(self.delete(uid, mid), timeout=2)
        except TimeoutError:
            return False

    async def show(self, uid, note=""):
        if uid not in self.admins:
            return
        try:
            text, rows = self.view(uid)
        except ValueError:
            self.move(uid, "home")
            text, rows = self.view(uid)
            note = "Данные изменились. Открыто главное меню."
        if note:
            text = v.esc(note, 650) + "\n\n" + text
        old = self.messages.get(uid)
        page = self.pages.get(uid, "home")
        current = (page, self.pending[uid].kind if uid in self.pending else None, rows)
        updated = False
        if old and self.last_view.get(uid) == current:
            try:
                result = await self.api.call(
                    "editMessageText",
                    chat_id=uid,
                    message_id=old,
                    text=text,
                    parse_mode="HTML",
                    link_preview_options={"is_disabled": True},
                )
                updated = bool(result)
            except TelegramError as exc:
                if exc.unchanged:
                    updated = True
                elif exc.code != 400:
                    raise
        if not updated:
            # Delivery before deletion leaves a usable menu on transport failure.
            msg = await self.api.send(uid, text, rows)
            if not isinstance(msg, dict) or type(msg.get("message_id")) is not int:
                raise TelegramError("Telegram не вернул ID меню.")
            self.messages[uid] = msg["message_id"]
            if old and old != msg["message_id"]:
                await self.delete_quick(uid, old)
        self.last_view[uid] = current
        self.generation[uid] = self.s.get("generation", 0)
        self.s.save_session(uid, self.messages[uid], page, self.last_input.get(uid, 0))

    def _resume(self, uid):
        session = self.s.session(uid)
        page = session["page"]
        # Never resume a confirmation, uploaded file, object selection or candidate credential.
        if page not in v.PARENT or page in ("select", "reserve", "ticket", "method", "warehouse"):
            page = v.PARENT.get(page, "home")
        self.move(uid, page)
        self.messages[uid] = session["message"]
        self.last_input[uid] = session["last_input"] or 0
        self.generation[uid] = self.s.get("generation", 0)

    async def handle(self, update):
        m = update.get("message") or {}
        uid = (m.get("from") or {}).get("id")
        chat = m.get("chat") or {}
        if (
            type(uid) is not int
            or uid not in self.admins
            or chat.get("type") != "private"
            or chat.get("id") != uid
            or m["from"].get("is_bot")
            or m.get("sender_chat")
        ):
            return
        async with self.lock:
            if uid not in self.pages:
                self._resume(uid)
            mid = m.get("message_id")
            if mid is not None and (type(mid) is not int or mid <= self.last_input[uid]):
                return
            t = m.get("text") or ""
            document = m.get("document")
            if (not t and not document) or not isinstance(t, str):
                return
            if mid:
                self.last_input[uid] = mid
            prompt = self.pending.get(uid)
            sensitive = prompt and prompt.kind in {"gold_key", "file"}
            deleted = True
            cleanup = None
            if sensitive:
                if not (document and prompt.kind == "file"):
                    # Never process a credential before its deletion is acknowledged.
                    deleted = await self.delete(uid, mid)
            elif mid:
                # Ordinary input can be deleted in parallel with rendering the next screen.
                cleanup = asyncio.create_task(self.delete_quick(uid, mid))
            try:
                if t == "/start":
                    self.pending.pop(uid, None)
                    self.return_to.pop(uid, None)
                    self.move(uid, "home")
                    await self.show(uid)
                    return
                if self.s.get("generation", 0) != self.generation[uid]:
                    self.pending.pop(uid, None)
                    self.move(uid, "home")
                    await self.show(uid, "Аккаунт или настройки изменились. Откройте раздел заново.")
                    return
                if t in (BACK, v.CANCEL, "/cancel"):
                    if self.pending.pop(uid, None) is None:
                        page = self.pages[uid]
                        parent = self.return_to.pop(uid, None) if page == "gold" else None
                        self.move(uid, parent or v.PARENT.get(page, "home"))
                    elif self.pages[uid] == "select":
                        self.move(uid, "bindings")
                    await self.show(uid)
                    return
                if prompt and prompt.kind == "gold_key" and not deleted:
                    self.pending.pop(uid, None)
                    await self.show(uid, "Ввод отменён. Ключ не проверялся и не сохранён.")
                    return
                if prompt:
                    await self.input(uid, prompt, t, document)
                    return
                _, rows = self.view(uid)
                last = self.last_view.get(uid)
                if t not in buttons(rows) or (last and t not in buttons(last[2])):
                    await self.show(uid, "Используйте кнопки текущего меню.")
                    return
                await self.action(uid, t)
            except (ValueError, sqlite3.Error, OSError, KeyError) as exc:
                keep = uid in self.pending and self.pending[uid].kind not in {"confirm", "remove_word"}
                if not keep:
                    self.pending.pop(uid, None)
                reason = (
                    str(exc)
                    if isinstance(exc, InputError)
                    else "Проверьте ввод и текущее состояние данных. Действие не подтверждено."
                )
                await self.show(uid, "⚠️ " + reason)
            finally:
                if cleanup is not None:
                    await cleanup
                if document and prompt and prompt.kind == "file":
                    deleted = await self.delete(uid, mid)
                if sensitive and mid and not deleted:
                    await self.api.send(
                        uid,
                        "⚠️ Не удалось удалить сообщение. Удалите его вручную. Исчезновение копий не гарантируется.",
                    )

    async def action(self, uid, t):
        s = self.s
        page = self.pages[uid]
        note = ""
        if t in (v.UPDATE, v.CHECK):
            self.move(uid, "update")
            self.targets.pop(uid, None)
            self.errors.pop(uid, None)
            if s.demo:
                self.errors[uid] = "Демо без сети. Служба не запускается."
            else:
                try:
                    self.targets[uid] = await asyncio.to_thread(updater.latest_release)
                except (OSError, ValueError, ReleaseError):
                    self.errors[uid] = "Не удалось проверить актуальный main. Повторите позже."
        elif t in (v.APPLY, v.RETRY) and page == "branding":
            await self.brand(uid, t == v.RETRY)
            return
        elif t in v.PAGES:
            if t == v.GOLD:
                self.return_to[uid] = page
            self.move(uid, v.PAGES[t])
        elif t in (v.ON, v.OFF) and page in PLUGINS:
            with s.tx():
                if s.enabled(page) == (t == v.ON):
                    note = "Настройка уже изменена."
                elif t == v.ON and (reason := missing(s, page)):
                    note = "⚠️ " + reason
                else:
                    s.toggle(page)
                    if page == "payout" and t == v.ON:
                        self.engine.check_threshold(
                            "enable:" + str(time.time_ns()), s.get("payout_threshold")["currency"]
                        )
        elif t in NOTICES.values():
            kind = next(key for key, label in NOTICES.items() if label == t)
            with s.tx():
                s.set_notice(uid, kind, not s.notice(uid, kind))
        elif t in ("🔔 Включить всё", "🔕 Выключить всё"):
            with s.tx():
                for kind in NOTICES:
                    s.set_notice(uid, kind, t == "🔔 Включить всё")
        elif t == v.SLEEP_OFF:
            self.engine.manual_sleep(False)
        elif t in ("🟢 Включить расписание", "🔴 Выключить расписание"):
            schedule = s.get("sleep_schedule")
            self.engine.set_schedule({**schedule, "enabled": t.startswith("🟢")})
        elif t in (v.PREVIOUS, v.NEXT):
            self.index[uid] = max(0, self.index.get(uid, 0) + (1 if t == v.NEXT else -1))
        elif page == "methods" and t in available_methods(s):
            self.move(uid, "method", selected=t)
        elif t == "⭐ Сделать основным" and self.selected[uid] in available_methods(s):
            with s.tx():
                method = self.selected[uid]
                s.set("payout_method", method)
                s.set("saved_methods", sorted({*s.get("saved_methods", []), method}))
            self.move(uid, "methods")
        elif await self.begin(uid, t):
            return
        elif page in ("warehouses", "select", "tickets", "reserves"):
            item = next((x for x in v.page_items(s, page) if v.item_button(page, x) == t), None)
            if not item:
                raise ValueError("Устаревший выбор.")
            if page == "select":
                operation = self.selected[uid]
                if operation["mode"] == "add":
                    await self.prompt(
                        uid, "new_lot", "Введите числовой ID своего лота.", data={"w": item["id"]}
                    )
                else:
                    await self.confirm(
                        uid,
                        "bind",
                        f"Перенести лот #{operation['lot']} на склад №{item['id']}? "
                        "Старые резервы не изменятся.",
                        w=item["id"],
                        **operation,
                    )
                return
            self.move(
                uid,
                {"warehouses": "warehouse", "tickets": "ticket", "reserves": "reserve"}[page],
                selected=item.get("order_id", item.get("id")),
            )
        else:
            note = "Эта кнопка устарела. Меню обновлено."
        await self.show(uid, note)

    async def brand(self, uid, retry):
        live = self.s.get("funpay_live", {})
        username = live.get("snapshot", {}).get("account")
        if not adapter.active(live) or not username:
            await self.show(uid)
            return
        if self.s.demo:
            await self.show(uid, "Демо. Профиль Telegram не изменён.")
            return
        failed = self.retry_fields.get(uid) if retry else None
        report = await branding.apply(self.api, self.s, username, failed)
        self.retry_fields[uid] = [k for k, error in report.items() if error]
        detail = "\n".join(
            f"{branding.FIELDS[k]} — {error or 'установлено'}" for k, error in report.items()
        )
        if self.retry_fields[uid]:
            await self.show(uid, "⚠️ Оформление применено не полностью.\n" + detail)
        else:
            self.move(uid, "settings")
            await self.show(uid, "✅ Изменения подтверждены Telegram.\n" + detail)

    def _ready(self, username):
        directory = self.s.path.parent
        with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as out:
            json.dump(
                {
                    "pid": os.getpid(),
                    "version": __version__,
                    "commit": updater.COMMIT,
                    "username": username,
                    "time": int(time.time()),
                },
                out,
            )
        os.replace(out.name, directory / "ready.json")

    async def run(self, stop):
        with self.s.tx() as c:
            # An interrupted external request might already have succeeded.
            c.execute("UPDATE tasks SET state='unknown' WHERE state='sending' AND plugin IN ('reminder','support')")
            live = self.s.get("funpay_live", {})
            if live.get("connected"):
                self.s.set(
                    "funpay_live",
                    {**live, "connected": False, "reason": "Проверяем подключение после запуска."},
                )
        info = await self.api.verify()
        bot_id = self.s.get("last_telegram_bot")
        if bot_id and bot_id != info["id"]:
            raise InputError("Конфигурация относится к другому Telegram-боту.")
        self.s.set("last_telegram_bot", info["id"])
        # Probe without increasing the offset. No update is consumed before readiness/rollback.
        probe = await self.api.call("getUpdates", timeout=1, limit=1, allowed_updates=["message"])
        if not isinstance(probe, list):
            raise TelegramError("Ответ polling не подтверждён.")
        self._ready(info["username"])
        LOG.info("Telegram подключён: @%s", info["username"])
        while (self.s.path.parent / "maintenance.lock").exists() and not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=0.25)
            except TimeoutError:
                pass
        if stop.is_set():
            return
        offset = self.s.get("telegram_offset")
        watch = asyncio.create_task(adapter.monitor(self.s, self.api, self.admins, stop, self.key_changed))
        notifications = asyncio.create_task(self._notification_loop(stop))
        try:
            await self._poll(stop, offset, watch, notifications)
        finally:
            watch.cancel()
            notifications.cancel()
            await asyncio.gather(watch, notifications, return_exceptions=True)

    def update_notice(self):
        report = updater.result()
        if not report or report.get("state") == "running" or not report.get("id"):
            return
        with self.s.tx():
            if self.s.get("update_notice") == report["id"]:
                return
            self.s.queue("update:" + report["id"], "notice:updates", time.time(), "🔄 " + updater.status())
            self.s.set("update_notice", report["id"])

    async def notify(self, stop):
        generation = self.s.get("generation", 0)
        for uid in sorted(self.admins):
            for job in self.engine.due(uid)[:5]:
                if stop.is_set() or self.s.get("generation", 0) != generation:
                    return
                if job["plugin"] == "support" and self.s.order_blocked(job["id"].removeprefix("support:")):
                    continue
                kind = notice_kind(job["plugin"])
                enabled = self.s.notice(uid, kind)
                if enabled:
                    try:
                        await self.api.send(uid, job["message"])
                    except TelegramError as exc:
                        if exc.code == 403:
                            self.engine.ack(uid, job["id"], sent=False)
                            break
                        raise
                if self.s.get("generation", 0) != generation:
                    return
                self.engine.ack(uid, job["id"], sent=enabled)

    async def _notification_loop(self, stop):
        """Notifications and scheduled work cannot delay reception of menu buttons."""
        delay = 5
        while not stop.is_set():
            try:
                self.update_notice()
                self.engine.tick()
                await self.notify(stop)
                delay = 5
            except (TelegramError, ValueError, sqlite3.Error, OSError) as exc:
                if isinstance(exc, TelegramError) and exc.code in (401, 409):
                    raise InputError("Проверьте токен Telegram и второй экземпляр бота.") from None
                LOG.warning("Временная ошибка отправки уведомлений. Подробности скрыты.")
                delay = max(min(60, delay * 2), getattr(exc, "retry_after", 0))
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
            except TimeoutError:
                pass

    async def _poll(self, stop, offset, watch=None, notifications=None):
        delay = 1
        while not stop.is_set():
            if watch and watch.done():
                raise RuntimeError("Остановился монитор аккаунта.")
            if notifications and notifications.done():
                notifications.result()
                raise RuntimeError("Остановился планировщик уведомлений.")
            try:
                for uid, prompt in list(self.pending.items()):
                    if not prompt.valid(uid, self.s):
                        await self.finish(uid, "Время ввода истекло или настройки изменились.", "home")
                params = {"timeout": 15, "allowed_updates": ["message"], "limit": 25}
                if offset is not None:
                    params["offset"] = offset
                updates = await self.api.call("getUpdates", **params)
                if not isinstance(updates, list):
                    raise TelegramError("Неверный ответ Telegram.")
                for update in updates:
                    if stop.is_set():
                        return
                    if type(update.get("update_id")) is not int:
                        continue
                    if offset is not None and update["update_id"] < offset:
                        continue
                    try:
                        await self.handle(update)
                    finally:
                        offset = update["update_id"] + 1
                        self.s.set("telegram_offset", offset)
                delay = 1
            except (TelegramError, ValueError, sqlite3.Error, OSError) as exc:
                if isinstance(exc, TelegramError) and (exc.code in (401, 409) or "409" in str(exc)):
                    raise InputError("Проверьте токен, webhook и второй экземпляр бота.") from None
                LOG.warning("Временная ошибка обработки. Подробности скрыты.")
                delay = max(min(60, delay * 2), getattr(exc, "retry_after", 0))
                try:
                    await asyncio.wait_for(stop.wait(), timeout=delay)
                except TimeoutError:
                    pass
