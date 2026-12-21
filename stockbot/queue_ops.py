"""The approval queue: approve, reject, publish. Publishing means appending to the outbox file."""
from __future__ import annotations

import csv
from pathlib import Path

from . import db
from .pack import Pack
from .pipeline import append_outbox


def decide(con, ids: list[int], status: str, by: str, note: str = "") -> tuple[int, list[int]]:
    """Moves pending items to approved or rejected. Returns (changed, ids that were not pending)."""
    if status not in ("approved", "rejected"):
        raise ValueError("status must be approved or rejected")
    if not by.strip():
        raise ValueError("a decision must name who made it")
    changed, skipped = 0, []
    for queue_id in ids:
        cur = con.execute(
            "UPDATE queue SET status=?, decided_at=?, decided_by=?, note=? WHERE id=? AND status='pending'",
            (status, db.now(), by.strip(), note, queue_id),
        )
        if cur.rowcount:
            changed += 1
        else:
            skipped.append(queue_id)
    return changed, skipped


def pending_ids(con) -> list[int]:
    return [r["id"] for r in con.execute("SELECT id FROM queue WHERE status='pending' ORDER BY id")]


def read_approvals_file(path: Path) -> list[tuple[int, str, str]]:
    """CSV with columns id, decision (approve or reject), note."""
    decisions = []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            raw_id = (row.get("id") or "").strip()
            verdict = (row.get("decision") or "").strip().lower()
            if raw_id.isdigit() and verdict in ("approve", "reject"):
                decisions.append((int(raw_id), "approved" if verdict == "approve" else "rejected", (row.get("note") or "").strip()))
    return decisions


def still_valid(con, pack: Pack, row) -> str | None:
    """Re-check at publish time. Returns the reason an approved item no longer holds, or None."""
    adv = pack["advertise"]
    payload = db.loads(row["payload"], {})
    if row["kind"] == "takedown":
        return None
    prices = {payload.get("item_id"): payload.get("price")} if row["kind"] == "ad" else payload.get("prices", {})
    for item_id in db.loads(row["item_ids"], []):
        item = con.execute("SELECT * FROM items WHERE item_id=?", (item_id,)).fetchone()
        if not item or item["status"] not in adv["statuses"]:
            return f"{item_id} is no longer for sale"
        if (item["price"] or "") != (prices.get(item_id) or ""):
            return f"the price of {item_id} changed after this was drafted"
    if row["kind"] == "email":
        email = row["recipient"]
        if con.execute("SELECT 1 FROM suppression WHERE email=?", (email,)).fetchone():
            return f"{email} has unsubscribed"
        if not con.execute("SELECT 1 FROM watchers WHERE email=? AND opted_in=1", (email,)).fetchone():
            return f"{email} is no longer opted in"
        for item_id in db.loads(row["item_ids"], []):
            if con.execute("SELECT 1 FROM contacts WHERE email=? AND item_id=?", (email, item_id)).fetchone():
                return f"{email} was already contacted about {item_id}"
        if pack["email"].get("contact_policy") == "once_ever" and con.execute("SELECT 1 FROM contacts WHERE email=?", (email,)).fetchone():
            return f"{email} was already contacted once"
    return None


def publish(con, pack: Pack, out_dir: Path) -> dict:
    """Writes every approved item to the outbox file, after re-checking it still holds."""
    result = {"published": 0, "withdrawn": []}
    con.execute("BEGIN IMMEDIATE")
    try:
        rows = con.execute("SELECT * FROM queue WHERE status='approved' ORDER BY id").fetchall()
        ready = []
        for row in rows:
            problem = still_valid(con, pack, row)
            if problem:
                con.execute("UPDATE queue SET status='withdrawn', note=? WHERE id=?", (f"withdrawn at publish: {problem}", row["id"]))
                result["withdrawn"].append((row["id"], problem))
                continue
            payload = db.loads(row["payload"], {})
            if row["kind"] == "ad":
                item_id, channel = payload["item_id"], row["channel"]
                con.execute(
                    "UPDATE ads SET status='superseded', ended_at=?, end_reason='replaced by a newer version' "
                    "WHERE item_id=? AND channel=? AND status='live'", (db.now(), item_id, channel))
                version = con.execute("SELECT COALESCE(MAX(version),0)+1 v FROM ads WHERE item_id=? AND channel=?", (item_id, channel)).fetchone()["v"]
                con.execute("INSERT INTO ads(item_id, channel, version, status, queue_id, price, published_at) VALUES (?,?,?,?,?,?,?)",
                            (item_id, channel, version, "live", row["id"], payload.get("price"), db.now()))
            elif row["kind"] == "email":
                for item_id in db.loads(row["item_ids"], []):
                    con.execute("INSERT OR IGNORE INTO contacts(email, item_id, queue_id, sent_at) VALUES (?,?,?,?)",
                                (row["recipient"], item_id, row["id"], db.now()))
            elif row["kind"] == "takedown":
                for item_id in db.loads(row["item_ids"], []):
                    con.execute("UPDATE ads SET status='taken_down', ended_at=?, end_reason='approved take-down' WHERE item_id=? AND status='live'",
                                (db.now(), item_id))
            ready.append(row)
        # File first, then the status change: the outbox never writes a queue id twice, so a retry is safe.
        append_outbox(out_dir, ready)
        for row in ready:
            con.execute("UPDATE queue SET status='published' WHERE id=?", (row["id"],))  # the DB trigger refuses anything not approved
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    result["published"] = len(ready)
    return result
