import argparse
import asyncio
import fcntl
import json
import logging
import os
import re
import signal
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from decimal import Decimal, InvalidOperation
from .store import Store, load_key
from .bot import Bot
from .telegram import Telegram, TelegramError


def open_store():
    root=Path(os.environ.get('PILOT_DATA','./data')).resolve()
    root.mkdir(parents=True,exist_ok=True,mode=0o700)
    return Store(root/'pilot.sqlite3',load_key(root/'stock.key')),root


def snapshot(path):
    if path.stat().st_size>32768:raise ValueError('Файл слишком большой')
    v=json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(v,dict) or set(v)-{'account','rating','balance','available','currency','active','completed','cancelled','observed_at'}:raise ValueError('Неизвестные поля')
    if not isinstance(v.get('account'),str) or not 1<=len(v['account'])<=80:raise ValueError('Введите ник аккаунта')
    if not isinstance(v.get('currency'),str) or not re.fullmatch('[A-Z]{3}',v['currency']):raise ValueError('Неверная валюта')
    for key in ('balance','available','rating'):
        if key in v:
            if type(v[key]) not in (int,float,str):raise ValueError('Неверная сумма или рейтинг')
            d=Decimal(str(v[key]))
            if not d.is_finite() or not 0<=d<=Decimal('1000000000') or (key=='rating' and d>5):raise ValueError('Неверная сумма или рейтинг')
            v[key]=str(d)
    for key in ('active','completed','cancelled'):
        if key in v and (type(v[key]) is not int or not 0<=v[key]<=10**9):raise ValueError('Неверное количество заказов')
    if all(k in v for k in ('active','completed','cancelled')):v['total']=sum(v[k] for k in ('active','completed','cancelled'))
    date=datetime.fromisoformat(v['observed_at'])
    if date.tzinfo is None or date.timestamp()>time.time()+60:raise ValueError('Некорректное время снимка')
    v['observed_at']=date.astimezone(timezone.utc).isoformat(); return v


def event_payload(kind,raw):
    p=json.loads(raw)
    if not isinstance(p,dict):raise ValueError('Ожидается JSON-объект')
    if kind=='review':
        if set(p)-{'stars','answered'} or type(p.get('stars')) is not int or not 1<=p['stars']<=5 or type(p.get('answered',False)) is not bool:raise ValueError('Неверная оценка')
    elif kind=='balance':
        if set(p)!={'amount_minor','currency'} or type(p['amount_minor']) is not int or not 0<=p['amount_minor']<=10**11 or not isinstance(p['currency'],str) or not re.fullmatch('[A-Z]{3}',p['currency']):raise ValueError('Неверная сумма')
    elif kind in ('paid_order','delivered','confirmed','cancelled','disputed'):
        if set(p)!={'order_id'} or not isinstance(p['order_id'],str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',p['order_id']):raise ValueError('Неверный ID заказа')
    else:raise ValueError('Неизвестный тип события')
    return p


async def start(store,root):
    admins=set()
    for value in os.environ.get('PILOT_ADMINS','').split(','):
        if not re.fullmatch(r'[1-9][0-9]{0,15}',value.strip()):raise ValueError('PILOT_ADMINS: укажите Telegram ID через запятую')
        admins.add(int(value))
    if not admins or len(admins)>20:raise ValueError('Укажите от 1 до 20 администраторов')
    api=Telegram(os.environ.get('PILOT_TOKEN',''));stop=asyncio.Event();loop=asyncio.get_running_loop()
    for sig in (signal.SIGINT,signal.SIGTERM):loop.add_signal_handler(sig,stop.set)
    with open(root/'bot.lock','a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise ValueError('Бот уже запущен') from None
        await Bot(store,api,admins).run(stop)


def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
    p=argparse.ArgumentParser(description='FunPay Pilot — локальная панель')
    sub=p.add_subparsers(dest='cmd',required=True)
    sub.add_parser('run'); sub.add_parser('check')
    imp=sub.add_parser('import-codes');imp.add_argument('warehouse',type=int);imp.add_argument('file',type=Path)
    stock=sub.add_parser('create-warehouse');stock.add_argument('name')
    bind=sub.add_parser('bind');bind.add_argument('lot');bind.add_argument('warehouse',type=int)
    reserve=sub.add_parser('reserve');reserve.add_argument('order');reserve.add_argument('lot');reserve.add_argument('qty',type=int)
    codes=sub.add_parser('reserved-codes');codes.add_argument('order')
    delivery=sub.add_parser('record-delivery');delivery.add_argument('order')
    ev=sub.add_parser('event');ev.add_argument('id');ev.add_argument('kind');ev.add_argument('file',type=Path)
    snap=sub.add_parser('snapshot');snap.add_argument('file',type=Path)
    b=sub.add_parser('backup');b.add_argument('file',type=Path)
    args=p.parse_args()
    try:
        s,root=open_store()
        if args.cmd=='run':asyncio.run(start(s,root))
        elif args.cmd=='check':print('SQLite и ключ склада: OK. FunPay не подключён.')
        elif args.cmd=='create-warehouse':print('ID склада:',s.warehouse(args.name))
        elif args.cmd=='import-codes':
            if args.file.stat().st_size>1_000_000:raise ValueError('Файл слишком большой')
            print('Добавлено, дубликатов:',*s.import_codes(args.warehouse,args.file.read_bytes()))
        elif args.cmd=='bind':s.bind(args.lot,args.warehouse);print('Локальная привязка сохранена')
        elif args.cmd=='reserve':print('Зарезервировано' if s.reserve(args.order,args.lot,args.qty) else 'Резерв уже существует')
        elif args.cmd=='reserved-codes':
            if not sys.stdout.isatty():raise ValueError('Просмотр кодов разрешён только в локальном интерактивном терминале')
            for code in s.get_reserved_codes(args.order):print(code)
        elif args.cmd=='record-delivery':
            if not s.record_delivery(args.order):raise ValueError('Нет открытого резерва')
            s.put_event('delivered:'+args.order,'delivered',{'order_id':args.order});print('Локальная отметка доставки сохранена')
        elif args.cmd=='event':
            if args.file.stat().st_size>8192:raise ValueError('Файл слишком большой')
            print('Принято' if s.put_event(args.id,args.kind,event_payload(args.kind,args.file.read_text(encoding='utf-8'))) else 'Дубликат')
        elif args.cmd=='snapshot':
            v=snapshot(args.file);old=s.get('snapshot',{})
            if old and (old.get('account')!=v['account'] or old['observed_at']>v['observed_at']):raise ValueError('Другой аккаунт или устаревшие данные')
            s.set('snapshot',v);print('Локальный снимок сохранён; сайт не подключён')
        elif args.cmd=='backup':s.backup(args.file);print('Резервная копия создана (ключ хранится отдельно)')
        return 0
    except (ValueError,KeyError,OSError,RuntimeError,TelegramError,InvalidOperation) as e:
        # Never print arbitrary JSON, filesystem secrets, or Telegram URLs.
        print('Ошибка выполнения. Проверьте конфигурацию, формат данных и доступность службы.',file=sys.stderr)
        return 1
    except Exception:
        logging.error('Непредвиденная локальная ошибка; данные и ключи скрыты')
        return 1

if __name__=='__main__':raise SystemExit(main())
