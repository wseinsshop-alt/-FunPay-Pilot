"""Stage-one credential vault. The previous database is deliberately not opened."""
import json
import os
import sqlite3
from pathlib import Path
from cryptography.fernet import Fernet
class Store:
    def __init__(self, path, key):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.path.is_symlink(): raise ValueError("Недопустимый путь.")
        fd = os.open(self.path, os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        os.close(fd)
        self.path.chmod(0o600)
        self.cipher = Fernet(key)
        with sqlite3.connect(self.path) as c:
            c.execute("CREATE TABLE IF NOT EXISTS vault(id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, secret BLOB, snapshot TEXT)")
            c.execute("INSERT OR IGNORE INTO vault VALUES(1,0,NULL,NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS menus(admin INTEGER PRIMARY KEY, message INTEGER)")
            c.execute("CREATE TABLE IF NOT EXISTS runtime(k TEXT PRIMARY KEY, v INTEGER NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS preferences(owner INTEGER NOT NULL,k TEXT NOT NULL,v TEXT NOT NULL,PRIMARY KEY(owner,k))")
            c.execute("CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY AUTOINCREMENT,admin INTEGER NOT NULL,kind TEXT NOT NULL,text TEXT NOT NULL)")
    def read(self):
        with sqlite3.connect(self.path) as c:
            revision,secret,snapshot = c.execute("SELECT revision,secret,snapshot FROM vault WHERE id=1").fetchone()
        return revision, self.cipher.decrypt(secret).decode() if secret else "", json.loads(snapshot) if snapshot else {}
    def configured(self):
        with sqlite3.connect(self.path) as c:
            return c.execute("SELECT secret IS NOT NULL FROM vault WHERE id=1").fetchone()[0] == 1
    def connect(self, revision, key, snap):
        with sqlite3.connect(self.path) as c:
            ok = c.execute("UPDATE vault SET revision=revision+1,secret=?,snapshot=? WHERE id=1 AND revision=?",
                           (self.cipher.encrypt(key.encode()),json.dumps(snap,ensure_ascii=False),revision)).rowcount==1
            if ok:
                c.execute("DELETE FROM outbox")
            return ok
    def refresh(self, revision, snap, events=(), admins=()):
        with sqlite3.connect(self.path) as c:
            ok = c.execute("UPDATE vault SET snapshot=? WHERE id=1 AND revision=? AND secret IS NOT NULL",
                           (json.dumps(snap,ensure_ascii=False),revision)).rowcount==1
            if ok:
                self._enqueue(c, events, admins)
            return ok
    def disconnect(self):
        with sqlite3.connect(self.path) as c:
            c.execute("UPDATE vault SET revision=revision+1,secret=NULL,snapshot=NULL WHERE id=1")
            c.execute("DELETE FROM outbox")
    def menu(self, admin):
        with sqlite3.connect(self.path) as c:
            row=c.execute("SELECT message FROM menus WHERE admin=?",(admin,)).fetchone()
            return row[0] if row else None
    def save_menu(self, admin, message):
        with sqlite3.connect(self.path) as c:
            c.execute("INSERT INTO menus VALUES(?,?) ON CONFLICT(admin) DO UPDATE SET message=excluded.message",(admin,message))
    def offset(self, value=None):
        with sqlite3.connect(self.path) as c:
            if value is not None:
                c.execute("INSERT INTO runtime VALUES('offset',?) ON CONFLICT(k) DO UPDATE SET v=max(v,excluded.v)",(value,))
            row=c.execute("SELECT v FROM runtime WHERE k='offset'").fetchone()
            return row[0] if row else 0


    def get(self, k, default=None, owner=0):
        with sqlite3.connect(self.path) as c:
            row = c.execute("SELECT v FROM preferences WHERE owner=? AND k=?", (owner,k)).fetchone()
            return json.loads(row[0]) if row else default

    def set(self, k, value, owner=0):
        with sqlite3.connect(self.path) as c:
            c.execute("INSERT INTO preferences VALUES(?,?,?) ON CONFLICT(owner,k) DO UPDATE SET v=excluded.v",
                      (owner,k,json.dumps(value,ensure_ascii=False)))

    def notice(self, uid, kind):
        return self.get("notice:"+kind, True, uid) is True

    def notice_preferences(self, uid):
        with sqlite3.connect(self.path) as c:
            rows=c.execute("SELECT k,v FROM preferences WHERE owner=? AND k LIKE 'notice:%'",(uid,)).fetchall()
        return {k.removeprefix("notice:"):json.loads(v) is True for k,v in rows}

    def set_notices(self, uid, kinds, value):
        with sqlite3.connect(self.path) as c:
            for kind in kinds:
                c.execute("INSERT INTO preferences VALUES(?,?,?) ON CONFLICT(owner,k) DO UPDATE SET v=excluded.v",
                          (uid,"notice:"+kind,json.dumps(bool(value))))
                if not value:
                    c.execute("DELETE FROM outbox WHERE admin=? AND kind=?", (uid,kind))

    def _enqueue(self, c, events, admins):
        from .settings import NOTICES, UNAVAILABLE
        for kind, text in events:
            if kind not in NOTICES or kind in UNAVAILABLE:
                continue
            for uid in admins:
                row = c.execute("SELECT v FROM preferences WHERE owner=? AND k=?",(uid,"notice:"+kind)).fetchone()
                if row and json.loads(row[0]) is not True:
                    continue
                count = c.execute("SELECT count(*) FROM outbox WHERE admin=?",(uid,)).fetchone()[0]
                if count < 100:
                    c.execute("INSERT INTO outbox(admin,kind,text) VALUES(?,?,?)",(uid,kind,text[:1000]))

    def enqueue(self, events, admins):
        with sqlite3.connect(self.path) as c:
            self._enqueue(c, events, admins)

    def claim(self):
        # At-most-once attempt: after an ambiguous send, never replay automatically.
        with sqlite3.connect(self.path) as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT id,admin,kind,text FROM outbox ORDER BY id LIMIT 1").fetchone()
            if row:
                c.execute("DELETE FROM outbox WHERE id=?", (row[0],))
                return row[1:]
        return None

    def count_notice(self):
        with sqlite3.connect(self.path) as c:
            c.execute("INSERT INTO runtime VALUES('notices_sent',1) ON CONFLICT(k) DO UPDATE SET v=v+1")

    def notice_count(self):
        with sqlite3.connect(self.path) as c:
            row=c.execute("SELECT v FROM runtime WHERE k='notices_sent'").fetchone()
            return row[0] if row else 0

    def reset_stats(self):
        with sqlite3.connect(self.path) as c:
            c.execute("DELETE FROM runtime WHERE k='notices_sent'")

    def factory_reset(self):
        with sqlite3.connect(self.path) as c:
            c.execute("PRAGMA secure_delete=ON")
            c.execute("UPDATE vault SET revision=revision+1,secret=NULL,snapshot=NULL WHERE id=1")
            c.execute("DELETE FROM outbox")
            c.execute("DELETE FROM preferences")
            c.execute("DELETE FROM runtime WHERE k!='offset'")
