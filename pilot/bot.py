"""One Telegram process, one queue per authorized administrator."""
import asyncio
import time
from . import ui, connection, settings as cfg, branding, update_check
from .funpay import PilotError, TemporaryError, AccessDenied
from .telegram import TelegramError
from .service import ready

class Bot:
    def __init__(self, api, store, admins):
        self.api,self.store,self.admins=api,store,set(admins)
        self.pages={}
        self.pending={}
        self.connected=False
        self.dialogs={}
        self.settings_lock=asyncio.Lock()
        self.refresh_lock=asyncio.Lock()
        self.blocked_revision=None
        self.last_attempt=0.0
        self.last_attempt_revision=None
        self.locks={uid:asyncio.Lock() for uid in admins}
    async def delete(self,uid,mid):
        if not mid: return True
        try:
            return await asyncio.wait_for(self.api.call("deleteMessage",chat_id=uid,message_id=mid),3) is True
        except (TelegramError,TimeoutError):
            return False
    def options(self,uid):
        schedule=self.store.get("schedule")
        return {"schedule":schedule,"sleep":cfg.sleeping(schedule,self.store.get("sleep_override")),
                "notices":self.store.notice_preferences(uid),
                "update":self.store.get("update"),"notice_count":self.store.notice_count()}

    async def show(self,uid,note=""):
        page=self.pages.get(uid,"home")
        _,_,snap=self.store.read()
        if uid in self.dialogs:
            action,expiry,prompt,revision=self.dialogs[uid]
            text=prompt
            rows=[[ui.yes(ui.CONFIRM),ui.no(ui.CANCEL)]] if action not in {"schedule","factory_word"} else [[ui.no(ui.CANCEL)]]
        elif uid in self.pending:
            text="<b>🔑 Введите Golden Key</b>\nОтправьте ключ своего аккаунта. Для отмены нажмите «Отмена».\nTelegram-боты не имеют сквозного шифрования; удаление не гарантирует исчезновение копий."
            rows=[[ui.no(ui.CANCEL)]]
        else:
            text,rows=ui.render(page,snap,connected=self.connected,configured=self.store.configured(),read_allowed=connection.allowed(),options=self.options(uid))
        old=self.store.menu(uid)
        msg=await self.api.send(uid, (note+"\n\n" if note else "")+text,rows)
        self.store.save_menu(uid,msg["message_id"])
        if old and old!=msg["message_id"]: await self.delete(uid,old)
    async def handle(self,update):
        m=update.get("message") or {}
        uid=m.get("from",{}).get("id")
        if uid not in self.admins or m.get("chat",{}).get("type")!="private" or m["chat"].get("id")!=uid:
            return
        text=m.get("text")
        if not isinstance(text,str): return
        async with self.locks[uid]:
            if uid in self.dialogs:
                await self.dialog_input(uid,text,m.get("message_id"))
                return
            pending=self.pending.get(uid)
            if pending:
                if text in {ui.CANCEL,ui.BACK,"/start"}:
                    self.pending.pop(uid,None)
                    if text=="/start": self.pages[uid]="home"
                    await self.delete(uid,m.get("message_id"))
                    await self.show(uid)
                    return
                if not await self.delete(uid,m.get("message_id")):
                    self.pending.pop(uid,None)
                    await self.show(uid,"Не удалось удалить сообщение. Удалите его вручную; ключ не обработан.")
                    return
                revision,expires=pending
                if time.monotonic()>expires or not connection.allowed():
                    self.pending.pop(uid,None)
                    await self.show(uid,"Ввод отменён.")
                    return
                try:
                    key=connection.normalize(text)
                    snap=await asyncio.to_thread(connection.fetch,key,include_events=True)
                    async with self.settings_lock:
                        if not self.store.connect(revision,key,snap):
                            raise ValueError("Настройки изменились.")
                        self.connected=True
                except (ValueError,PermissionError,PilotError) as exc:
                    from .funpay import AccessDenied
                    if isinstance(exc, TemporaryError):
                        reason = "FunPay временно недоступен."
                    elif isinstance(exc, AccessDenied):
                        status = getattr(exc, "status", None)
                        reason = f"FunPay отклонил запрос (HTTP {status})." if status in (401,403,429) else "FunPay ограничил доступ."
                    else:
                        reason = "Ключ или подключение не подтверждены."
                    await self.show(uid,reason+" Прежний ключ не изменён.")
                    return
                self.pending.pop(uid,None)
                self.pages[uid]="home"
                await self.show(uid,ui.connection_success(snap))
                return
            cleanup=asyncio.create_task(self.delete(uid,m.get("message_id")))
            try:
                page=self.pages.get(uid,"home")
                _,_,snap=self.store.read()
                _,rows=ui.render(page,snap,connected=self.connected,configured=self.store.configured(),read_allowed=connection.allowed(),options=self.options(uid))
                if text=="/start": self.pages[uid]="home"
                elif text not in ui.values(rows): return
                elif page=="home" and text==ui.REFRESH:
                    note=await self.refresh_account(manual=True)
                    await self.show(uid,note)
                    return
                elif text in {ui.BACK,ui.CANCEL}: self.pages[uid]=ui.PARENTS.get(page,"home")
                elif await self.setting_action(uid,page,text,snap): return
                elif text in ui.LINKS: self.pages[uid]=ui.LINKS[text]
                elif page=="gold" and text in {ui.ADD,ui.REPLACE}:
                    if not connection.allowed():
                        await self.show(uid,"Сначала настройте разрешённое подключение. Не отправляйте ключ.")
                        return
                    self.pending[uid]=(self.store.read()[0],time.monotonic()+120)
                await self.show(uid)
            finally:
                await cleanup
    async def prompt(self,uid,action,message):
        self.dialogs[uid]=(action,time.monotonic()+120,message,self.store.read()[0])
        await self.show(uid)

    def sync_sleep(self):
        schedule=self.store.get("schedule")
        override=self.store.get("sleep_override")
        planned=cfg.scheduled(schedule)
        if override is not None and override.get("baseline") != planned:
            self.store.set("sleep_override",None)
            override=None
        active=cfg.sleeping(schedule,override)
        previous=self.store.get("sleep_state")
        self.store.set("sleep_state",active)
        if previous is not None and previous!=active:
            text="🌙 Спящий режим включён." if active else "☀️ Спящий режим выключен."
            self.store.enqueue([("plugins",text+" Лоты на FunPay не изменялись.")],self.admins)

    async def setting_action(self,uid,page,text,snap):
        if page=="notices":
            if text in {cfg.ALL_ON,cfg.ALL_OFF}:
                self.store.set_notices(uid,cfg.NOTICES,text==cfg.ALL_ON)
            else:
                kind=next((k for k,v in cfg.NOTICES.items() if v==text),None)
                if kind is None: return False
                self.store.set_notices(uid,[kind],not self.store.notice(uid,kind))
            await self.show(uid)
            return True
        if page=="sleep" and text==cfg.SCHEDULE:
            self.pages[uid]="schedule"
            await self.show(uid)
            return True
        if page=="sleep" and text in {cfg.SLEEP_ON,cfg.SLEEP_OFF}:
            await self.prompt(uid,"sleep_on" if text==cfg.SLEEP_ON else "sleep_off",
                              "Подтвердите переключение спящего режима. Лоты пока не изменяются.")
            return True
        if page=="schedule" and text==cfg.EDIT_SCHEDULE:
            await self.prompt(uid,"schedule","<b>🕒 Настройка расписания</b>\nВведите одной строкой:\n23:00 08:00 каждый день\n\nТакже: будни, выходные или Пн,Ср,Пт. Время МСК.")
            return True
        if page=="schedule" and text in {cfg.SCHEDULE_ON,cfg.SCHEDULE_OFF}:
            async with self.settings_lock:
                schedule=self.store.get("schedule")
                if schedule:
                    schedule["enabled"]=text==cfg.SCHEDULE_ON
                    self.store.set("schedule",schedule)
                    self.store.set("sleep_override",None)
                    self.sync_sleep()
            await self.show(uid)
            return True
        if page=="branding" and text==cfg.APPLY:
            await self.prompt(uid,"branding","Подтвердите установку согласованного оформления. Username и краткое описание не меняются.")
            return True
        if page=="update" and text==cfg.CHECK_UPDATE:
            result=await asyncio.to_thread(update_check.check)
            old=self.store.get("update") or {}
            self.store.set("update",result)
            if result.get("newer") and result.get("latest")!=old.get("latest"):
                self.store.enqueue([("update","Доступна новая сборка FunPay • Pilot: "+result["latest"])],self.admins)
            await self.show(uid)
            return True
        if page=="reset":
            if text==cfg.RESET_STATS:
                await self.prompt(uid,"stats","Обнулить локальный счётчик уведомлений? Данные FunPay сохранятся.")
            elif text==cfg.FACTORY:
                await self.prompt(uid,"factory","Удалить Golden Key и все настройки? Аккаунт FunPay не изменится.")
            elif text==cfg.REMOVE:
                await self.show(uid,"Полное удаление: sudo bash /opt/funpay-pilot-dev/current/src/uninstall.sh на VPS.")
            else: return False
            return True
        if page=="gold" and text==ui.DISCONNECT:
            await self.prompt(uid,"disconnect","Отключить Golden Key? Чтение аккаунта остановится.")
            return True
        return False

    async def dialog_input(self,uid,text,mid):
        action,expiry,prompt,revision=self.dialogs[uid]
        await self.delete(uid,mid)
        if text in {ui.CANCEL,ui.BACK,"/start"} or time.monotonic()>expiry:
            self.dialogs.pop(uid,None)
            if text=="/start": self.pages[uid]="home"
            await self.show(uid)
            return
        if action=="schedule":
            try: schedule=cfg.parse_schedule(text)
            except ValueError as exc:
                await self.show(uid,str(exc))
                return
            async with self.settings_lock:
                self.store.set("schedule",schedule)
                self.store.set("sleep_override",None)
                self.sync_sleep()
            self.dialogs.pop(uid,None)
            await self.show(uid,"✅ Расписание сохранено.")
            return
        if action=="factory_word":
            if text!="СБРОС":
                await self.show(uid,"Введите СБРОС или отмените действие.")
                return
        elif text!=ui.CONFIRM:
            return
        if action=="factory":
            if self.store.read()[0]!=revision:
                self.dialogs.pop(uid,None)
                await self.show(uid,"Аккаунт изменился. Начните заново.")
                return
            self.dialogs[uid]=("factory_word",time.monotonic()+120,"<b>Последнее подтверждение</b>\nВведите СБРОС для удаления ключа и настроек.",revision)
            await self.show(uid)
            return
        self.dialogs.pop(uid,None)
        note=""
        async with self.settings_lock:
            if action in {"branding","disconnect","factory_word"} and self.store.read()[0]!=revision:
                note="Аккаунт изменился. Начните заново."
            elif action=="branding":
                _,_,snap=self.store.read()
                if self.connected and snap.get("account"):
                    note=await branding.apply(self.api,self.store,snap["account"])
                else: note="Сначала подключите FunPay."
            elif action=="stats":
                self.store.reset_stats()
                note="✅ Локальная статистика сброшена."
            elif action=="factory_word":
                result=await branding.restore(self.api,self.store)
                self.store.factory_reset()
                self.connected=False
                self.pending.clear()
                self.dialogs.clear()
                self.pages[uid]="home"
                note="✅ Настройки сброшены. "+result
            elif action=="disconnect":
                self.store.disconnect()
                self.connected=False
                note="✅ Ключ отключён."
            elif action in {"sleep_on","sleep_off"}:
                self.store.set("sleep_override",{"active":action=="sleep_on","baseline":cfg.scheduled(self.store.get("schedule"))})
                self.sync_sleep()
                note="✅ Режим изменён."
        await self.show(uid,note)

    async def settings_loop(self):
        while True:
            async with self.settings_lock:
                self.sync_sleep()
            await asyncio.sleep(15)

    async def notice_loop(self):
        while True:
            event=self.store.claim()
            if event:
                uid,kind,text=event
                if uid in self.admins and self.store.notice(uid,kind):
                    try:
                        await self.api.send(uid,cfg.NOTICES[kind]+"\n"+text)
                        self.store.count_notice()
                    except TelegramError:
                        pass
                await asyncio.sleep(1)
            else:
                await asyncio.sleep(3)

    async def refresh_account(self, manual=False):
        if manual and self.refresh_lock.locked():
            return "Обновление уже выполняется."
        async with self.refresh_lock:
            revision,key,old=self.store.read()
            if not key or not connection.allowed():
                self.connected=False
                return "Сначала подключите FunPay."
            if revision==self.blocked_revision:
                return "Доступ приостановлен. Проверьте Golden Key в настройках."
            if self.last_attempt_revision==revision and time.monotonic()-self.last_attempt < 120:
                return "Данные недавно проверены. Повторите позже."
            self.last_attempt=time.monotonic()
            self.last_attempt_revision=revision
            try:
                snap=await asyncio.to_thread(connection.fetch,key,include_events=True,chat_blocked=bool(old.get("_chat_blocked")))
                if snap["id"]!=old.get("id"):
                    raise ValueError("Профиль изменился.")
                observed=cfg.events(old,snap)
                if isinstance(old.get("_orders"),dict) and isinstance(snap.get("_orders"),dict):
                    combined={**old["_orders"],**snap["_orders"]}
                    snap["_orders"]=dict(list(combined.items())[-1500:])
                async with self.settings_lock:
                    if self.store.refresh(revision,snap,observed,self.admins):
                        self.connected=True
                        return ""
                return "Подключение изменилось."
            except TemporaryError:
                if self.store.read()[0]==revision:
                    if self.connected:
                        self.store.enqueue([("system","FunPay временно недоступен.")],self.admins)
                    self.connected=False
                return "FunPay временно недоступен."
            except (PermissionError,ValueError,PilotError) as exc:
                if self.store.read()[0]==revision:
                    self.connected=False
                    self.blocked_revision=revision
                    kind="key" if isinstance(exc,AccessDenied) else "system"
                    self.store.enqueue([(kind,"Подключение FunPay приостановлено. Проверьте Golden Key и доступ.")],self.admins)
                return "Не удалось обновить данные."

    async def monitor(self):
        while True:
            await self.refresh_account()
            await asyncio.sleep(120)

    async def run(self):
        await self.api.verify()
        ready()
        monitor=asyncio.create_task(self.monitor())
        settings_task=asyncio.create_task(self.settings_loop())
        notices_task=asyncio.create_task(self.notice_loop())
        async def batch(items):
            for update in items:
                try:
                    await self.handle(update)
                except TelegramError as exc:
                    if exc.code in (401,409): raise
                    await asyncio.sleep(max(1,exc.retry_after))
        try:
            while True:
                try:
                    updates=await self.api.call("getUpdates",offset=self.store.offset(),timeout=20,allowed_updates=["message"],limit=20)
                    by_admin={}
                    for update in updates:
                        uid=(update.get("message") or {}).get("from",{}).get("id")
                        if uid in self.admins:
                            by_admin.setdefault(uid,[]).append(update)
                    # Preserve per-user order, process different administrators concurrently,
                    # and advance offset only after the entire fetched batch is handled.
                    await asyncio.gather(*(batch(items) for items in by_admin.values()))
                    if updates:
                        self.store.offset(max(u["update_id"] for u in updates)+1)
                    for task in (monitor,settings_task,notices_task):
                        if task.done():
                            task.result()
                            raise RuntimeError("Background task stopped.")
                except TelegramError as exc:
                    if exc.code in (401,409): raise
                    await asyncio.sleep(max(2,exc.retry_after))
        finally:
            for task in (monitor,settings_task,notices_task): task.cancel()
            await asyncio.gather(monitor,settings_task,notices_task,return_exceptions=True)
