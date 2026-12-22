"""SQLite memory. The approval rule is also enforced here, by triggers."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
  id INTEGER PRIMARY KEY, run_date TEXT NOT NULL, data_dir TEXT, input_hash TEXT,
  status TEXT NOT NULL, started_at TEXT, finished_at TEXT, counts TEXT, usage TEXT, cost_usd REAL);
CREATE TABLE IF NOT EXISTS items(
  item_id TEXT PRIMARY KEY, data TEXT NOT NULL, price TEXT, status TEXT,
  flagged INTEGER NOT NULL DEFAULT 0, first_run INTEGER, last_run INTEGER);
CREATE TABLE IF NOT EXISTS ads(
  id INTEGER PRIMARY KEY, item_id TEXT NOT NULL, channel TEXT NOT NULL, version INTEGER NOT NULL,
  status TEXT NOT NULL CHECK(status IN ('live','superseded','taken_down')),
  queue_id INTEGER, price TEXT, published_at TEXT, ended_at TEXT, end_reason TEXT);
CREATE TABLE IF NOT EXISTS queue(
  id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('ad','email','takedown')),
  item_ids TEXT NOT NULL, channel TEXT, recipient TEXT, payload TEXT NOT NULL,
  reason TEXT NOT NULL, flags TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL CHECK(status IN ('pending','approved','rejected','withdrawn','published')),
  created_at TEXT, decided_at TEXT, decided_by TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS contacts(
  id INTEGER PRIMARY KEY, email TEXT NOT NULL, item_id TEXT NOT NULL, queue_id INTEGER, sent_at TEXT,
  UNIQUE(email, item_id));
CREATE TABLE IF NOT EXISTS suppression(email TEXT PRIMARY KEY, source TEXT, at TEXT);
CREATE TABLE IF NOT EXISTS watchers(
  watch_id TEXT PRIMARY KEY, name TEXT, email TEXT, wants TEXT, max_price INTEGER,
  opted_in INTEGER NOT NULL, first_run INTEGER);
CREATE TABLE IF NOT EXISTS handoffs(
  id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('reply','flag')),
  ref TEXT, channel TEXT, received_at TEXT, message TEXT, category TEXT, summary TEXT NOT NULL,
  owner TEXT, status TEXT NOT NULL DEFAULT 'open', created_at TEXT);
CREATE TABLE IF NOT EXISTS decisions(
  id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL, subject TEXT NOT NULL, action TEXT NOT NULL, reason TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS replies_seen(hash TEXT PRIMARY KEY, run_id INTEGER);
-- Which published items have been written to the outbox file. The file can be moved or rotated; this cannot.
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS outbox_log(queue_id INTEGER PRIMARY KEY, written_at TEXT);
CREATE TABLE IF NOT EXISTS item_conditions(item_id TEXT NOT NULL, stamp TEXT NOT NULL, said TEXT NOT NULL, PRIMARY KEY(item_id, stamp));
CREATE TABLE IF NOT EXISTS condition_flags(handoff_id INTEGER PRIMARY KEY);
-- Emails a person should still get: withdrawn before sending, left out of a full email, or failed the checks.
CREATE TABLE IF NOT EXISTS email_owed(email TEXT NOT NULL, item_id TEXT NOT NULL, tries INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(email, item_id));

-- The approval gate. Nothing becomes 'published' unless a person approved it first.
CREATE TRIGGER IF NOT EXISTS queue_publish_needs_approval
BEFORE UPDATE OF status ON queue
WHEN NEW.status = 'published' AND OLD.status <> 'approved'
BEGIN SELECT RAISE(ABORT, 'approval gate: only an approved item can be published'); END;

-- An approval must name who approved.
CREATE TRIGGER IF NOT EXISTS queue_approval_needs_person
BEFORE UPDATE OF status ON queue
WHEN NEW.status = 'approved' AND (NEW.decided_by IS NULL OR NEW.decided_by = '')
BEGIN SELECT RAISE(ABORT, 'approval gate: an approval must name the approver'); END;

-- Only a take-down (it removes ads, it never contacts or publishes) may be born published.
CREATE TRIGGER IF NOT EXISTS queue_insert_gate
BEFORE INSERT ON queue
WHEN NEW.status NOT IN ('pending') AND NOT (NEW.kind = 'takedown' AND NEW.status = 'published'
     AND NEW.recipient IS NULL AND NEW.channel IS NULL AND length(NEW.payload) < 2000)
BEGIN SELECT RAISE(ABORT, 'approval gate: new items start as pending'); END;

-- Who decided, and when, is fixed once the decision is made.
CREATE TRIGGER IF NOT EXISTS queue_decision_is_fixed
BEFORE UPDATE OF decided_by, decided_at ON queue
WHEN OLD.status <> 'pending'
BEGIN SELECT RAISE(ABORT, 'approval gate: a recorded decision cannot be rewritten'); END;

-- A draft is what was approved: its content can never change. A change is a new draft.
CREATE TRIGGER IF NOT EXISTS queue_content_is_immutable
BEFORE UPDATE OF kind, item_ids, channel, recipient, payload, reason, flags, run_id ON queue
BEGIN SELECT RAISE(ABORT, 'approval gate: the content of a queue item cannot be changed'); END;

-- Only a pending item can be approved or rejected; rejected, withdrawn and published are final.
CREATE TRIGGER IF NOT EXISTS queue_status_flow
BEFORE UPDATE OF status ON queue
WHEN NEW.status <> OLD.status AND (
     OLD.status IN ('rejected','withdrawn','published')
  OR (NEW.status IN ('approved','rejected') AND OLD.status <> 'pending')
  OR NEW.status = 'pending')
BEGIN SELECT RAISE(ABORT, 'approval gate: that status change is not allowed'); END;

CREATE TRIGGER IF NOT EXISTS queue_rows_are_kept
BEFORE DELETE ON queue
BEGIN SELECT RAISE(ABORT, 'queue items are never deleted'); END;
-- INSERT OR REPLACE is a delete in disguise, and it skips the DELETE guard unless a pragma is set: refuse it here.
CREATE TRIGGER IF NOT EXISTS queue_rows_are_not_replaced
BEFORE INSERT ON queue
WHEN NEW.id IS NOT NULL AND EXISTS (SELECT 1 FROM queue WHERE id = NEW.id)
BEGIN SELECT RAISE(ABORT, 'queue items are never replaced'); END;
CREATE TRIGGER IF NOT EXISTS queue_id_is_fixed
BEFORE UPDATE OF id ON queue
BEGIN SELECT RAISE(ABORT, 'approval gate: the id of a queue item cannot be changed'); END;

-- The contact record is what prevents double contact: it is never deleted or rewritten.
CREATE TRIGGER IF NOT EXISTS contacts_are_kept
BEFORE DELETE ON contacts
BEGIN SELECT RAISE(ABORT, 'contact records are never deleted'); END;
CREATE TRIGGER IF NOT EXISTS contacts_are_fixed
BEFORE UPDATE ON contacts
BEGIN SELECT RAISE(ABORT, 'contact records are never changed'); END;
CREATE TRIGGER IF NOT EXISTS contacts_are_not_replaced
BEFORE INSERT ON contacts
WHEN EXISTS (SELECT 1 FROM contacts WHERE id = NEW.id OR (email = NEW.email AND item_id = NEW.item_id))
BEGIN SELECT RAISE(IGNORE); END;

-- An opt-out is permanent.
CREATE TRIGGER IF NOT EXISTS suppression_is_permanent
BEFORE DELETE ON suppression
BEGIN SELECT RAISE(ABORT, 'an opt-out is permanent'); END;
CREATE TRIGGER IF NOT EXISTS suppression_is_fixed
BEFORE UPDATE ON suppression
BEGIN SELECT RAISE(ABORT, 'an opt-out is permanent'); END;
-- The outbox log and the memory file's id decide what is written to the outbox: neither can be rewound.
CREATE TRIGGER IF NOT EXISTS outbox_log_is_kept
BEFORE DELETE ON outbox_log
BEGIN SELECT RAISE(ABORT, 'the outbox log is never deleted from'); END;
CREATE TRIGGER IF NOT EXISTS outbox_log_is_fixed
BEFORE UPDATE ON outbox_log
BEGIN SELECT RAISE(ABORT, 'the outbox log is never changed'); END;
CREATE TRIGGER IF NOT EXISTS outbox_log_is_not_replaced
BEFORE INSERT ON outbox_log
WHEN EXISTS (SELECT 1 FROM outbox_log WHERE queue_id = NEW.queue_id)
BEGIN SELECT RAISE(IGNORE); END;
CREATE TRIGGER IF NOT EXISTS meta_id_is_kept
BEFORE DELETE ON meta
WHEN OLD.key = 'db_id'
BEGIN SELECT RAISE(ABORT, 'the memory id is fixed'); END;
CREATE TRIGGER IF NOT EXISTS meta_id_is_fixed
BEFORE UPDATE ON meta
WHEN OLD.key = 'db_id'
BEGIN SELECT RAISE(ABORT, 'the memory id is fixed'); END;
CREATE TRIGGER IF NOT EXISTS meta_id_is_not_replaced
BEFORE INSERT ON meta
WHEN NEW.key = 'db_id' AND EXISTS (SELECT 1 FROM meta WHERE key = 'db_id')
BEGIN SELECT RAISE(IGNORE); END;
CREATE TRIGGER IF NOT EXISTS suppression_is_not_replaced
BEFORE INSERT ON suppression
WHEN EXISTS (SELECT 1 FROM suppression WHERE email = NEW.email OR rowid = NEW.rowid)
BEGIN SELECT RAISE(IGNORE); END;
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class GuardError(Exception):
    """The memory file's guard triggers are missing or attached to the wrong table: the bot refuses to use it."""


GUARDS = dict(re.findall(r"CREATE TRIGGER IF NOT EXISTS (\w+)\s+BEFORE \w+(?: OF [\w, ]+)? ON (\w+)", SCHEMA))
def _flat(sql: str) -> str:
    return re.sub(r"\s+", " ", (sql or "").replace("IF NOT EXISTS ", "")).strip().rstrip(";")


# The exact text of every guard, so a guard swapped for a weaker one under the same name is noticed too.
GUARD_SQL = {m.group(1): _flat(m.group(0)) for m in re.finditer(r"CREATE TRIGGER IF NOT EXISTS (\w+).*?\bEND;", SCHEMA, re.DOTALL)}
CORE = {"runs", "items", "ads", "queue", "contacts", "suppression", "watchers", "handoffs"}
SCHEMA_ID = hashlib.sha256(SCHEMA.encode()).hexdigest()[:16]
LATER_TABLES = {m.group(1): m.group(0) for m in re.finditer(r"CREATE TABLE IF NOT EXISTS (item_conditions|condition_flags)\([^;]*;", SCHEMA)}


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    con = sqlite3.connect(path, isolation_level=None, timeout=10)  # explicit BEGIN / COMMIT
    if new:
        try:
            os.chmod(path, 0o600)  # memory holds email addresses: owner only
        except OSError:
            pass
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA recursive_triggers = ON")  # so INSERT OR REPLACE cannot slip past the DELETE guards
    tables = {r["name"] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    gone = sorted(CORE - tables) if "meta" in tables else []
    if gone:  # recreating an emptied table would silently forget every opt-out or contact
        con.close()
        raise GuardError(f"table(s) missing from the memory file: {', '.join(gone)}. Restore it from a backup")
    current = "meta" in tables and con.execute("SELECT 1 FROM meta WHERE key='schema' AND value=?", (SCHEMA_ID,)).fetchone()
    if not current:  # set up or upgrade; an up-to-date file is only read here, so 'bot queue' works while a run holds the lock
        for name in GUARDS:  # an upgrade replaces the guards, so an older body never lingers
            con.execute(f"DROP TRIGGER IF EXISTS {name}")
        con.executescript(SCHEMA)
        con.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('db_id', ?)", (uuid.uuid4().hex[:12],))
        if "outbox_log" not in tables:  # a memory file from before the log: what it published is already in its outbox file
            con.execute("INSERT OR IGNORE INTO outbox_log(queue_id, written_at) SELECT id, 'before the outbox log' FROM queue WHERE status='published'")
        con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema', ?)", (SCHEMA_ID,))
    # Columns added after the first build are checked on every open: a file can carry the current schema id and still lack one.
    columns = {t: {r["name"] for r in con.execute(f"PRAGMA table_info({t})")} for t in ("handoffs", "items")}
    for table, sql in LATER_TABLES.items():  # the same for tables added later, which hold nothing that cannot be found again
        if table not in tables:
            con.execute(sql)
    if "item_conditions" not in tables and "condition" in columns["items"]:  # a file from before the history: what it knew is carried over
        con.execute("INSERT OR IGNORE INTO item_conditions(item_id, stamp, said) SELECT item_id, condition_of, condition FROM items "
                    "WHERE condition NOT IN ('', '?') AND condition_of <> ''")
    if "message_from" not in columns["handoffs"]:
        con.execute("ALTER TABLE handoffs ADD COLUMN message_from TEXT")  # the watcher address behind a reply, when known
    if "retry" not in columns["items"]:
        con.execute("ALTER TABLE items ADD COLUMN retry INTEGER NOT NULL DEFAULT 0")  # runs in which this car's copy failed the checks
    if "owed" not in columns["items"]:
        con.execute("ALTER TABLE items ADD COLUMN owed INTEGER NOT NULL DEFAULT 0")  # decided to advertise, drafts not queued yet
    if "condition" not in columns["items"]:  # what the analyst said a buyer must be told, and the description it was read from
        con.execute("ALTER TABLE items ADD COLUMN condition TEXT NOT NULL DEFAULT ''")
        con.execute("ALTER TABLE items ADD COLUMN condition_of TEXT NOT NULL DEFAULT ''")
    if "ok_price" not in columns["items"]:
        con.execute("ALTER TABLE items ADD COLUMN ok_price INTEGER")  # the last price that was not in doubt: what a suspect drop is measured from
        for item in con.execute("SELECT item_id, price FROM items").fetchall():
            flag = con.execute("SELECT summary FROM handoffs WHERE kind='flag' AND ref=? AND (status='open' OR status LIKE 'resolved%') AND summary LIKE '%is unusually large%' "
                               "ORDER BY id DESC", (item["item_id"],)).fetchone()
            before = re.search(r"price drop from \$([\d,]+) to ", flag["summary"]) if flag else None  # a price still in doubt is no yardstick
            price = item["price"] or ""
            shown = con.execute("SELECT price FROM ads WHERE item_id=? AND status='live' AND price<>'' AND price NOT GLOB '*[^0-9]*'", (item["item_id"],)).fetchone()
            ok = int(before.group(1).replace(",", "")) if before else (int(price) if price.isdigit() else (int(shown["price"]) if shown else None))
            con.execute("UPDATE items SET ok_price=? WHERE item_id=?", (ok, item["item_id"]))
    found = {r["name"]: (r["tbl_name"], _flat(r["sql"])) for r in con.execute("SELECT name, tbl_name, sql FROM sqlite_master WHERE type='trigger'")}
    wrong = sorted(name for name, table in GUARDS.items() if found.get(name) != (table, GUARD_SQL[name])) + sorted(set(found) - set(GUARDS))
    if wrong:
        con.close()
        raise GuardError(f"guard trigger(s) missing, moved or not the bot's own: {', '.join(wrong[:4])}. The memory file was altered outside the bot; restore it from a backup")
    return con


def db_id(con) -> str:
    return con.execute("SELECT value FROM meta WHERE key='db_id'").fetchone()["value"]


def loads(text: str | None, default=None):
    return json.loads(text) if text else default


def dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False)
