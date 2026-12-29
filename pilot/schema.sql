-- Version 1 accepts all original 0.4 tables without dropping data.
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS warehouses(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS stock(
    id INTEGER PRIMARY KEY, warehouse INTEGER NOT NULL REFERENCES warehouses(id),
    digest TEXT NOT NULL UNIQUE, secret BLOB NOT NULL,
    state TEXT NOT NULL DEFAULT 'available' CHECK(state IN ('available','reserved','delivered')), order_id TEXT
);
CREATE TABLE IF NOT EXISTS bindings(lot TEXT PRIMARY KEY, warehouse INTEGER NOT NULL REFERENCES warehouses(id));
CREATE TABLE IF NOT EXISTS reservations(
    order_id TEXT PRIMARY KEY, lot TEXT NOT NULL, qty INTEGER NOT NULL,
    state TEXT NOT NULL, created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS events(
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL,
    created INTEGER NOT NULL, processed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tasks(
    id TEXT PRIMARY KEY, plugin TEXT NOT NULL, due INTEGER NOT NULL,
    message TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending'
);
CREATE TABLE IF NOT EXISTS notices(task TEXT NOT NULL, admin INTEGER NOT NULL, PRIMARY KEY(task,admin));
CREATE TABLE IF NOT EXISTS stats(plugin TEXT NOT NULL, item TEXT NOT NULL, ts INTEGER NOT NULL, PRIMARY KEY(plugin,item));
CREATE TABLE IF NOT EXISTS used_codes(digest TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS order_state(
    order_id TEXT PRIMARY KEY, status TEXT NOT NULL, updated INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS tickets(
    order_id TEXT PRIMARY KEY, external_id TEXT UNIQUE,
    status TEXT NOT NULL, created INTEGER NOT NULL, updated INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS audit(
    id INTEGER PRIMARY KEY, order_id TEXT NOT NULL, action TEXT NOT NULL, ts INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS profile_rows(
    account INTEGER NOT NULL, entity TEXT NOT NULL, payload BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions(
    admin INTEGER PRIMARY KEY, message INTEGER, page TEXT NOT NULL, last_input INTEGER
);
CREATE INDEX IF NOT EXISTS idx_stock ON stock(warehouse,state,id);
CREATE INDEX IF NOT EXISTS idx_stock_orders ON stock(order_id,state);
CREATE INDEX IF NOT EXISTS idx_events ON events(processed,created);
CREATE INDEX IF NOT EXISTS idx_due ON tasks(state,due);
CREATE INDEX IF NOT EXISTS idx_profile ON profile_rows(account,entity);
CREATE INDEX IF NOT EXISTS idx_stats ON stats(plugin,ts);
