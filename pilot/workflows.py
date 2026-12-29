import json,time
from datetime import datetime
from zoneinfo import ZoneInfo

MSK=ZoneInfo('Europe/Moscow')

def review_group(stars):
    if type(stars) is not int or not 1<=stars<=5: raise ValueError('Оценка 1–5')
    return 'positive' if stars>=4 else 'neutral' if stars==3 else 'negative'

def in_window(now,start,end,days):
    t=now.strftime('%H:%M'); day=now.weekday()
    if start==end: return False
    if start<end: return day in days and start<=t<end
    return (day in days and t>=start) or ((day-1)%7 in days and t<end)

class Engine:
    """Persistent local reminders; only administrator-verified, manually entered events.
    No marketplace requests, no automated delivery, no automated financial operation.
    """
    def __init__(self,store): self.s=store
    def tick(self,now=None):
        now=int(time.time() if now is None else now); local=datetime.fromtimestamp(now,MSK)
        with self.s.tx() as c:
            def get(k,d=None):
                r=c.execute('SELECT v FROM settings WHERE k=?',(k,)).fetchone();return json.loads(r[0]) if r else d
            def put(k,v): c.execute('INSERT INTO settings VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v',(k,json.dumps(v,ensure_ascii=False)))
            def task(id,p,due,msg): c.execute('INSERT OR IGNORE INTO tasks(id,plugin,due,message) VALUES(?,?,?,?)',(id,p,due,msg[:3000]))
            schedule=get('sleep_schedule')
            if schedule:
                active=in_window(local,schedule['start'],schedule['end'],schedule['days'])
                prev=get('sleep',False)
                if active!=prev:
                    put('sleep',active);task(f'sleep:{now}:{int(active)}','sleep',now,'Спящий режим: '+('начало' if active else 'окончание')+'. Измените лоты вручную; сайт не изменён.')
            # Explicit manually configured reminder, not a purported platform cooldown.
            interval=get('raise_interval')
            if get('enabled:raise',False) and not get('sleep',False) and interval:
                due=get('raise_due',now+interval*60);put('raise_due',due)
                if now>=due:
                    task(f'raise:{due}','raise',now,'Проверьте доступность поднятия лотов на официальной странице FunPay.');put('raise_due',now+interval*60)
            for r in c.execute('SELECT * FROM events WHERE processed=0 ORDER BY created LIMIT 200').fetchall():
                p=json.loads(r['payload']); eid=r['id']; kind=r['kind']
                if kind=='review' and get('enabled:review',False) and not p.get('answered'):
                    try: group=review_group(p.get('stars'))
                    except ValueError: group=None
                    text=get('review:'+group) if group else None
                    if text: task('review:'+eid,'review',now,'Черновик ответа на отзыв (не опубликован):\n'+text)
                if kind=='paid_order' and get('enabled:delivery',False):
                    task('delivery:'+eid,'delivery',now,'Вручную проверьте оплаченный заказ '+str(p.get('order_id',''))+' и зарезервируйте товар. Автовыдача на сайте недоступна.')
                if kind=='delivered':
                    order=str(p.get('order_id',''))
                    for plugin in ('reminder','support'):
                        minutes=get(plugin+'_interval')
                        if order and get('enabled:'+plugin,False) and minutes:
                            message=('Проверьте статус заказа перед ручным напоминанием. ' if plugin=='reminder' else 'Проверьте статус и правила поддержки перед обращением. ')+order
                            if plugin=='reminder': message+='\n'+get('reminder_template','')
                            task(plugin+':'+order,plugin,r['created']+minutes*60,message)
                if kind in ('confirmed','cancelled','disputed'):
                    order=str(p.get('order_id',''))
                    for plugin in ('reminder','support'):
                        c.execute("UPDATE tasks SET state='cancelled' WHERE id=? AND state='pending'",(plugin+':'+order,))
                # No financial account polling or execution. Only local threshold check on a manually verified snapshot.
                if kind=='balance' and get('enabled:payout',False):
                    threshold=get('payout_threshold');amount=p.get('amount_minor');currency=p.get('currency')
                    if threshold and type(amount) is int and amount>=0 and currency==threshold['currency']:
                        above=amount>=threshold['minor']; flag='payout_above:'+currency
                        if above and not get(flag,False): task('payout:'+eid,'payout',now,'Локально внесённая сумма достигла порога. Проверьте актуальные сведения на официальной странице. Перевод не выполнялся.')
                        put(flag,above)
                c.execute('UPDATE events SET processed=1 WHERE id=?',(eid,))
    def due(self,admin,now=None):
        now=int(time.time() if now is None else now)
        with self.s.tx() as c:
            rows=c.execute("SELECT t.* FROM tasks t LEFT JOIN notices n ON n.task=t.id AND n.admin=? WHERE n.task IS NULL AND t.state='pending' AND t.due<=? ORDER BY t.due LIMIT 100",(admin,now)).fetchall()
            def setting(k,d=False):
                r=c.execute('SELECT v FROM settings WHERE k=?',(k,)).fetchone();return json.loads(r[0]) if r else d
            return [dict(r) for r in rows if r['plugin']=='sleep' or (not setting('sleep') and setting('enabled:'+r['plugin']))][:20]
    def ack(self,admin,task):
        with self.s.tx() as c: c.execute('INSERT OR IGNORE INTO notices VALUES(?,?)',(task,admin))
