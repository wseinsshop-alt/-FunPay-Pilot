"""One Telegram process, one queue per authorized administrator."""
import asyncio
import time
from . import ui, connection
from .funpay import PilotError, TemporaryError
from .telegram import TelegramError

class Bot:
    def __init__(self, api, store, admins):
        self.api,self.store,self.admins=api,store,set(admins)
        self.pages={}
        self.pending={}
        self.connected=False
        self.locks={uid:asyncio.Lock() for uid in admins}
    async def delete(self,uid,mid):
        if not mid: return True
        try:
            return await asyncio.wait_for(self.api.call("deleteMessage",chat_id=uid,message_id=mid),3) is True
        except (TelegramError,TimeoutError):
            return False
    async def show(self,uid,note=""):
        page=self.pages.get(uid,"home")
        _,_,snap=self.store.read()
        if uid in self.pending:
            text="<b>🔑 Введите Golden Key</b>\nОтправьте ключ своего аккаунта. Для отмены нажмите «Отмена».\nTelegram-боты не имеют сквозного шифрования; удаление не гарантирует исчезновение копий."
            rows=[[ui.no(ui.CANCEL)]]
        else:
            text,rows=ui.render(page,snap,connected=self.connected,configured=self.store.configured(),read_allowed=connection.allowed())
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
                    snap=await asyncio.to_thread(connection.fetch,key)
                    if not self.store.connect(revision,key,snap):
                        raise ValueError("Настройки изменились.")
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
                self.connected=True
                self.pending.pop(uid,None)
                from html import escape
                await self.show(uid,"✅ Аккаунт FunPay успешно подключён!\n"+ui.SEP+
                                "\n👤 Аккаунт: "+escape(snap["account"])+
                                "\n⭐ Рейтинг: "+ui.show_value(snap.get("rating"))+
                                "\n🔌 Статус: 🟢 Активен")
                return
            cleanup=asyncio.create_task(self.delete(uid,m.get("message_id")))
            try:
                page=self.pages.get(uid,"home")
                _,_,snap=self.store.read()
                _,rows=ui.render(page,snap,connected=self.connected,configured=self.store.configured(),read_allowed=connection.allowed())
                if text=="/start": self.pages[uid]="home"
                elif text not in ui.values(rows): return
                elif text==ui.BACK: self.pages[uid]=ui.PARENTS.get(page,"home")
                elif text in ui.LINKS: self.pages[uid]=ui.LINKS[text]
                elif page=="gold" and text in {ui.ADD,ui.REPLACE}:
                    if not connection.allowed():
                        await self.show(uid,"Сначала настройте разрешённое подключение. Не отправляйте ключ.")
                        return
                    self.pending[uid]=(self.store.read()[0],time.monotonic()+120)
                elif page=="gold" and text==ui.DISCONNECT:
                    self.store.disconnect()
                    self.connected=False
                await self.show(uid)
            finally:
                await cleanup
    async def monitor(self):
        blocked_revision=None
        while True:
            revision,key,old=self.store.read()
            if key and connection.allowed() and revision!=blocked_revision:
                try:
                    snap=await asyncio.to_thread(connection.fetch,key)
                    if snap["id"]!=old.get("id"):
                        raise ValueError("Профиль изменился.")
                    if self.store.refresh(revision,snap): self.connected=True
                except TemporaryError:
                    if self.store.read()[0]==revision:
                        self.connected=False
                except (PermissionError,ValueError,PilotError):
                    if self.store.read()[0]==revision:
                        self.connected=False
                        blocked_revision=revision
            elif not key or not connection.allowed():
                self.connected=False
            await asyncio.sleep(120)
    async def run(self):
        await self.api.verify()
        monitor=asyncio.create_task(self.monitor())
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
                    if monitor.done():
                        monitor.result()
                        raise RuntimeError("Account monitor stopped.")
                except TelegramError as exc:
                    if exc.code in (401,409): raise
                    await asyncio.sleep(max(2,exc.retry_after))
        finally:
            monitor.cancel()
            await asyncio.gather(monitor,return_exceptions=True)
