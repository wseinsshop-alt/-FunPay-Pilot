import hashlib, hmac, json, os, sqlite3, time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from cryptography.fernet import Fernet

PLUGINS = {
    'raise': ('🚀 Автоподнятие лотов', 'account'),
    'review': ('⭐ Автоответ на отзывы', 'account'),
    'delivery': ('📦 Автовыдача', 'sales'),
    'reminder': ('⏳ Автонапоминание', 'account'),
    'support': ('🎫 Автообращение', 'account'),
    'payout': ('💸 Автовывод', 'account'),
}
NOTICE = ['📦 Новый заказ','✅ Завершение заказа','❌ Отмена заказа','⚖️ Открытие спора','💬 Новое сообщение','⭐ Новый отзыв','📉 Изменение рейтинга','💰 Изменение баланса','💸 Средства к выводу','🧩 События плагинов','🔄 Обновления бота','⚠️ Ошибки системы','🔑 Ошибка Golden Key']

class Store:
    def __init__(self, path, key):
        self.path = Path(path); self.path.parent.mkdir(parents=True, exist_ok=True)
        self.key = key; self.cipher = Fernet(key)
        with self.tx() as c:
            c.executescript('''
            CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS warehouses(id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
            CREATE TABLE IF NOT EXISTS stock(id INTEGER PRIMARY KEY, warehouse INTEGER NOT NULL REFERENCES warehouses(id), digest TEXT NOT NULL UNIQUE, secret BLOB NOT NULL, state TEXT NOT NULL DEFAULT 'available' CHECK(state IN ('available','reserved','delivered')), order_id TEXT);
            CREATE TABLE IF NOT EXISTS bindings(lot TEXT PRIMARY KEY, warehouse INTEGER NOT NULL REFERENCES warehouses(id));
            CREATE TABLE IF NOT EXISTS reservations(order_id TEXT PRIMARY KEY, lot TEXT NOT NULL, qty INTEGER NOT NULL, state TEXT NOT NULL, created INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS events(id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL, created INTEGER NOT NULL, processed INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, plugin TEXT NOT NULL, due INTEGER NOT NULL, message TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending');
            CREATE TABLE IF NOT EXISTS notices(task TEXT NOT NULL, admin INTEGER NOT NULL, PRIMARY KEY(task,admin));
            CREATE TABLE IF NOT EXISTS stats(plugin TEXT NOT NULL, item TEXT NOT NULL, ts INTEGER NOT NULL, PRIMARY KEY(plugin,item));
            ''')
    @contextmanager
    def tx(self):
        c=sqlite3.connect(self.path,timeout=10,isolation_level=None); c.row_factory=sqlite3.Row
        try:
            c.execute('PRAGMA foreign_keys=ON'); c.execute('PRAGMA busy_timeout=10000'); c.execute('PRAGMA journal_mode=WAL'); c.execute('BEGIN IMMEDIATE')
            yield c
            if c.in_transaction: c.commit()
        except BaseException:
            if c.in_transaction: c.rollback()
            raise
        finally: c.close()
    def get(self,k,default=None):
        with self.tx() as c:
            r=c.execute('SELECT v FROM settings WHERE k=?',(k,)).fetchone(); return json.loads(r[0]) if r else default
    def set(self,k,v):
        with self.tx() as c: c.execute('INSERT INTO settings VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v',(k,json.dumps(v,ensure_ascii=False)))
    def enabled(self,p): return bool(self.get('enabled:'+p,False))
    def toggle(self,p):
        if p not in PLUGINS: raise ValueError('Неизвестный плагин')
        with self.tx() as c:
            r=c.execute('SELECT v FROM settings WHERE k=?',('enabled:'+p,)).fetchone(); v=not (json.loads(r[0]) if r else False)
            c.execute('INSERT INTO settings VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v',('enabled:'+p,json.dumps(v))); return v
    def warehouse(self,name):
        name=name.strip()
        if not 1<=len(name)<=60 or any(ord(x)<32 for x in name): raise ValueError('Название: 1–60 символов')
        with self.tx() as c: return c.execute('INSERT INTO warehouses(name) VALUES(?)',(name,)).lastrowid
    def warehouses(self):
        with self.tx() as c: return [dict(r) for r in c.execute("SELECT w.id,w.name,count(CASE WHEN s.state='available' THEN 1 END) available,count(CASE WHEN s.state='reserved' THEN 1 END) reserved,count(CASE WHEN s.state='delivered' THEN 1 END) delivered FROM warehouses w LEFT JOIN stock s ON s.warehouse=w.id GROUP BY w.id ORDER BY w.id")]
    def rename(self,w,name):
        if not 1<=len(name.strip())<=60 or any(ord(x)<32 for x in name): raise ValueError('Недопустимое название')
        with self.tx() as c: c.execute('UPDATE warehouses SET name=? WHERE id=?',(name.strip(),w))
    def delete_warehouse(self,w):
        with self.tx() as c:
            if c.execute("SELECT 1 FROM stock WHERE warehouse=? AND state!='available'",(w,)).fetchone(): raise ValueError('Нельзя удалить склад с резервами или историей выдачи')
            c.execute('DELETE FROM bindings WHERE warehouse=?',(w,));c.execute('DELETE FROM stock WHERE warehouse=?',(w,));c.execute('DELETE FROM warehouses WHERE id=?',(w,))
    @staticmethod
    def parse_codes(raw):
        if len(raw)>1_000_000: raise ValueError('Максимум 1 МБ')
        try: lines=raw.decode('utf-8-sig').splitlines()
        except UnicodeDecodeError: raise ValueError('Требуется UTF-8') from None
        lines=[s for s in lines if s.strip()]
        if not lines or len(lines)>5000: raise ValueError('Нужно 1–5000 непустых строк')
        # Only codes, not passwords/account lists. Preserve meaningful characters.
        if any(len(s)>256 or any(ord(ch)<32 for ch in s) or ':' in s or '\t' in s for s in lines): raise ValueError('Допустимы только отдельные лицензионные коды без пар логин:пароль')
        return lines
    def import_codes(self,w,raw):
        codes=self.parse_codes(raw); added=0
        with self.tx() as c:
            if not c.execute('SELECT 1 FROM warehouses WHERE id=?',(w,)).fetchone(): raise ValueError('Склад не найден')
            for code in codes:
                b=code.encode(); digest=hmac.new(self.key,b,hashlib.sha256).hexdigest()
                added+=c.execute('INSERT OR IGNORE INTO stock(warehouse,digest,secret) VALUES(?,?,?)',(w,digest,self.cipher.encrypt(b))).rowcount
        return added,len(codes)-added
    def bind(self,lot,w):
        if not lot.isascii() or not lot.isdigit() or len(lot)>20: raise ValueError('ID лота — 1–20 цифр')
        with self.tx() as c: c.execute('INSERT INTO bindings VALUES(?,?) ON CONFLICT(lot) DO UPDATE SET warehouse=excluded.warehouse',(lot,w))
    def unbind(self,lot):
        with self.tx() as c: c.execute('DELETE FROM bindings WHERE lot=?',(lot,))
    def bindings(self):
        with self.tx() as c: return [dict(r) for r in c.execute('SELECT b.lot,w.name,w.id FROM bindings b JOIN warehouses w ON w.id=b.warehouse ORDER BY b.lot')]
    def reserve(self,order,lot,qty):
        if not order or len(order)>64 or not 1<=qty<=100: raise ValueError('Некорректный заказ')
        with self.tx() as c:
            r=c.execute('SELECT lot,qty,state FROM reservations WHERE order_id=?',(order,)).fetchone()
            if r:
                if (r['lot'],r['qty'])!=(lot,qty): raise ValueError('Заказ уже существует с другими параметрами')
                return False
            r=c.execute('SELECT warehouse FROM bindings WHERE lot=?',(lot,)).fetchone()
            if not r: raise ValueError('Нет привязки')
            ids=[x[0] for x in c.execute("SELECT id FROM stock WHERE warehouse=? AND state='available' ORDER BY id LIMIT ?",(r[0],qty))]
            if len(ids)!=qty: raise ValueError('Недостаточно товара; ничего не зарезервировано')
            c.execute('INSERT INTO reservations VALUES(?,?,?,?,?)',(order,lot,qty,'reserved',int(time.time())))
            c.executemany("UPDATE stock SET state='reserved',order_id=? WHERE id=?",[(order,i) for i in ids]); return True
    def reservations(self):
        with self.tx() as c: return [dict(r) for r in c.execute('SELECT * FROM reservations ORDER BY created DESC LIMIT 50')]
    def record_delivery(self,order):
        with self.tx() as c:
            n=c.execute("UPDATE reservations SET state='delivered' WHERE order_id=? AND state='reserved'",(order,)).rowcount
            if n:
                c.execute("UPDATE stock SET state='delivered' WHERE order_id=? AND state='reserved'",(order,));c.execute('INSERT OR IGNORE INTO stats VALUES(?,?,?)',('delivery',order,int(time.time())))
            return bool(n)
    def get_reserved_codes(self,order):
        with self.tx() as c: return [self.cipher.decrypt(r[0]).decode() for r in c.execute("SELECT secret FROM stock WHERE order_id=? AND state='reserved' ORDER BY id",(order,))]
    def put_event(self,event,kind,payload):
        if not isinstance(payload,dict) or not 1<=len(event)<=128: raise ValueError('Некорректное событие')
        with self.tx() as c: return bool(c.execute('INSERT OR IGNORE INTO events(id,kind,payload,created) VALUES(?,?,?,?)',(event,kind,json.dumps(payload,ensure_ascii=False),int(time.time()))).rowcount)
    def tasks(self):
        with self.tx() as c: return [dict(r) for r in c.execute('SELECT * FROM tasks ORDER BY due DESC LIMIT 50')]
    def stats(self,p):
        from zoneinfo import ZoneInfo
        now=datetime.now(ZoneInfo('Europe/Moscow')); start=int(now.replace(hour=0,minute=0,second=0,microsecond=0).timestamp()); epoch=int(self.get('stats_epoch',0))
        with self.tx() as c:
            return tuple(c.execute('SELECT count(CASE WHEN ts>=? THEN 1 END),count(*) FROM stats WHERE plugin=? AND ts>=?',(max(start,epoch),p,epoch)).fetchone())
    def reset_stats(self): self.set('stats_epoch',int(time.time())+1)
    def factory_reset(self):
        with self.tx() as c:
            if c.execute("SELECT 1 FROM reservations WHERE state='reserved'").fetchone(): raise ValueError('Сначала завершите резервы вручную')
            for table in ('notices','tasks','events','stats','bindings','stock','reservations','warehouses','settings'): c.execute('DELETE FROM '+table)
    def backup(self,dest):
        dest=Path(dest);dest.parent.mkdir(parents=True,exist_ok=True)
        fd=os.open(dest,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600);os.close(fd)
        with sqlite3.connect(self.path) as source, sqlite3.connect(dest) as target: source.backup(target)

def load_key(path):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    if not path.exists():
        try:
            fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
            with os.fdopen(fd,'wb') as f: f.write(Fernet.generate_key())
        except FileExistsError: pass
    return path.read_bytes().strip()
