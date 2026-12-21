"""SQLite memory. The approval rule is also enforced here, by triggers."""
from __future__ import annotations

import json
import sqlite3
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
WHEN NEW.status NOT IN ('pending') AND NOT (NEW.kind = 'takedown' AND NEW.status = 'published')
BEGIN SELECT RAISE(ABORT, 'approval gate: new items start as pending'); END;

-- An opt-out is permanent.
CREATE TRIGGER IF NOT EXISTS suppression_is_permanent
BEFORE DELETE ON suppression
BEGIN SELECT RAISE(ABORT, 'an opt-out is permanent'); END;
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, isolation_level=None)  # explicit BEGIN / COMMIT
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript(SCHEMA)
    return con


def loads(text: str | None, default=None):
    return json.loads(text) if text else default


def dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False)
