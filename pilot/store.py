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
    def read(self):
        with sqlite3.connect(self.path) as c:
            revision,secret,snapshot = c.execute("SELECT revision,secret,snapshot FROM vault WHERE id=1").fetchone()
        return revision, self.cipher.decrypt(secret).decode() if secret else "", json.loads(snapshot) if snapshot else {}
    def configured(self):
        with sqlite3.connect(self.path) as c:
            return c.execute("SELECT secret IS NOT NULL FROM vault WHERE id=1").fetchone()[0] == 1
    def connect(self, revision, key, snap):
        with sqlite3.connect(self.path) as c:
            return c.execute("UPDATE vault SET revision=revision+1,secret=?,snapshot=? WHERE id=1 AND revision=?",
                             (self.cipher.encrypt(key.encode()),json.dumps(snap,ensure_ascii=False),revision)).rowcount==1
    def refresh(self, revision, snap):
        with sqlite3.connect(self.path) as c:
            return c.execute("UPDATE vault SET snapshot=? WHERE id=1 AND revision=? AND secret IS NOT NULL",
                             (json.dumps(snap,ensure_ascii=False),revision)).rowcount==1
    def disconnect(self):
        with sqlite3.connect(self.path) as c:
            c.execute("UPDATE vault SET revision=revision+1,secret=NULL,snapshot=NULL WHERE id=1")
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
