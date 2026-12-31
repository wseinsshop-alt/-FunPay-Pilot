"""One Telegram poller, per-administrator menus, and one serialized FunPay session."""

import asyncio
import os
import time
from html import escape

from . import branding, connection, lots, plugins, ui, update_check
from . import plugin_ui as pu
from . import settings as cfg
from .dialogs import Dialogs
from .errors import InputError
from .funpay import AccessDenied, FunPayClient, PilotError, RateLimited, SessionMissing
from .permissions import permitted
from .service import ready
from .telegram import TelegramError

POLL_INTERVAL = 120


class Bot(Dialogs):
    def __init__(self, api, store, admins):
        self.api, self.store, self.admins = api, store, set(admins)
        self.primary = next(iter(admins))
        self.sleep_parent = {}
        self.pages = {}
        self.dialogs = {}
        self.history = {}
        self.offsets = {}
        self.lot_parents = {}
        self.connected = False
        self.market_session = None
        self.sleep_wakeup = asyncio.Event()
        self.refresh_lock = asyncio.Lock()
        self.version_lock = asyncio.Lock()
        self.locks = {uid: asyncio.Lock() for uid in admins}

    async def delete(self, uid, mid):
        if not mid:
            return False
        try:
            return (
                await asyncio.wait_for(self.api.call("deleteMessage", chat_id=uid, message_id=mid), 4) is True
            )
        except (TelegramError, TimeoutError):
            return False

    def maintenance_busy(self):
        pending = self.store.get("maintenance_pending") or {}
        return bool(pending and time.time() - pending.get("time", 0) < 1800)

    def marketplace(self, revision, key):
        """One cookie jar per connected account. Only use under refresh_lock."""
        if not self.market_session or self.market_session[0] != revision:
            self.market_session = (revision, FunPayClient(key))
        return self.market_session[1]

    def options(self, uid):
        page = self.pages.get(uid, "home")
        s = self.store
        with s.tx(False):
            snap = s.snapshot()[2]
            opts = {
                "schedule": s.get("schedule"),
                "sleep": plugins.current_sleep(s),
                "notices": s.notice_preferences(uid),
                "notice_status": s.notice_status(uid) if page == "notices" else [],
                "update": s.get("update"),
                "notice_count": s.notice_count(),
                "chat_input": os.getenv("PILOT_KEY_CHAT", "1") == "1",
                "offset": self.offsets.get(uid, 0),
            }
            if page in {
                "home",
                "plugins",
                "account",
                "sales",
                "sleep",
                "warehouses",
                "listed",
                *plugins.PLUGINS,
            }:
                opts.update(plugins.options(s, snap, self.connected))
            if page == "branding":
                opts.update(has_photo=branding.avatar(s) is not None, can_upload=uid == self.primary)
            if page == "history":
                plugin = self.history[uid]
                opts["history_plugin"] = plugin
                opts["history"] = s.history(plugin, pu.PAGE_SIZE + 1, opts["offset"])
                opts["tickets"] = (
                    {r["subject"]: s.pget("ticket:" + r["subject"], "open") for r in opts["history"]}
                    if plugin == "support"
                    else {}
                )
                if plugin == "support":
                    opts["ticket_times"] = {
                        r["subject"]: s.pget("ticket_checked:" + r["subject"]) for r in opts["history"]
                    }
            if page == "update":
                current = update_check.read_status()
                opts["managed"] = update_check.directory() is not None and not self.maintenance_busy()
                if current:
                    opts["maintenance"] = update_check.STATUS[current["state"]]
            return opts

    def render(self, uid):
        _, configured, snap = self.store.snapshot()
        return ui.render(
            self.pages.get(uid, "home"),
            snap,
            connected=self.connected,
            configured=configured,
            read_allowed=connection.allowed(),
            options=self.options(uid),
        )

    async def show(self, uid, note=""):
        if uid in self.dialogs:
            dialog = self.dialogs[uid]
            text = dialog.prompt
            rows = [[ui.no(ui.CANCEL)]]
            if dialog.mode == "confirm":
                rows = [[ui.yes(ui.CONFIRM), ui.no(ui.CANCEL)]]
            elif dialog.mode == "settle":
                rows.insert(0, [ui.yes(pu.DELIVERED), ui.no(pu.RETIRE)])
        else:
            text, rows = self.render(uid)
        old = self.store.menu(uid)
        msg = await self.api.send(uid, (note + "\n\n" if note else "") + text, rows)
        if not isinstance(msg, dict) or type(msg.get("message_id")) is not int:
            raise TelegramError()
        self.store.save_menu(uid, msg["message_id"])
        if old and old != msg["message_id"]:
            await self.delete(uid, old)

    async def handle(self, update):
        m = update.get("message") or {}
        uid = m.get("from", {}).get("id")
        if (
            type(uid) is not int
            or uid not in self.admins
            or m.get("chat", {}).get("type") != "private"
            or m["chat"].get("id") != uid
            or m.get("from", {}).get("is_bot")
        ):
            return
        async with self.locks[uid]:
            if type(update.get("update_id")) is int and not self.store.accept_update(
                uid, update["update_id"]
            ):
                return
            if uid in self.dialogs:
                await self.dialog_input(uid, m)
                return
            text = m.get("text")
            if not isinstance(text, str):
                return
            cleanup = asyncio.create_task(self.delete(uid, m.get("message_id")))
            try:
                page = self.pages.get(uid, "home")
                if text == "/start":
                    self.pages[uid] = "home"
                elif text not in ui.values(self.render(uid)[1]):
                    await self.show(uid, "Используйте кнопки текущего меню.")
                    return
                elif text in {ui.BACK, ui.CANCEL}:
                    if page == "sleep":
                        self.pages[uid] = self.sleep_parent.get(uid, "settings")
                    elif page == "listed":
                        self.pages[uid], self.offsets[uid] = self.lot_parents.pop(uid, ("plugins", 0))
                    else:
                        self.pages[uid] = (
                            self.history[uid] if page == "history" else ui.PARENTS.get(page, "home")
                        )
                elif text in {pu.CHECK_RAISE, pu.CHECK_SLEEP}:
                    kind = "raise" if text == pu.CHECK_RAISE else "sleep"
                    await self.reconcile(uid, kind)
                    return
                elif text in ui.LINKS:
                    if text == ui.SLEEP:
                        self.sleep_parent[uid] = page
                    self.pages[uid] = ui.LINKS[text]
                elif page == "home" and text == ui.REFRESH:
                    await self.show(uid, await self.refresh_account(manual=True))
                    return
                elif page in {*plugins.PLUGINS, "plugins", "listed", "warehouses", "history"}:
                    await self.plugin_action(uid, page, text)
                    return
                else:
                    await self.setting_action(uid, page, text)
                    return
                await self.show(uid)
            except InputError as exc:
                await self.show(uid, escape(str(exc)))
            finally:
                await cleanup

    async def setting_action(self, uid, page, text):
        s = self.store
        if page == "gold":
            if text == ui.CHECK_KEY:
                note = await self.refresh_account(manual=True, check=True)
                await self.show(uid, note or "✅ Подключение подтверждено.")
                return
            if text in {ui.ADD, ui.REPLACE}:
                if not connection.allowed() or os.getenv("PILOT_KEY_CHAT", "1") != "1":
                    raise InputError("Ввод ключа недоступен.")
                if self.cooldown("candidate") > 0:
                    raise InputError("Проверка ключа недавно выполнялась. Повторите позже.")
                await self.prompt(
                    uid,
                    "key",
                    "<b>🔑 Введите Golden Key</b>\nОтправьте только ключ своего аккаунта. "
                    "Сообщение будет удалено перед проверкой. Telegram может сохранить копию. "
                    "Действующий ключ сохранится до успешной проверки.",
                    mode="text",
                )
                return
            if text == ui.DISCONNECT:
                warning = " Приостановленные лоты придётся проверить вручную." if s.pending_lots() else ""
                await self.prompt(
                    uid,
                    "disconnect",
                    "Отключить Golden Key? Чтение и автоматические операции остановятся." + warning,
                )
                return
        elif page == "notices":
            if text == cfg.TEST_NOTICE:
                try:
                    receipt = await self.api.send(
                        uid,
                        "🔔 Проверка доставки · Telegram принимает сообщения Pilot. Новые события FunPay появятся после синхронизации.",
                    )
                    if not isinstance(receipt, dict) or not receipt.get("message_id"):
                        raise TelegramError()
                except TelegramError:
                    raise InputError("Telegram не подтвердил доставку. Повторите позже.") from None
            elif text in {cfg.ALL_ON, cfg.ALL_OFF}:
                s.set_notices(uid, cfg.NOTICES, text == cfg.ALL_ON)
            else:
                kind = next(k for k, v in cfg.NOTICES.items() if v == text)
                s.set_notices(uid, [kind], not s.notice(uid, kind))
        elif page == "sleep":
            if text == cfg.SCHEDULE:
                self.pages[uid] = "schedule"
            elif text == cfg.SLEEP_STATUS:
                await self.show(uid, await self.check_visibility())
                return
            elif text in {cfg.MANAGE_LOTS, cfg.PAUSE_ONLY, cfg.HIDE_SHOWCASE}:
                with s.tx():
                    if (
                        not permitted("sleep")
                        or not s.configured()
                        or plugins.current_sleep(s)
                        or s.pending_lots()
                    ):
                        raise InputError("Подключите FunPay и дождитесь завершения сверки лотов.")
                    s.pset("sleep_manage", text != cfg.PAUSE_ONLY)
                    s.pset("sleep_showcase", text == cfg.HIDE_SHOWCASE)
                    s.pset("config_epoch", s.pget("config_epoch", 0) + 1)
            elif text in {cfg.SLEEP_ON, cfg.SLEEP_OFF}:
                turn_on = text == cfg.SLEEP_ON
                current = self.sleep_settings()
                if not s.pget("sleep_manage", True):
                    msg = "Меняется только пауза автоподнятия. Лоты остаются на витрине."
                elif problem := plugins.sleep_problem(s):
                    msg = "⚠️ " + problem + " Проверьте лоты вручную."
                elif lots.visibility_state(s) == "unknown":
                    msg = "⚠️ Проверьте видимость вручную. Автоматические изменения заблокированы до сверки."
                elif lots.use_showcase(s):
                    msg = (
                        "Pilot скроет все предложения сразу, сохранив настройки каждого лота."
                        if turn_on
                        else "Pilot откроет витрину, только если сам скрыл её при засыпании."
                    )
                else:
                    msg = "Выбран режим отдельных лотов. Скрытие всей витрины отключено."
                await self.prompt(
                    uid,
                    "sleep_on" if turn_on else "sleep_off",
                    ("Включить спящий режим?" if turn_on else "Выйти из спящего режима?") + "\n" + msg,
                    current,
                )
                return
        elif page == "schedule":
            if text == cfg.EDIT_SCHEDULE:
                notice = "Расписание включится сразу после сохранения."
                if lots.use_showcase(s):
                    notice += " В часы сна Pilot скроет все предложения."
                await self.prompt(
                    uid,
                    "schedule",
                    "<b>🕒 Расписание по МСК</b>\nВведите начало, конец и дни, например\n"
                    "23:00 08:00 Пн,Ср,Пт\n\nТакже подойдут «будни», «выходные» или «каждый день».\n"
                    + notice,
                    self.sleep_settings(),
                    mode="text",
                )
                return
            schedule = s.get("schedule")
            if schedule:
                with s.tx():
                    schedule["enabled"] = text == cfg.SCHEDULE_ON
                    s.set("schedule", schedule)
                    s.set("sleep_override", None)
                    self.sync_sleep()
        elif page == "branding" and text == branding.UPLOAD and uid == self.primary:
            await self.prompt(
                uid,
                "avatar",
                "Пришлите оригинальный JPEG как файл без сжатия, до 1 МБ. Фото бота изменится только после применения оформления.",
                mode="file",
            )
            return
        elif page == "branding" and text == cfg.APPLY:
            await self.prompt(
                uid, "branding", "Применить оформление? Username и краткое описание сохранятся."
            )
            return
        elif page == "update":
            if text == cfg.CHECK_UPDATE:
                await self.check_version(manual=True)
            elif text == cfg.INSTALL_UPDATE:
                target = s.get("update")
                await self.prompt(
                    uid,
                    "update",
                    f"Установить версию {escape(target['latest'])} из main? "
                    "Служба создаст резервную копию, проверит сборку и перезапустит бота.",
                    target,
                )
                return
        elif page == "reset":
            if text == cfg.RESET_STATS:
                await self.prompt(
                    uid, "stats", "Сбросить локальные счётчики? Заказы, история и остатки сохранятся."
                )
                return
            if text in {cfg.FACTORY, cfg.REMOVE}:
                pending = s.pending_lots()
                extra = f" Сначала проверьте лоты на FunPay ({pending})." if pending else ""
                if text == cfg.REMOVE and not update_check.directory():
                    raise InputError("Нет службы установки Pilot. Удаление недоступно.")
                prompt = (
                    "Удалить эту установку с VPS вместе с базой, ключами и локальными копиями Pilot?"
                    if text == cfg.REMOVE
                    else "Удалить ключ, все склады, историю, шаблоны и настройки? Telegram-бот останется."
                )
                await self.prompt(uid, "remove" if text == cfg.REMOVE else "factory", prompt + extra)
                return
        await self.show(uid)

    def sleep_settings(self):
        s = self.store
        with s.tx(False):
            return (
                plugins.current_sleep(s),
                s.get("schedule"),
                s.pget("sleep_manage", True),
                lots.use_showcase(s),
                plugins.sleep_problem(s),
            )

    def sync_sleep(self):
        s = self.store
        with s.tx():
            schedule = s.get("schedule")
            override = s.get("sleep_override")
            if override and (
                override.get("baseline") != cfg.scheduled(schedule)
                or override.get("until", float("inf")) <= time.time()
            ):
                s.set("sleep_override", None)
                override = None
            active = cfg.sleeping(schedule, override)
            previous = s.get("sleep_state")
            if previous == active:
                return
            s.set("sleep_state", active)
            self.sleep_wakeup.set()
            if previous is not None or active:
                text = "🌙 Спящий режим включён." if active else "☀️ Спящий режим выключен."
                if not s.pget("sleep_manage", True):
                    text += " Меняется только пауза автоподнятия."
                elif problem := plugins.sleep_problem(s):
                    text += " " + problem + " Проверьте лоты вручную."
                elif lots.visibility_state(s) == "unknown":
                    text += " Проверьте витрину на FunPay. Автоматические изменения заблокированы до сверки."
                elif lots.use_showcase(s):
                    text += " Проверяю видимость всех предложений."
                else:
                    text += " Выбран режим отдельных лотов."
                s.enqueue([("plugins", text)], self.admins)

    def cooldown(self, kind="poll"):
        return max(
            0,
            int(
                max(self.store.get("rate_until", 0), self.store.get("next:" + kind, 0)) - time.time() + 0.999
            ),
        )

    def limit(self, exc):
        self.store.set("rate_until", max(self.store.get("rate_until", 0), int(time.time()) + exc.retry_after))

    async def replace_key(self, uid, dialog, text):
        self.dialogs.pop(uid, None)
        if not connection.allowed() or os.getenv("PILOT_KEY_CHAT", "1") != "1" or not text:
            raise InputError("Ввод ключа отменён.")
        if self.refresh_lock.locked():
            raise InputError("Синхронизация уже выполняется. Дождитесь её окончания.")
        async with self.refresh_lock:
            if dialog.revision != self.store.snapshot()[0]:
                raise InputError("Аккаунт изменился.")
            if self.cooldown("candidate"):
                raise InputError("Действует ограничение частоты проверок.")
            try:
                candidate = connection.normalize(text)
                self.store.set("next:candidate", int(time.time()) + 30)
                client = FunPayClient(candidate)
                snap = await asyncio.to_thread(
                    connection.fetch, candidate, include_events=True, client=client
                )
                if not self.store.connect(dialog.revision, candidate, snap):
                    raise InputError("Настройки изменились.")
                self.market_session = (dialog.revision + 1, client)
                if plugins.current_sleep(self.store) or self.store.pending_lots():
                    self.sleep_wakeup.set()
                self.store.set("next:poll", int(time.time()) + POLL_INTERVAL)
                self.connected = True
                self.pages[uid] = "home"
                note = ui.connection_success(snap)
            except RateLimited as exc:
                self.limit(exc)
                note = "FunPay ограничил частоту запросов. Прежний ключ сохранён."
            except InputError:
                raise
            except (AccessDenied, SessionMissing):
                note = (
                    "FunPay отклонил сеанс. Проверьте вход и актуальность Golden Key. Прежний ключ сохранён."
                )
            except ValueError:
                note = "Проверьте формат Golden Key. Пришлите только значение или golden_key=значение. Прежний ключ сохранён."
            except (PermissionError, PilotError):
                note = "Ключ или подключение не подтверждены. Прежний ключ не изменён."
        await self.show(uid, note)

    def failure(self, kind, text):
        if self.store.get("last_failure") != kind:
            self.store.enqueue([(kind, text)], self.admins)
            self.store.set("last_failure", kind)
        self.connected = False

    def block_session(self, revision):
        self.market_session = None
        self.store.set("blocked", revision)
        self.failure("key", "Подключение приостановлено. Проверьте Golden Key и разрешения.")

    async def verified_client(self, revision, key, snap):
        client = self.marketplace(revision, key)
        profile = await asyncio.to_thread(client.profile)
        if profile["id"] != snap.get("id"):
            raise AccessDenied()
        self.connected = True
        return client

    async def check_visibility(self):
        """Only read the actual switch. No changes to the sleep journal or seller settings."""
        s = self.store
        if not lots.use_showcase(s) or plugins.sleep_problem(s):
            return ""
        previous = s.pget("visibility_check")
        if previous and 0 <= time.time() - previous["time"] < 15:
            return ""
        if self.refresh_lock.locked() or self.maintenance_busy():
            return "Проверка занята. Показаны последние данные."
        async with self.refresh_lock:
            if delay := self.cooldown("visibility"):
                return f"Повторная проверка доступна через {delay} с."
            revision, key, snap = s.read()
            s.set("next:visibility", int(time.time()) + 15)
            try:
                client = await self.verified_client(revision, key, snap)
                try:
                    await asyncio.to_thread(lots.observe_visibility, s, client)
                except AccessDenied as exc:
                    if getattr(exc, "status", None) != 403:
                        raise
                    s.pset("denied:sleep", True)
                    return "FunPay ограничил доступ к настройкам витрины."
            except RateLimited as exc:
                self.limit(exc)
                return "Проверка отложена из-за ограничения FunPay."
            except (AccessDenied, SessionMissing):
                self.block_session(revision)
                return "Проверьте доступ к настройкам FunPay."
            except (PermissionError, ValueError, PilotError):
                return "⚠️ Проверить видимость не удалось. Показаны последние данные."
        return ""

    async def apply_sleep(self):
        """Reconcile a transition without polling orders or running any other plugin."""
        async with self.refresh_lock:
            if self.maintenance_busy() or self.cooldown("sleep"):
                return
            self.sleep_wakeup.clear()
            s = self.store
            with s.tx(False):
                sleeping = plugins.current_sleep(s)
                if (sleeping and not s.pget("sleep_manage", True)) or (not sleeping and not s.pending_lots()):
                    return
                if plugins.sleep_problem(s):
                    return
                revision, key, snap = s.read()
            try:
                client = await self.verified_client(revision, key, snap)
                if client.is_seller is False:
                    raise PilotError("Права продавца не подтверждены.")
                engine = plugins.Engine(s, client, key, revision, self.admins)
                if engine.sleep and not engine.showcase and engine.allowed("sleep"):
                    await asyncio.to_thread(client.rating)
                await asyncio.to_thread(engine.run, sleep_only=True)
            except RateLimited as exc:
                self.limit(exc)
                self.sleep_wakeup.set()
                s.enqueue([("plugins", "FunPay ограничил запросы. Проверка лотов отложена.")], self.admins)
            except (AccessDenied, SessionMissing):
                self.block_session(revision)
            except (PermissionError, ValueError, PilotError):
                s.once(
                    "plugins",
                    f"sleep-check:{int(time.time()) // 3600}",
                    "⚠️ Не удалось проверить профиль для спящего режима. Проверьте лоты на FunPay.",
                    self.admins,
                )

    async def refresh_account(self, manual=False, check=False):
        if self.refresh_lock.locked():
            return "Обновление уже выполняется."
        async with self.refresh_lock:
            s = self.store
            revision, key, old = s.read()
            if not key or not connection.allowed():
                self.connected = False
                return "Сначала подключите FunPay."
            if not check and s.get("blocked") == revision:
                return "Доступ приостановлен. Проверьте Golden Key в настройках."
            # Diagnostics must not postpone the background run that executes plugins.
            delay = self.cooldown("check" if check else "poll")
            if delay:
                return f"Следующий запрос доступен через {delay} с."
            if check:
                s.set("next:check", int(time.time()) + 30)
            else:
                s.set("next:poll", int(time.time()) + POLL_INTERVAL)
            client = self.marketplace(revision, key)
            try:
                snap = await asyncio.to_thread(
                    connection.fetch,
                    key,
                    include_events=True,
                    client=client,
                    previous=old,
                    blocked=() if check else old.get("_blocked_sources", []),
                    chat_blocked=not check and bool(old.get("_chat_blocked")),
                    lot_id=s.pget("balance_lot"),
                )
                if old.get("id") and snap["id"] != old["id"]:
                    raise AccessDenied("Профиль изменился.")
                if not s.observe(revision, snap, self.admins):
                    return "Подключение изменилось."
                self.connected = True
            except RateLimited as exc:
                self.limit(exc)
                self.failure("system", "FunPay ограничил частоту запросов. Проверки временно отложены.")
                return "FunPay ограничил запросы. Дождитесь снятия лимита."
            except (AccessDenied, SessionMissing):
                self.block_session(revision)
                return "Авторизация не подтверждена. Проверьте Golden Key."
            except (PermissionError, ValueError, PilotError):
                self.failure(
                    "system", "Не удалось обновить профиль FunPay. Сохранены последние подтверждённые данные."
                )
                return "Данные FunPay временно недоступны."
            if not check and isinstance(client.account, dict):
                self.sleep_wakeup.clear()
                engine = plugins.Engine(s, client, key, revision, self.admins)
                try:
                    await asyncio.to_thread(engine.run)
                except SessionMissing:
                    self.block_session(revision)
                    return "Авторизация не подтверждена. Проверьте Golden Key."
                except RateLimited as exc:
                    self.limit(exc)
                    s.enqueue(
                        [("system", "Достигнут лимит FunPay. Дальнейшие запросы отложены.")], self.admins
                    )
            return ""

    async def check_version(self, manual=False):
        if self.version_lock.locked():
            return
        async with self.version_lock:
            s = self.store
            previous = s.get("update") or {}
            if time.time() - previous.get("checked", 0) < (30 if manual else 21600):
                return
            revision = s.snapshot()[0]
            current = await asyncio.to_thread(update_check.check)
            if revision != s.snapshot()[0]:
                return
            s.set("update", current)
            if current.get("newer"):
                s.once(
                    "update",
                    "available:" + current["sha"],
                    "Доступна версия FunPay • Pilot " + current["latest"] + ".",
                    self.admins,
                )

    def sync_maintenance(self):
        status = update_check.read_status()
        if not status or status["state"] in {"preparing", "activating"}:
            return
        s = self.store
        with s.tx():
            if s.get("maintenance_seen") == status["id"]:
                return
            s.set("maintenance_seen", status["id"])
            if (s.get("maintenance_pending") or {}).get("id") == status["id"]:
                s.set("maintenance_pending", None)
            if status["state"] == "ok":
                s.set("update", None)
            s.enqueue([("update", update_check.STATUS[status["state"]])], self.admins)

    async def settings_loop(self):
        while True:
            self.sync_sleep()
            self.sync_maintenance()
            if update_check.directory() and not self.maintenance_busy():
                await self.check_version()
            await asyncio.sleep(15)

    async def send_notice(self):
        event = self.store.next_notice()
        if not event:
            return 2
        ident, uid, kind, text = event
        if uid not in self.admins or kind not in cfg.NOTICES or not self.store.notice(uid, kind):
            self.store.finish_notice(ident, False)
            return 0
        try:
            result = await self.api.send(uid, cfg.NOTICES[kind] + "\n" + text)
        except TelegramError as exc:
            if exc.code == 401:
                self.store.defer_notice(ident, 503, 60)
                raise
            self.store.defer_notice(ident, exc.code, exc.retry_after)
            return 1
        if isinstance(result, dict) and type(result.get("message_id")) is int and result["message_id"] > 0:
            self.store.finish_notice(ident, True)
        return 1

    async def notice_loop(self):
        while True:
            await asyncio.sleep(await self.send_notice())

    async def online_tick(self):
        s = self.store
        if self.refresh_lock.locked() or self.maintenance_busy():
            return
        async with self.refresh_lock:
            rev, configured, snap = s.snapshot()
            if not (configured and self.connected and permitted("online") and s.enabled("online")):
                return
            if (
                s.get("blocked") == rev
                or "runner" in snap.get("_blocked_sources", [])
                or snap.get("_runner_recheck")
                or s.pget("denied:online")
                or max(s.get("rate_until", 0), s.pget("online_due", 0)) > time.time()
            ):
                return
            epoch = s.pget("config_epoch", 0)

            def allowed(action):
                with s.tx(False):
                    return (
                        action == "online"
                        and s.snapshot()[:2] == (rev, True)
                        and s.enabled("online")
                        and s.pget("config_epoch", 0) == epoch
                        and s.get("blocked") != rev
                        and s.get("rate_until", 0) <= time.time()
                        and not self.maintenance_busy()
                    )

            s.pset("online_due", int(time.time()) + 60)
            try:
                client = self.marketplace(rev, s.read()[1])
                if not client.account:
                    profile = await asyncio.to_thread(client.profile)
                    if profile["id"] != snap["id"]:
                        raise AccessDenied()
                client.write_guard = allowed
                await asyncio.to_thread(client.keep_online)
                if allowed("online"):
                    s.pset("online_last", int(time.time()))
                    s.pset("online_error", False)
            except RateLimited as exc:
                self.limit(exc)
            except (AccessDenied, SessionMissing):
                self.market_session = None
                s.pset("denied:online", True)
                s.enqueue(
                    [("plugins", "Вечный онлайн остановлен. Проверьте подключение FunPay.")], self.admins
                )
            except PermissionError:
                return
            except PilotError:
                client.account = None
                client.online_tag = ""
                if s.enabled("online"):
                    if not s.pget("online_error"):
                        s.enqueue(
                            [
                                (
                                    "plugins",
                                    "Вечный онлайн · связь не подтверждена. Проверка повторится автоматически.",
                                )
                            ],
                            self.admins,
                        )
                    s.pset("online_error", True)

    async def online_loop(self):
        while True:
            await self.online_tick()
            await asyncio.sleep(10)

    async def monitor(self):
        self.sync_sleep()
        if plugins.current_sleep(self.store) or self.store.pending_lots():
            self.sleep_wakeup.set()
        elif (
            not self.connected
            and self.store.configured()
            and self.cooldown()
            and not self.cooldown("check")
            and not self.maintenance_busy()
            and self.store.get("blocked") != self.store.snapshot()[0]
        ):
            await self.refresh_account(check=True)
        while True:
            if not self.maintenance_busy():
                if self.sleep_wakeup.is_set() and not self.cooldown("sleep"):
                    await self.apply_sleep()
                    continue
                await self.refresh_account()
            if self.sleep_wakeup.is_set():
                if self.maintenance_busy() or self.cooldown("sleep"):
                    await asyncio.sleep(10)
                continue
            try:
                await asyncio.wait_for(self.sleep_wakeup.wait(), min(POLL_INTERVAL, max(10, self.cooldown())))
            except TimeoutError:
                pass

    async def poll(self, timeout=20):
        data = await self.api.call(
            "getUpdates", offset=self.store.offset(), timeout=timeout, allowed_updates=["message"], limit=20
        )
        if not isinstance(data, list) or not all(
            isinstance(item, dict) and type(item.get("update_id")) is int for item in data
        ):
            raise TelegramError()
        return data

    async def dispatch(self, updates):
        async def batch(items):
            for update in items:
                try:
                    await self.handle(update)
                except TelegramError as exc:
                    if exc.code in (401, 409):
                        raise
                    await asyncio.sleep(max(1, exc.retry_after))
                except Exception:
                    # No traceback, exception string, message, order or URL in the journal.
                    self.store.once(
                        "system",
                        "handler:" + str(int(time.time()) // 3600),
                        "Ошибка обработки команды. Откройте меню заново через /start.",
                        self.admins,
                    )

        grouped = {}
        for update in updates:
            uid = (update.get("message") or {}).get("from", {}).get("id")
            if uid in self.admins:
                grouped.setdefault(uid, []).append(update)
        await asyncio.gather(*(batch(items) for items in grouped.values()))
        if updates:
            self.store.offset(max(u["update_id"] for u in updates) + 1)

    async def run(self):
        self.store.check()
        info = await self.api.verify()
        bot_id = self.store.get("telegram_bot_id")
        if bot_id and bot_id != info["id"]:
            raise TelegramError("Токен принадлежит другому боту.")
        self.store.set("telegram_bot_id", info["id"])
        updates = await self.poll(timeout=0)
        if self.store.recover():
            self.store.enqueue(
                [("plugins", "Найдены незавершённые операции. Сверьте результат вручную.")], self.admins
            )
        ready()
        # The updater may still roll the database back. Do not send or acknowledge
        # any new updates until it has committed the switch.
        directory = update_check.directory()
        while directory and (directory.parent / "hold").exists():
            await asyncio.sleep(0.25)
        self.sync_maintenance()
        loops = (self.monitor, self.settings_loop, self.notice_loop, self.online_loop)
        tasks = [asyncio.create_task(f()) for f in loops]
        try:
            while True:
                try:
                    if updates:
                        await self.dispatch(updates)
                        updates = []
                    for task in tasks:
                        if task.done():
                            task.result()
                            raise RuntimeError("Остановлен фоновый процесс.")
                    updates = await self.poll()
                except TelegramError as exc:
                    if exc.code in (401, 409):
                        raise
                    await asyncio.sleep(max(2, exc.retry_after))
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
