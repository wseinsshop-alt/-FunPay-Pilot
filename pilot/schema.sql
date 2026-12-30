CREATE TABLE IF NOT EXISTS vault(
    id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, secret BLOB, snapshot TEXT
);
INSERT OR IGNORE INTO vault VALUES(1,0,NULL,NULL);
CREATE TABLE IF NOT EXISTS menus(admin INTEGER PRIMARY KEY, message INTEGER);
CREATE TABLE IF NOT EXISTS runtime(k TEXT PRIMARY KEY, v INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS preferences(
    owner INTEGER NOT NULL, k TEXT NOT NULL, v TEXT NOT NULL, PRIMARY KEY(owner,k)
);
CREATE TABLE IF NOT EXISTS outbox(
    id INTEGER PRIMARY KEY AUTOINCREMENT, admin INTEGER NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS outbox_owner ON outbox(admin,kind);
CREATE TABLE IF NOT EXISTS buyers_orders(
    account TEXT NOT NULL, oid TEXT NOT NULL, state TEXT NOT NULL, first_seen INTEGER NOT NULL,
    updated INTEGER NOT NULL, fresh INTEGER DEFAULT 0, review INTEGER, new_review INTEGER DEFAULT 0,
    disputed INTEGER, delivered INTEGER, buyer TEXT, lot TEXT, qty INTEGER,
    PRIMARY KEY(account,oid)
);
CREATE INDEX IF NOT EXISTS pending_sales ON buyers_orders(account,state,delivered,fresh);
CREATE INDEX IF NOT EXISTS pending_reviews ON buyers_orders(account,new_review);
CREATE TABLE IF NOT EXISTS depots(
    id INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT NOT NULL, name TEXT NOT NULL,
    UNIQUE(account,id)
);
CREATE TABLE IF NOT EXISTS lot_map(
    account TEXT NOT NULL, lot TEXT NOT NULL, depot INTEGER NOT NULL,
    PRIMARY KEY(account,lot), FOREIGN KEY(account,depot) REFERENCES depots(account,id)
);
CREATE INDEX IF NOT EXISTS lot_depot ON lot_map(depot);
CREATE TABLE IF NOT EXISTS units(
    id INTEGER PRIMARY KEY, account TEXT NOT NULL, depot INTEGER NOT NULL, digest TEXT NOT NULL UNIQUE,
    secret BLOB NOT NULL, state TEXT NOT NULL CHECK(state IN ('available','reserved','delivered','retired')),
    oid TEXT, FOREIGN KEY(account,depot) REFERENCES depots(account,id)
);
CREATE INDEX IF NOT EXISTS available_units ON units(depot,state,id);
CREATE INDEX IF NOT EXISTS order_units ON units(account,oid,state);
CREATE TABLE IF NOT EXISTS spent(digest TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS operations(
    id INTEGER PRIMARY KEY AUTOINCREMENT, account TEXT NOT NULL, plugin TEXT NOT NULL,
    subject TEXT NOT NULL, seq INTEGER NOT NULL DEFAULT 1, started INTEGER NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('sending','unknown','done','retired','limited','rejected')),
    ref TEXT, lot TEXT, qty INTEGER, updated INTEGER NOT NULL,
    UNIQUE(account,plugin,subject,seq)
);
CREATE INDEX IF NOT EXISTS recent_ops ON operations(account,plugin,started);
CREATE UNIQUE INDEX IF NOT EXISTS ticket_number ON operations(account,ref) WHERE plugin='support' AND ref IS NOT NULL;
CREATE TABLE IF NOT EXISTS sleep_lots(
    account TEXT NOT NULL, lot TEXT NOT NULL, state TEXT NOT NULL, fingerprint TEXT,
    updated INTEGER NOT NULL, PRIMARY KEY(account,lot)
);
CREATE TABLE IF NOT EXISTS event_keys(
    account TEXT NOT NULL, kind TEXT NOT NULL, event TEXT NOT NULL, ts INTEGER NOT NULL,
    PRIMARY KEY(account,kind,event)
);
CREATE TABLE IF NOT EXISTS legacy_archive(
    account TEXT NOT NULL, kind TEXT NOT NULL, record BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS notice_attempts(
    id INTEGER PRIMARY KEY REFERENCES outbox(id) ON DELETE CASCADE,
    retry_at INTEGER, attempts INTEGER NOT NULL, code INTEGER
);
