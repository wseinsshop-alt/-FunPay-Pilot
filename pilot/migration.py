"""Atomic upgrades of the 0.7 vault and the pre-rewrite 0.6 database."""

import base64
import json
import re
from pathlib import Path

from .errors import InputError

VERSION = 3
LEGACY_TABLES = (
    "settings",
    "warehouses",
    "stock",
    "bindings",
    "reservations",
    "events",
    "tasks",
    "notices",
    "stats",
    "used_codes",
    "order_state",
    "tickets",
    "audit",
    "sessions",
    "profile_rows",
)
NOTICE_NAMES = {
    "confirmed": "closed_order",
    "cancelled": "cancelled_order",
    "disputed": "dispute",
    "unread_chat": "message",
    "updates": "update",
}


def migrate(db, cipher):
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version > VERSION:
        raise InputError("База требует более новой версии Pilot.")
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    legacy = "settings" in tables and "vault" not in tables
    if tables and not legacy and "vault" not in tables:
        raise InputError("Неизвестный формат базы. Файл сохранён без изменений.")
    if legacy and not {"stock", "warehouses", "bindings"}.issubset(tables):
        raise InputError("Неизвестная схема хранилища.")
    if version == VERSION:
        if not {
            "vault",
            "units",
            "operations",
            "preferences",
            "buyers_orders",
            "outbox",
            "notice_attempts",
        }.issubset(tables):
            raise InputError("Неполная схема хранилища.")
        return
    for sql in Path(__file__).with_name("schema.sql").read_text(encoding="utf-8").split(";"):
        if sql.strip():
            db.execute(sql)
    if legacy:
        import_legacy(db, cipher, tables)
    revision, secret, snapshot = db.execute("SELECT revision,secret,snapshot FROM vault").fetchone()
    if secret:
        cipher.decrypt(secret)
    snap = json.loads(snapshot or "{}")
    if snap.get("id"):
        save(db, "last_account", str(snap["id"]))
        for oid, state in snap.get("_orders", {}).items():
            db.execute(
                """INSERT OR IGNORE INTO buyers_orders(account,oid,state,first_seen,updated)
                          VALUES(?,?,?,0,0)""",
                (str(snap["id"]), oid, state),
            )
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise InputError("Повреждены связи в базе.")
    db.execute(f"PRAGMA user_version={VERSION}")


def save(db, key, value, owner=0):
    db.execute(
        "INSERT OR REPLACE INTO preferences VALUES (?,?,?)",
        (owner, key, json.dumps(value, ensure_ascii=False, allow_nan=False)),
    )


def import_legacy(db, cipher, tables):
    """Keep unknown legacy records sealed for recovery, never replay old jobs."""
    prefs = {k: json.loads(v) for k, v in db.execute("SELECT k,v FROM settings")}
    live = prefs.get("funpay_live") or {}
    snapshot = live.get("snapshot") or {}
    account = str(prefs.get("account_id") or snapshot.get("id") or "0")
    if not account.isascii() or not account.isdigit():
        raise InputError("Не удалось определить прежний аккаунт.")
    secret = (prefs.get("funpay_key_cipher") or "").encode("ascii") or None
    if secret:
        cipher.decrypt(secret)
    if account != "0":
        save(db, "last_account", account)
        snapshot["id"] = int(account)
    if not snapshot.get("observed_at") and live.get("checked_at"):
        snapshot["observed_at"] = live["checked_at"]
    db.execute(
        "UPDATE vault SET revision=1,secret=?,snapshot=?", (secret, json.dumps(snapshot) if secret else None)
    )
    if prefs.get("telegram_offset"):
        db.execute("INSERT OR REPLACE INTO runtime VALUES('offset',?)", (int(prefs["telegram_offset"]),))
    if prefs.get("branding_original"):
        save(db, "branding_original", prefs["branding_original"])
    for key, value in prefs.items():
        m = re.fullmatch(r"notice:([1-9]\d{0,15}):([a-z_]+)", key)
        if m:
            save(db, "notice:" + NOTICE_NAMES.get(m[2], m[2]), bool(value), int(m[1]))

    def records(kind, owner):
        if owner == account and kind in tables:
            for row in db.execute(f"SELECT * FROM {kind} ORDER BY rowid"):
                yield list(row)
        elif owner != account and "profile_rows" in tables:
            for (blob,) in db.execute(
                "SELECT payload FROM profile_rows WHERE account=? AND entity=? ORDER BY rowid", (owner, kind)
            ):
                yield json.loads(cipher.decrypt(blob))

    owners = {account}
    if "profile_rows" in tables:
        owners.update(str(r[0]) for r in db.execute("SELECT DISTINCT account FROM profile_rows"))
    for owner in sorted(owners):
        scope = f"fp:{owner}:"
        settings = prefs if owner == account else {k: json.loads(v) for k, v in records("settings", owner)}
        for key, value in settings.items():
            if key.startswith(
                ("review:", "enabled:", "raise_", "delivery_", "support_", "reminder_", "payout_")
            ):
                save(db, scope + key, value)
        if owner == account:
            if "sleep_schedule" in settings:
                save(db, "schedule", settings["sleep_schedule"])
            if settings.get("sleep") and not settings.get("sleep_schedule"):
                save(db, "sleep_override", {"baseline": False, "active": True})
        for stars, group in enumerate(("negative", "negative", "neutral", "positive", "positive"), 1):
            if text := settings.get("review:" + group):
                save(db, scope + "review:" + str(stars), text)
        threshold = settings.get("payout_threshold")
        if isinstance(threshold, dict) and type(threshold.get("minor")) is int:
            amount = threshold["minor"]
            save(
                db,
                scope + "payout_threshold",
                {"currency": threshold["currency"], "amount": f"{amount // 100}.{amount % 100:02d}"},
            )
        mapping = {}
        for old_id, name in records("warehouses", owner):
            mapping[old_id] = db.execute(
                "INSERT INTO depots(account,name) VALUES(?,?)", (owner, name)
            ).lastrowid
        for lot, old_id in records("bindings", owner):
            db.execute("INSERT INTO lot_map VALUES(?,?,?)", (owner, str(lot), mapping[old_id]))
        for _, old_id, digest, token, state, oid in records("stock", owner):
            if isinstance(token, str):
                token = base64.b64decode(token, validate=True)
            cipher.decrypt(token)
            db.execute(
                "INSERT INTO units(account,depot,digest,secret,state,oid) VALUES(?,?,?,?,?,?)",
                (owner, mapping[old_id], digest, token, state, oid),
            )
        for (digest,) in records("used_codes", owner):
            db.execute("INSERT OR IGNORE INTO spent VALUES(?)", (digest,))
        for oid, status, stamp in records("order_state", owner):
            db.execute(
                """INSERT OR IGNORE INTO buyers_orders(account,oid,state,first_seen,updated,delivered)
                          VALUES(?,?,?,?,?,?)""",
                (owner, oid, status, stamp, stamp, stamp if status == "delivered" else None),
            )

        def operation(plugin, oid, stamp, status, ref=None, lot=None, qty=None, *, account_id=owner):
            db.execute(
                """INSERT OR IGNORE INTO operations
                (account,plugin,subject,started,state,updated,ref,lot,qty) VALUES(?,?,?,?,?,?,?,?,?)""",
                (account_id, plugin, oid, stamp, status, stamp, ref, lot, qty),
            )

        for oid, lot, qty, state, stamp in records("reservations", owner):
            result = {"delivered": "done", "retired": "retired", "cancelled": "retired"}.get(state, "unknown")
            operation("delivery", oid, stamp, result, lot=lot, qty=qty)
        for oid, ref, status, _created, updated in records("tickets", owner):
            operation("support", oid, updated, "done" if ref else "unknown", ref=ref)
            if ref:
                save(db, scope + "ticket:" + str(oid), status)
        for task, plugin, due, _, state in records("tasks", owner):
            if plugin in ("reminder", "support") and state in ("sending", "unknown", "done"):
                operation(plugin, task.split(":")[-1], due, "done" if state == "done" else "unknown")
        for kind in ("events", "stats", "audit", "tasks", "settings", "notices", "sessions"):
            for row in records(kind, owner):
                if kind == "settings" and row[0] in {"funpay_key_cipher", "funpay_live", "telegram_offset"}:
                    continue
                db.execute(
                    "INSERT INTO legacy_archive VALUES(?,?,?)",
                    (owner, kind, cipher.encrypt(json.dumps(row).encode())),
                )
    # The original is held in the installer's pre-migration backup.
    for table in ("stock", "bindings", *LEGACY_TABLES):
        if table in tables:
            db.execute(f"DROP TABLE IF EXISTS {table}")
