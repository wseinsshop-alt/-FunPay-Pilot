"""Private Telegram UI. Marketplace actions are never simulated as successes."""
import asyncio, logging, re, sqlite3, time
from decimal import Decimal, InvalidOperation
from datetime import datetime
from zoneinfo import ZoneInfo
from . import __version__
from .store import PLUGINS, NOTICE
from .workflows import Engine
from .adapter import monitor, save_key, key_configured
from . import updater
from .telegram import TelegramError

LOG=logging.getLogger('pilot')
BACK='◀️ Назад'; MENU='🧩 Плагины'; SETTINGS='⚙️ Настройки'; ACCOUNT='👤 Аккаунт'; SALES='🛍 Продажи'
ON='🟢 Включить'; OFF='🔴 Выключить'; GOLD='🔑 Golden Key'; SLEEP='🌙 Спящий режим'; STOCK='📦 Склады'; BIND='🔗 Привязка лотов'
METHODS=['💳 Банковская карта','🏦 СБП','💵 USDT']; SEP='━━━━━━━━━━━━━━━━━━'
NODATA='(нет данных)'; OFFLINE='FunPay не подключён. Действия на сайте выполняются вручную.'

def nav(t): return (t,'primary')
def state(v): return '🟢 Включён' if v else '🔴 Выключен'
def line(label,value): return f'{label}: {value}'

def display_time(value):
    try:
        dt=datetime.fromisoformat(value)
        if dt.tzinfo is None:
            return NODATA
        return dt.astimezone(ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y %H:%M:%S МСК')
    except (ValueError,TypeError):
        return NODATA


def render(s, page):
    enabled=sum(s.enabled(p) for p in PLUGINS)
    tail=[[nav(BACK)]]
    live=s.get('funpay_live',{})
    connected=bool(live.get('connected') and time.time()-live.get('checked_at',0)<300)
    status='🟢 Активен' if connected else '🔴 Неактивен'
    snapshot=live.get('snapshot',{}) if connected else s.get('snapshot',{})
    offline='FunPay подключён для чтения. Действия на сайте выполняются вручную.' if connected else OFFLINE
    val=lambda k:snapshot.get(k,NODATA)
    if page=='home':
        total=val('total')
        return (f'✈️ FunPay • Pilot\nДобро пожаловать в панель управления!\n\n👤 Аккаунт: {snapshot.get("account","(не подключён)")}\n⭐ Рейтинг: {val("rating")}\n{SEP}\n💳 Финансы (сведения профиля или локальные)\n├ Баланс: {val("balance")}\n├ Доступно к выводу: {val("available")}\n└ Валюта: {val("currency")}\n\n📦 Заказы (загруженная страница)\n├ Активные: {val("active")}\n├ Завершённые: {val("completed")}\n├ Отменённые: {val("cancelled")}\n├ Прочие: {val("unknown")}\n└ Всего: {total}\n\n🔌 Система\n├ FunPay: {status}\n├ VPS: 🟢 Активен\n└ Активные локальные плагины: {enabled}\n{SEP}\n🕒 Обновлено: {display_time(snapshot.get("observed_at"))}', [[MENU,SETTINGS]])
    if page=='settings':
        return (f'⚙️ Настройки\n{SEP}\n├ FunPay: {status}\n├ VPS: 🟢 Активен\n├ Версия бота: {__version__}\n└ Спящий режим: {state(s.get("sleep",False))}', [[nav(GOLD),nav('🎨 Оформление')],[nav('🔄 Обновление'),nav('🔔 Уведомления')],[nav(SLEEP),nav('🗑 Сброс')]]+tail)
    if page=='plugins':
        return (f'🧩 Плагины\nДобро пожаловать в центр автоматизации!\n{SEP}\n├ Всего плагинов: 6\n├ Активных: {enabled}\n└ Неактивных: {6-enabled}\n{offline}',[[nav(ACCOUNT),nav(SALES)]]+tail)
    if page in ('account','sales'):
        names=[(p,n) for p,(n,c) in PLUGINS.items() if c==page]; n=sum(s.enabled(p) for p,_ in names)
        text=(ACCOUNT if page=='account' else SALES)+f'\n{SEP}\n├ Всего: {len(names)}\n├ Активных: {n}\n└ Неактивных: {len(names)-n}\n{offline}'
        if page=='sales': text+=f'\n📦 Складов: {len(s.warehouses())}\nПривязок: {len(s.bindings())}\nВ наличии: {sum(w["available"] for w in s.warehouses())}'
        return text,[[(name,'success' if s.enabled(p) else 'danger')] for p,name in names]+tail
    if page in PLUGINS:
        name=PLUGINS[page][0]; today,total=s.stats(page); text=f'{name}\n{SEP}\n├ Статус: {state(s.enabled(page))}\n├ Режим: локальные задачи\n├ Зафиксировано сегодня: {today}\n└ Всего: {total}\n{offline}'
        rows=[[(OFF,'danger') if s.enabled(page) else (ON,'success')]]
        if page=='raise': rows+=[[nav('🕒 Интервал поднятия')]];text+=f'\nИнтервал напоминания: {s.get("raise_interval","не задан")} мин.'
        if page=='review': rows+=[[nav('📝 Настроить ответы')]]
        if page=='delivery': rows+=[[nav(STOCK),nav(BIND)],[nav('📝 Шаблон выдачи')],[nav('📋 Резервы')]];text+=f'\nСкладов: {len(s.warehouses())}\nВ наличии: {sum(w["available"] for w in s.warehouses())}'
        if page=='reminder': rows+=[[nav('🕒 Настроить интервал')],[nav('📝 Шаблон напоминания')]];text+=f'\nИнтервал: {s.get("reminder_interval","не задан")} мин.'
        if page=='support': rows+=[[nav('🕒 Время ожидания')],[nav('📋 Мои обращения')]];text+=f'\nОжидание: {s.get("support_interval","не задано")} мин.'
        if page=='payout': rows+=[[nav('💰 Минимальная сумма')],[nav('💳 Способы вывода')],[nav('📋 История выводов')]];text+=f'\nПорог: {s.get("payout_threshold","не задан")}\nДоступно (локальные сведения): {val("available")}\nСпособ: {s.get("payout_method","не выбран")}\nПереводы не выполняются.'
        return text,rows+tail
    if page=='stocks':
        ws=s.warehouses(); text='📦 Склады\n'+SEP+'\n'+('\n'.join(f'#{w["id"]} {w["name"]} — {w["available"]} доступно, {w["reserved"]} резерв, {w["delivered"]} выдано' for w in ws[:40]) or 'Складов пока нет.')+'\nИмпорт кодов выполняется локально на VPS, не в Telegram.'
        return text,[[nav('➕ Создать склад')],[nav('📋 Мои склады')],[nav('✏️ Переименовать склад')],[('🗑 Удалить склад','danger')]]+tail
    if page=='bindings':
        text=BIND+'\n'+SEP+'\n'+('\n'.join(f'Лот #{b["lot"]} → {b["name"]}' for b in s.bindings()[:50]) or 'Нет привязок.')+'\nПринадлежность лота проверяйте вручную.'
        return text,[[nav('➕ Добавить привязку')],[nav('✏️ Изменить привязку')],[('🗑 Удалить привязку','danger')]]+tail
    if page=='review_templates':
        return '📝 Шаблоны отзывов\n'+SEP+'\n'+'\n'.join(f'{name}: {s.get("review:"+key,"не настроено")[:150]}' for key,name in [('positive','Положительные'),('neutral','Нейтральные'),('negative','Отрицательные')]),[[nav('🟢 Положительные')],[nav('🟡 Нейтральные')],[nav('🔴 Отрицательные')]]+tail
    if page=='methods':
        m=s.get('payout_method');return '💳 Способы вывода\n'+SEP+'\n'+'\n'.join(x+' — '+('🟢 выбран' if m==x else '🔴 не выбран') for x in METHODS)+'\nЛокальные предпочтения. Доступность не подтверждена.', [[(x,'success' if m==x else 'danger')] for x in METHODS]+tail
    if page=='notices':
        return '🔔 Уведомления\n'+SEP+'\n'+ '\n'.join(x+' — '+state(s.get('notice:'+x,True)) for x in NOTICE), [[(x,'success' if s.get('notice:'+x,True) else 'danger')] for x in NOTICE]+tail
    if page=='sleep':
        return SLEEP+'\n'+SEP+'\nСтатус: '+state(s.get('sleep',False))+'\nРасписание: '+str(s.get('sleep_schedule','не настроено'))+'\nЛокальные напоминания приостанавливаются; лоты не изменяются.',[[('☀️ Выключить сейчас','danger') if s.get('sleep',False) else ('🌙 Включить сейчас','success')],[nav('🕒 Расписание')]]+tail
    if page=='reset': return '🗑 Сброс\n'+SEP+'\nСброс статистики сохраняет настройки. Заводской сброс удаляет локальные данные. Полная отвязка выполняется только на VPS.',[[('📊 Сброс статистики','danger')],[('♻️ Заводской сброс','danger')],[('🚫 Полная отвязка','danger')]]+tail
    if page=='gold':
        configured=key_configured(s)
        button='🔑 Заменить ключ' if configured else '➕ Добавить ключ'
        rows=[[(button,'success')]]
        if configured: rows+=[[('🚫 Отключить ключ','danger')]]
        return GOLD+'\n'+SEP+'\n'+status+'\n'+str(live.get('reason','Ключ не настроен.'))+'\nБезопаснее вводить ключ на VPS. Чаты ботов не имеют сквозного шифрования.',rows+tail
    if page=='branding':
        return '🎨 Оформление\nИмя: FunPay • Pilot\nОписание: независимая панель управления.\nАватарку можно установить в BotFather.',[[nav('🎨 Применить имя и описание')]]+tail
    if page=='update':
        remote=s.get('remote_version','не проверено')
        try: available=remote!='не проверено' and updater.update_available(remote)
        except (ValueError,TypeError): remote='не проверено';available=False
        text='🔄 Обновление\nТекущая версия: '+__version__+'\nВерсия GitHub: '+remote+'\n'+updater.status()
        return text,([[('⬇️ Обновить сейчас','success')]] if available else [])+[[nav('🔄 Проверить версию')]]+tail
    if page=='tickets':
        return '📋 Мои обращения\nЛокальные задачи (не отправленные обращения):\n'+ ('\n'.join(t['message'][:160] for t in s.tasks() if t['plugin']=='support') or 'Нет задач.')+'\nhttps://funpay.com/support/ticket',tail
    if page=='history': return '📋 История выводов\nПодтверждённые операции недоступны. Переводы бот не выполняет.',tail
    if page=='reserves': return '📋 Резервы\n'+('\n'.join(f'{r["order_id"]}: {r["qty"]} — {r["state"]}' for r in s.reservations()) or 'Нет резервов.')+'\nРезервирование и подтверждение доставки выполняются на VPS.',tail
    return 'Меню недоступно.',tail

PARENT={'home':'home','settings':'home','plugins':'home','account':'plugins','sales':'plugins','stocks':'delivery','bindings':'delivery','review_templates':'review','methods':'payout','notices':'settings','sleep':'settings','reset':'settings','gold':'settings','branding':'settings','update':'settings','tickets':'support','history':'payout','reserves':'delivery'}
PARENT.update({p:cat for p,(_,cat) in PLUGINS.items()})

class Bot:
    def __init__(self,store,api,admins):
        self.s=store; self.api=api; self.admins=set(admins); self.engine=Engine(store)
        self.pages={};self.pending={};self.messages={};self.key_changed=asyncio.Event()
    async def show(self,uid):
        page=self.pages.get(uid,'home');text,rows=render(self.s,page)
        old=self.messages.get(uid)
        if old:
            try: await self.api.call('deleteMessage',chat_id=uid,message_id=old)
            except TelegramError: pass
        result=await self.api.send(uid,text,rows); self.messages[uid]=result['message_id']
    async def prompt(self,uid,kind,text):
        self.pending[uid]=(kind,time.monotonic()+300)
        await self.api.send(uid,text,[[nav(BACK)]])
    async def input(self,uid,kind,t):
        s=self.s
        if kind=='gold_key':
            save_key(s,t.strip());self.key_changed.set()
            await self.api.send(uid,'Ключ сохранён в зашифрованном виде. Проверяем подключение.')
            await self.show(uid);return
        if kind.startswith('template:'):
            if not 1<=len(t)<=1500: raise ValueError('Шаблон: 1–1500 символов')
            s.set(kind.removeprefix('template:'),t)
        elif kind.endswith('_interval'):
            n=int(t)
            if not 1<=n<=10080: raise ValueError('Введите 1–10080 минут')
            s.set(kind,n)
            if kind=='raise_interval':s.set('raise_due',int(time.time())+n*60)
        elif kind=='warehouse':s.warehouse(t)
        elif kind=='rename':
            w,name=t.split(maxsplit=1);s.rename(int(w),name)
        elif kind=='delete_warehouse':
            if not t.startswith('УДАЛИТЬ '):raise ValueError('Операция отменена')
            s.delete_warehouse(int(t.split()[1]))
        elif kind=='bind':
            lot,w=t.split();s.bind(lot,int(w))
        elif kind=='unbind':s.unbind(t)
        elif kind=='threshold':
            amount,currency=t.split();d=Decimal(amount.replace(',','.'))
            if not d.is_finite() or not 0<d<=Decimal('1000000000') or d!=d.quantize(Decimal('.01')) or not re.fullmatch('[A-Z]{3}',currency):raise ValueError('Пример: 500.00 RUB')
            s.set('payout_threshold',{'minor':int(d*100),'currency':currency})
        elif kind=='schedule':
            start,end,days=t.split();datetime.strptime(start,'%H:%M');datetime.strptime(end,'%H:%M')
            ds=sorted({int(x)-1 for x in days.split(',')})
            if not re.fullmatch(r'\d\d:\d\d',start) or not re.fullmatch(r'\d\d:\d\d',end) or start==end or not ds or any(x<0 or x>6 for x in ds):raise ValueError('Пример: 23:00 07:00 1,2,3,4,5,6,7')
            s.set('sleep_schedule',{'start':start,'end':end,'days':ds})
        elif kind=='reset_stats':
            if t!='СБРОС':raise ValueError('Операция отменена')
            s.reset_stats()
        elif kind=='factory':
            if t!='УДАЛИТЬ ЛОКАЛЬНЫЕ ДАННЫЕ':raise ValueError('Операция отменена')
            await self.prompt(uid,'factory_confirm','Повторное подтверждение: напишите ПОДТВЕРЖДАЮ СБРОС');return
        elif kind=='factory_confirm':
            if t!='ПОДТВЕРЖДАЮ СБРОС':raise ValueError('Операция отменена')
            s.factory_reset();self.pages[uid]='home'
        else: raise ValueError('Неизвестная операция')
        await self.api.send(uid,'✅ Локальные настройки сохранены.')
        await self.show(uid)
    async def handle(self,update):
        m=update.get('message',{});uid=m.get('from',{}).get('id')
        if uid not in self.admins or m.get('chat',{}).get('type')!='private' or m.get('chat',{}).get('id')!=uid:return
        t=m.get('text','');page=self.pages.get(uid,'home')
        if not t:return
        if t=='/start':self.pending.pop(uid,None);self.pages[uid]='home';await self.show(uid);return
        if t==BACK:
            if self.pending.pop(uid,None) is None:self.pages[uid]=PARENT.get(page,'home')
            await self.show(uid);return
        if uid in self.pending:
            kind,until=self.pending.pop(uid)
            if kind=='gold_key':
                try:await self.api.call('deleteMessage',chat_id=uid,message_id=m['message_id'])
                except (TelegramError,KeyError):await self.api.send(uid,'Не удалось удалить сообщение. Удалите его вручную; это не гарантирует уничтожения копий.')
            if time.monotonic()>until:await self.api.send(uid,'Время ввода истекло.');await self.show(uid);return
            try:await self.input(uid,kind,t)
            except (ValueError,InvalidOperation,sqlite3.Error):await self.api.send(uid,'Некорректный ввод или конфликт данных. Повторите действие.');await self.show(uid)
            return
        _,rows=render(self.s,page); allowed={x[0] if isinstance(x,tuple) else x for row in rows for x in row}
        if t not in allowed:await self.show(uid);return
        pages={MENU:'plugins',SETTINGS:'settings',ACCOUNT:'account',SALES:'sales',GOLD:'gold','🎨 Оформление':'branding','🔄 Обновление':'update','🔔 Уведомления':'notices',SLEEP:'sleep','🗑 Сброс':'reset',STOCK:'stocks',BIND:'bindings','📝 Настроить ответы':'review_templates','💳 Способы вывода':'methods','📋 Мои обращения':'tickets','📋 История выводов':'history','📋 Резервы':'reserves','📋 Мои склады':'stocks'}
        pages.update({n:p for p,(n,_) in PLUGINS.items()})
        prompts={'➕ Создать склад':('warehouse','Введите название склада (до 60 символов).'),'✏️ Переименовать склад':('rename','Введите ID склада и новое название.'),'🗑 Удалить склад':('delete_warehouse','Для удаления склада без резервов введите УДАЛИТЬ ID.'),'➕ Добавить привязку':('bind','Введите ID лота и ID склада через пробел.'),'✏️ Изменить привязку':('bind','Введите ID лота и новый ID склада.'),'🗑 Удалить привязку':('unbind','Введите ID лота.'),'🕒 Интервал поднятия':('raise_interval','Интервал локального напоминания, минут.'),'🕒 Настроить интервал':('reminder_interval','Введите интервал в минутах.'),'🕒 Время ожидания':('support_interval','Введите время ожидания в минутах.'),'📝 Шаблон выдачи':('template:delivery_template','Введите шаблон (не отправляйте реальные коды).'),'📝 Шаблон напоминания':('template:reminder_template','Введите шаблон напоминания.'),'🟢 Положительные':('template:review:positive','Введите текст.'),'🟡 Нейтральные':('template:review:neutral','Введите текст.'),'🔴 Отрицательные':('template:review:negative','Введите текст.'),'💰 Минимальная сумма':('threshold','Введите порог и валюту, например 500.00 RUB.'),'🕒 Расписание':('schedule','МСК. Начало конец дни: 23:00 07:00 1,2,3,4,5,6,7'),'📊 Сброс статистики':('reset_stats','Введите СБРОС для подтверждения.'),'♻️ Заводской сброс':('factory','Локальные данные будут удалены. Введите УДАЛИТЬ ЛОКАЛЬНЫЕ ДАННЫЕ.')}
        if t in ('🔄 Обновление','🔄 Проверить версию'):
            self.pages[uid]='update'
            try:self.s.set('remote_version',await asyncio.to_thread(updater.latest_version))
            except (OSError,ValueError):
                self.s.set('remote_version','не проверено');await self.api.send(uid,'GitHub недоступен. Повторите проверку позже.')
        elif t=='⬇️ Обновить сейчас' and page=='update':
            if updater.request_update():await self.api.send(uid,'Запрос принят. Установка, тесты и перезапуск выполняются службой VPS. Результат — в меню обновления.')
            else:await self.api.send(uid,'Запрос уже ожидает обработки.')
        elif t in ('➕ Добавить ключ','🔑 Заменить ключ') and page=='gold':
            await self.prompt(uid,'gold_key','Вводите только новый ключ своего аккаунта. Telegram-боты не имеют сквозного шифрования; безопаснее вводить через VPS. Сообщение будет удалено по возможности. Назад — отмена.');return
        elif t=='🚫 Отключить ключ' and page=='gold':
            self.s.set('funpay_key_cipher','');self.s.set('funpay_live',{'connected':False,'reason':'Ключ отключён.'});self.key_changed.set()
        elif t=='🎨 Применить имя и описание' and page=='branding':
            try:
                await self.api.call('setMyName',name='FunPay • Pilot')
                await self.api.call('setMyDescription',description='Независимая панель управления и мониторинга. Не является официальным ботом FunPay.')
                await self.api.send(uid,'✅ Имя и описание установлены.')
            except TelegramError:
                await self.api.send(uid,'Не удалось завершить оформление. Проверьте настройки в BotFather.')
        elif t in pages:self.pages[uid]=pages[t]
        elif t in (ON,OFF) and page in PLUGINS:self.s.toggle(page)
        elif t in METHODS:self.s.set('payout_method',t)
        elif t in NOTICE:self.s.set('notice:'+t,not self.s.get('notice:'+t,True))
        elif t in ('🌙 Включить сейчас','☀️ Выключить сейчас'):
            self.s.set('sleep_schedule',None);self.s.set('sleep',t.startswith('🌙'))
        elif t in prompts:await self.prompt(uid,*prompts[t]);return
        elif t=='🚫 Полная отвязка':await self.api.send(uid,'Для локального удаления используйте скрипт uninstall.sh на VPS. Действия на FunPay не выполняются.')
        await self.show(uid)
    async def run(self,stop):
        info=await self.api.call('getMe')
        webhook=await self.api.call('getWebhookInfo')
        if webhook.get('url'):raise RuntimeError('Webhook уже настроен; не удалён')
        LOG.info('Telegram подключён: @%s',info.get('username',''))
        offset=self.s.get('telegram_offset',None)
        watch=asyncio.create_task(monitor(self.s,self.api,self.admins,stop,self.key_changed))
        try:
            await self._poll(stop,offset)
        finally:
            watch.cancel()
            await asyncio.gather(watch,return_exceptions=True)
    async def _poll(self,stop,offset):
        while not stop.is_set():
            try:
                self.engine.tick()
                for uid in self.admins:
                    for job in self.engine.due(uid):
                        notice='💸 Средства к выводу' if job['plugin']=='payout' else '🧩 События плагинов'
                        if self.s.get('notice:'+notice,True):await self.api.send(uid,job['message'])
                        self.engine.ack(uid,job['id'])
                params={'timeout':15,'allowed_updates':['message']}
                if offset is not None:params['offset']=offset
                for u in await self.api.call('getUpdates',**params):
                    await self.handle(u);offset=u['update_id']+1;self.s.set('telegram_offset',offset)
            except TelegramError as e:
                LOG.warning('%s',e)
                if '409' in str(e):raise RuntimeError('Уже работает другой экземпляр бота') from None
                await asyncio.sleep(5)
            except (ValueError,sqlite3.Error):LOG.warning('Локальная ошибка обработки данных');await asyncio.sleep(5)
