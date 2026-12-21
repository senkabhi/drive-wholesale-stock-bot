"""The approval queue: approve, reject, publish. Publishing means appending to the outbox file."""
from __future__ import annotations

import csv
from pathlib import Path

from . import db, validate
from .pack import Pack
from .pipeline import blocking_alert, outbox_ids, sync_outbox


def decide(con, ids: list[int], status: str, by: str, note: str = "") -> tuple[int, list[int]]:
    """Moves pending items to approved or rejected. Returns (changed, ids that were not pending)."""
    if status not in ("approved", "rejected"):
        raise ValueError("status must be approved or rejected")
    if not by.strip():
        raise ValueError("a decision must name who made it")
    changed, skipped = 0, []
    for queue_id in dict.fromkeys(ids):
        cur = con.execute(
            "UPDATE queue SET status=?, decided_at=?, decided_by=?, note=? WHERE id=? AND status='pending'",
            (status, db.now(), by.strip(), note, queue_id),
        )
        if cur.rowcount:
            changed += 1
        else:
            skipped.append(queue_id)
    return changed, skipped


class EditRefused(ValueError):
    """An edit made at the desk that the rules do not allow. The draft stays as it was."""


def edit(con, pack: Pack, queue_id: int, by: str, fields: dict) -> int:
    """A person rewrites a pending draft. The stored draft is never changed: it is withdrawn and the edited text becomes
    a new pending draft, after the same rule checks a model-written draft gets. Returns the id of the new draft."""
    if not by.strip():
        raise ValueError("an edit must name who made it")
    row = con.execute("SELECT * FROM queue WHERE id=?", (queue_id,)).fetchone()
    if not row or row["status"] != "pending" or row["kind"] not in ("ad", "email"):
        raise EditRefused("only a draft that is still waiting can be edited")
    payload = db.loads(row["payload"], {})
    is_ad = row["kind"] == "ad"
    old = {k: str(v) for k, v in (payload.get("fields") or {}).items()} if is_ad else {k: str(payload.get(k) or "") for k in ("subject", "body")}
    new = {}
    for name, text in old.items():
        value = fields.get(name, text)
        if not isinstance(value, str) or len(value) > 6000:
            raise EditRefused(f"{name} is not usable text")
        new[name] = validate.model_text(value, keep_newlines="\n" in text or len(text) > 120).strip()
    if new == old:
        raise EditRefused("nothing was changed")
    before, after = " ".join(old.values()), " ".join(new.values())
    odd = validate.unexpected_characters(after, before)
    if odd:
        raise EditRefused(f"the text holds characters that are not allowed ({odd[0]})")
    known = set(validate.money_in(before))
    extra = [m for m in validate.money_in(after) if m not in known]
    if extra:  # a price comes from the feed, never from the desk
        raise EditRefused(f"${extra[0]:,} is not a price this draft had; prices come from the stock feed")
    changed = dict(payload)
    if is_ad:
        changed["fields"] = new
    else:
        changed.update(new)
    item = con.execute("SELECT data FROM items WHERE item_id=?", (payload.get("item_id"),)).fetchone() if is_ad else None
    problem = validate.breaks_rules(pack, row["kind"], row["channel"], changed, db.loads(item["data"], {}) if item else None)
    if problem:
        raise EditRefused(problem)
    con.execute("SAVEPOINT desk_edit")
    try:
        cur = con.execute(
            "INSERT INTO queue(run_id, kind, item_ids, channel, recipient, payload, reason, flags, status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (row["run_id"], row["kind"], row["item_ids"], row["channel"], row["recipient"], db.dumps(changed),
             row["reason"].split(" · edited by ")[0] + f" · edited by {by.strip()}", row["flags"], "pending", db.now()))
        done = con.execute("UPDATE queue SET status='withdrawn', note=? WHERE id=? AND status='pending'",
                           (f"edited by {by.strip()}: replaced by #{cur.lastrowid}", queue_id))
        if not done.rowcount:
            raise EditRefused("only a draft that is still waiting can be edited")
    except Exception:
        con.execute("ROLLBACK TO desk_edit")
        con.execute("RELEASE desk_edit")
        raise
    con.execute("RELEASE desk_edit")
    return cur.lastrowid


def pending_ids(con, include_flagged: bool = True) -> list[int]:
    """Pending ids. A flagged draft (for example suspicious feed text) is left out unless asked for."""
    rows = con.execute("SELECT id, flags FROM queue WHERE status='pending' ORDER BY id").fetchall()
    return [r["id"] for r in rows if include_flagged or not db.loads(r["flags"], [])]


APPROVE = {"approve", "approved", "yes", "y", "ok"}
REJECT = {"reject", "rejected", "no", "n"}


def read_approvals_file(path: Path) -> tuple[list[tuple[int, str, str]], list[str]]:
    """CSV with columns id, decision (approve or reject), note. Returns (decisions, lines that could not be read)."""
    decisions, unread = [], []
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        names = {(n or "").strip().lower(): n for n in reader.fieldnames or []}
        if "id" not in names or "decision" not in names:
            raise ValueError("an approvals file needs the columns 'id' and 'decision'")
        for number, row in enumerate(reader, 2):
            raw_id = (row.get(names["id"]) or "").strip()
            verdict = (row.get(names["decision"]) or "").strip().lower()
            note = (row.get(names.get("note", "")) or "").strip() if "note" in names else ""
            if raw_id.isdigit() and len(raw_id) < 16 and verdict in APPROVE | REJECT:
                decisions.append((int(raw_id), "approved" if verdict in APPROVE else "rejected", note))
            elif raw_id or verdict:
                unread.append(f"line {number}: id '{raw_id}', decision '{verdict}'")
    return decisions, unread


def resolve(con, handoff_id: int, by: str, unsubscribe: bool = False) -> str:
    """Closes an open hand-off or flag once a person has dealt with it. Returns one line saying what happened."""
    if not by.strip():
        raise ValueError("a decision must name who made it")
    row = con.execute("SELECT * FROM handoffs WHERE id=?", (handoff_id,)).fetchone()
    if not row or row["status"] != "open":
        return f"#{handoff_id}: not an open hand-off, left as it is"
    con.execute("UPDATE handoffs SET status=? WHERE id=?", (f"resolved by {by.strip()} at {db.now()}", handoff_id))
    if unsubscribe and row["message_from"]:
        con.execute("INSERT OR IGNORE INTO suppression(email, source, at) VALUES (?,?,?)",
                    (row["message_from"], f"confirmed by {by.strip()} (hand-off #{handoff_id})", db.now()))
        return f"#{handoff_id}: resolved; {row['message_from']} is opted out for good"
    if unsubscribe:
        return f"#{handoff_id}: resolved; no address is on file for this hand-off, so nobody was opted out"
    return f"#{handoff_id}: resolved"


class PublishBlocked(Exception):
    """A run stopped with an alert after the last completed run, so approvals may be out of date."""


def rules_problem(con, pack: Pack, row) -> str | None:
    """The reason a draft no longer fits the rules as they are now (they may have changed since it was written), or None."""
    payload = db.loads(row["payload"], {})
    item = con.execute("SELECT data FROM items WHERE item_id=?", (payload.get("item_id"),)).fetchone() if row["kind"] == "ad" else None
    problem = validate.breaks_rules(pack, row["kind"], row["channel"], payload, db.loads(item["data"], {}) if item else None)
    return f"the rules changed since this was drafted: {problem}" if problem else None


def still_valid(con, pack: Pack, row) -> str | None:
    """Re-check at publish time. Returns the reason an approved item no longer holds, or None."""
    adv = pack["advertise"]
    payload = db.loads(row["payload"], {})
    if row["kind"] == "takedown":
        for item_id in db.loads(row["item_ids"], []):
            item = con.execute("SELECT * FROM items WHERE item_id=?", (item_id,)).fetchone()
            if item and item["status"] in adv["statuses"]:
                return f"{item_id} is for sale again"
        return None
    broken = rules_problem(con, pack, row)
    if broken:
        return broken
    prices = {payload.get("item_id"): payload.get("price")} if row["kind"] == "ad" else payload.get("prices", {})
    for item_id in db.loads(row["item_ids"], []):
        item = con.execute("SELECT * FROM items WHERE item_id=?", (item_id,)).fetchone()
        if not item or item["status"] not in adv["statuses"]:
            return f"{item_id} is no longer for sale"
        if item["flagged"]:
            return f"{item_id} no longer meets the requirements to be advertised"
        if (item["price"] or "") != (prices.get(item_id) or ""):
            return f"the price of {item_id} changed after this was drafted"
        if validate.price_in_doubt(pack, item["price"], item["ok_price"]):
            return f"the price of {item_id} is waiting for a person to confirm it"
    if row["kind"] == "email":
        email = row["recipient"]
        for item_id in db.loads(row["item_ids"], []):  # an email is only about cars that are advertised
            if not con.execute("SELECT 1 FROM ads WHERE item_id=? AND status='live'", (item_id,)).fetchone() and not con.execute(
                    "SELECT 1 FROM queue WHERE kind='ad' AND status IN ('pending','approved') AND item_ids=?", (db.dumps([item_id]),)).fetchone():
                return f"{item_id} has no ads live or waiting, so there is nothing to point this person to"
        if con.execute("SELECT 1 FROM suppression WHERE email=?", (email,)).fetchone():
            return f"{email} has unsubscribed"
        entries = con.execute("SELECT * FROM watchers WHERE email=?", (email,)).fetchall()
        if not entries or not all(w["opted_in"] for w in entries):
            return f"{email} is no longer opted in"
        if con.execute("SELECT 1 FROM handoffs WHERE category='possible_unsubscribe' AND status='open' AND lower(message_from)=?", (email,)).fetchone():
            return f"{email} may have asked to stop; waiting for a person to confirm"
        caps = [w["max_price"] for w in entries]
        for item_id in db.loads(row["item_ids"], []):
            price = prices.get(item_id) or ""
            if price.isdigit() and all(c is not None and (c < 0 or int(price) > c) for c in caps):
                return f"{item_id} is now over the budget on the watch list"
        for item_id in db.loads(row["item_ids"], []):
            if con.execute("SELECT 1 FROM contacts WHERE email=? AND item_id=?", (email, item_id)).fetchone():
                return f"{email} was already contacted about {item_id}"
        if pack["email"].get("contact_policy") == "once_ever" and con.execute("SELECT 1 FROM contacts WHERE email=?", (email,)).fetchone():
            return f"{email} was already contacted once"
    return None


def publish(con, pack: Pack, out_dir: Path, force: bool = False) -> dict:
    """Marks every approved item that still holds as published, then writes those to the outbox file.

    Memory is committed first and the file is written from it, so a crash in between is repaired on the next
    publish or run: what the outbox log does not list yet gets written, and nothing is ever written twice.
    """
    result = {"published": 0, "withdrawn": [], "written": 0, "waiting": []}
    live = lambda item_id: con.execute("SELECT 1 FROM ads WHERE item_id=? AND status='live'", (item_id,)).fetchone()
    outbox_ids(out_dir)  # raises a clear error before anything changes if the file is damaged
    if not force:
        alert = blocking_alert(con, out_dir)
        if alert:
            raise PublishBlocked(alert)
    con.execute("BEGIN IMMEDIATE")
    try:
        alert = None if force else blocking_alert(con, out_dir)  # again, now that no run can be half way through
        if alert:
            raise PublishBlocked(alert)
        rows = con.execute("SELECT * FROM queue WHERE status='approved' ORDER BY id").fetchall()
        touched: set[str] = set()
        for row in rows:
            if row["kind"] == "email" and any(not live(i) and con.execute(
                    "SELECT 1 FROM queue WHERE kind='ad' AND status='pending' AND item_ids=?", (db.dumps([i]),)).fetchone() for i in db.loads(row["item_ids"], [])):
                result["waiting"].append(row["id"])  # its car's ads are still waiting for a decision: the email goes out after them
                continue
            problem = still_valid(con, pack, row)
            if problem:
                con.execute("UPDATE queue SET status='withdrawn', note=? WHERE id=?", (f"withdrawn at publish: {problem}", row["id"]))
                result["withdrawn"].append((row["id"], problem))
                if row["kind"] == "email":  # the next run looks again: the reason may have passed
                    con.executemany("INSERT OR IGNORE INTO email_owed(email, item_id) VALUES (?,?)",
                                    [(row["recipient"], i) for i in db.loads(row["item_ids"], [])])
                elif row["kind"] == "ad" and rules_problem(con, pack, row):  # written under older rules: the next run writes it again
                    con.execute("UPDATE items SET owed=1 WHERE item_id=?", (db.loads(row["payload"], {}).get("item_id"),))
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
                touched.add(item_id)
            elif row["kind"] == "email":
                for item_id in db.loads(row["item_ids"], []):
                    con.execute("INSERT OR IGNORE INTO contacts(email, item_id, queue_id, sent_at) VALUES (?,?,?,?)",
                                (row["recipient"], item_id, row["id"], db.now()))
            elif row["kind"] == "takedown":
                for item_id in db.loads(row["item_ids"], []):
                    con.execute("UPDATE ads SET status='taken_down', ended_at=?, end_reason='approved take-down' WHERE item_id=? AND status='live'",
                                (db.now(), item_id))
            con.execute("UPDATE queue SET status='published' WHERE id=?", (row["id"],))  # the DB trigger refuses anything not approved
            result["published"] += 1
        for item_id in sorted(touched):  # one channel's new version rejected while the others went out: say so, do not loop
            shown = con.execute("SELECT channel, price FROM ads WHERE item_id=? AND status='live' ORDER BY channel", (item_id,)).fetchall()
            if len({a["price"] for a in shown}) > 1:
                summary = f"{item_id}: live ads show different prices ({', '.join(a['channel'] + ' ' + str(a['price']) for a in shown)}); a newer version was not approved for every channel"
                if not con.execute("SELECT 1 FROM handoffs WHERE kind='flag' AND ref=? AND summary=? AND status='open'", (item_id, summary)).fetchone():
                    con.execute("INSERT INTO handoffs(run_id, kind, ref, summary, owner, status, created_at) VALUES (?,?,?,?,?,?,?)",
                                (rows[0]["run_id"], "flag", item_id, summary, pack.owner, "open", db.now()))
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    result["written"] = sync_outbox(con, out_dir)
    return result
