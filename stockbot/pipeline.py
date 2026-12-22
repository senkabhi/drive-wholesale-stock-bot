"""The daily cycle: ingest -> check -> decide -> draft -> validate -> queue.

Rules are decided in code. Claude is asked only for what needs language, and its
answers are checked in code before anything reaches the approval queue.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from . import db, roles, validate
from .ingest import MAX_FIELD, ROW_CUT, ROW_EXTRA, ROW_PROBLEM, FeedError, hash_inputs, parse_int, parse_price, read_feed, read_optional
from .llm import LLMBudget, LLMError, LLMRefusal
from .pack import Pack
from .validate import money

EXIT_OK, EXIT_DATA, EXIT_RUNTIME = 0, 2, 3
OPEN = ("pending", "approved")
EMAIL = re.compile(r"[a-z0-9._%+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}")


def canonical_id(raw: str) -> str:
    """10628.0, 010628, "10628-" and promo5 are 10628 and PROMO5: one car must never become two."""
    item_id = re.sub(r"\.0+$", "", raw or "").upper().strip(" .-_#")
    return item_id.lstrip("0") or item_id


def one_line(text: str, limit: int = 240) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


NEUTRAL_EVENTS = ["update", "updated", "existing", "current", "unchanged", "relisted", "edit", "edited", "photo_change", "photos"]  # change nothing by themselves
NO_COUNT = 10 ** 9  # stands for the photo count where the feed has none: always enough, never printed


UNCHECKED = "?"  # items.condition when the analyst gave no verdict on the description


def describe_stamp(safe_description: str) -> str:
    """Names a description by its words alone, so a changed full stop or capital letter is still the same description."""
    words = re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", safe_description).casefold())  # a ligature, "ß" or "_" is no new description
    return hashlib.sha256(" ".join(words).encode()).hexdigest()[:16]


def one_edit(a: str, b: str) -> bool:
    """One letter added, dropped, changed or swapped with its neighbour: a spelling fix."""
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        d = [i for i in range(len(a)) if a[i] != b[i]]
        return len(d) <= 1 or (len(d) == 2 and d[1] == d[0] + 1 and a[d[0]] == b[d[1]] and a[d[1]] == b[d[0]])
    short, long = sorted((a, b), key=len)
    i = next((i for i in range(len(short)) if short[i] != long[i]), len(short))
    return short[i:] == long[i + 1:]


def same_name(a: str, b: str) -> bool:
    """Whether two spellings of one title field (letters and digits only) name the same thing. Digits decide: a "3"
    is not a "6" and a CX-5 is not a CX-50, while a fuller spelling, a one-letter fix or a year one or two off is a correction."""
    if a == b:
        return True
    if a.isdigit() and b.isdigit():
        year = lambda v: len(v) == 4 and v[:2] in ("19", "20")
        return year(a) and year(b) and abs(int(a) - int(b)) <= 2
    runs = lambda v: re.findall(r"\d+", v)
    if a in b or b in a:
        short, long = sorted((a, b), key=len)
        return all(r in runs(long) for r in runs(short))
    return not runs(a) and not runs(b) and min(len(a), len(b)) >= 6 and one_edit(a, b)


class Run:
    def __init__(self, con, pack: Pack, llm, config: dict, run_id: int, run_date: str):
        self.con, self.pack, self.llm, self.config = con, pack, llm, config
        self.run_id, self.run_date = run_id, run_date
        self.auto_published: list[int] = []  # take-downs to write to the outbox after commit
        self.warm: dict = {}                    # item id -> the writer's first draft, asked for ahead of its turn
        self.warmed: set = set()
        self.pool = None
        self.emails_blocked: str | None = None  # set when emailing cannot be done safely in this run
        self.held_addresses: set = set()        # a reply that may ask to stop is waiting for the next run
        self.owed_waiting: set = set()          # owed emails that did not get a turn in this run
        self.price_held: set = set()            # cars not advertised because their price waits for a person
        self.price_settled: set = set()         # cars with a typo flag closed in this run because the feed moved on
        self.ok_before: dict = {}               # item -> the last price not in doubt, as it stood before this run's feed row
        self.email_requeue: set[str] = set()  # items whose unsent email was withdrawn in this run
        self.in_feed: set[str] = set()
        self.conflicts: set[str] = set()

    def owe(self, email: str, item_ids, failed: bool = False) -> None:
        """An email this person should still get about these cars; the next run tries again."""
        item_ids = list(item_ids)
        self.con.executemany("INSERT OR IGNORE INTO email_owed(email, item_id) VALUES (?,?)", [(email, i) for i in item_ids])
        if not failed:  # waiting its turn (a full email, a withdrawn one): that does not use up a try
            self.owed_waiting.update((email, i) for i in item_ids)

    def rejected_at(self, item_id: str, current: str, live) -> str | None:
        """Who rejected this car's ads at this price, if that still stands. A rejection of one channel only counts
        while the other channels are live at that price; once nothing is live the car starts again."""
        rows = [q for q in self.con.execute("SELECT * FROM queue WHERE kind='ad' AND item_ids=? ORDER BY id DESC", (db.dumps([item_id]),))
                if db.loads(q["payload"], {}).get("price") == current
                and not (q["status"] == "withdrawn" and (q["note"] or "").startswith("edited by "))]  # replaced by an edit: the edit stands for it
        latest = [q for q in rows if q["run_id"] == rows[0]["run_id"]] if rows else []
        turned = [q for q in latest if q["status"] == "rejected"]
        if turned and (len(turned) == len(latest) or any((a["price"] or "") == current for a in live)):
            return turned[0]["decided_by"] or "a person"
        return None

    def too_big(self, item_id: str, title: str, ref: int | None, price: int | None) -> bool:
        """A drop this large is more often a typo than a sale: flagged, and advertised only once a person resolves the flag."""
        if price is None:
            return False
        if item_id in self.ok_before:
            known = self.ok_before[item_id]
        else:
            item = self.item(item_id)
            known = item["ok_price"] if item else None
        ref = known if known is not None else ref  # measured from the last price that was not in doubt, never from a suspect one
        if not validate.price_in_doubt(self.pack, price, ref):
            return False
        label = f"to {money(price)} is unusually large"
        if self.con.execute("SELECT 1 FROM handoffs WHERE kind='flag' AND ref=? AND status='open' AND summary LIKE ?", (item_id, f"%{label}%")).fetchone():
            self.decide(item_id, "skip", f"the price {money(price)} is still waiting for a person to confirm it (see the open flag); not advertised")
        else:
            self.flag(item_id, f"price drop from {money(ref)} {label}; check for a typo before it is advertised (resolve this flag to accept the price): {title}")
            self.decide(item_id, "flag", f"drop from {money(ref)} to {money(price)} looks like a typo; not advertised until a person resolves the flag")
        self.price_held.add(item_id)
        return True

    def settle_price(self, item_id: str, price: int | None) -> None:
        """Typo flags follow the feed. A flag for a price the feed no longer shows is closed, resolved or not: nobody has to
        accept a price that is gone, and a yes given for it is not kept for later. A resolved flag for the price the feed
        shows now is the person's yes: that price becomes the one later drops are measured from."""
        for flag in self.con.execute("SELECT id, status, summary FROM handoffs WHERE kind='flag' AND ref=? AND summary LIKE '%is unusually large%' "
                                     "AND (status='open' OR status LIKE 'resolved%')", (item_id,)).fetchall():
            about = re.search(r"price drop from \$[\d,]+ to \$([\d,]+) is unusually large", flag["summary"])
            if price is None or not about or int(about.group(1).replace(",", "")) != price:
                self.con.execute("UPDATE handoffs SET status='closed: the feed price changed (' || status || ')' WHERE id=?", (flag["id"],))
                self.price_settled.add(item_id)
            elif flag["status"] != "open":
                self.con.execute("UPDATE handoffs SET status='price accepted: ' || status WHERE id=?", (flag["id"],))
                self.con.execute("UPDATE items SET ok_price=? WHERE item_id=?", (price, item_id))
                self.ok_before[item_id] = price

    def price_on_hold(self, item_id: str) -> bool:
        item = self.item(item_id)
        return bool(item) and validate.price_in_doubt(self.pack, item["price"], item["ok_price"])

    # ------------------------------------------------------------ small helpers

    def decide(self, subject: str, action: str, reason: str) -> None:
        if not self.pack["feed"]["photos"]:  # this business counts no photos: its reasons do not mention them
            reason = re.sub(r"[,;]?\s*%d photos\b" % NO_COUNT, "", reason)
        self.con.execute(
            "INSERT INTO decisions(run_id, subject, action, reason) VALUES (?,?,?,?)",
            (self.run_id, subject, action, one_line(reason)),
        )

    def flag(self, ref: str, summary: str) -> None:
        """Something a person must look at. An identical open flag is not raised twice."""
        summary = one_line(summary)
        exists = self.con.execute(
            "SELECT 1 FROM handoffs WHERE kind='flag' AND ref=? AND summary=? AND status='open'", (ref, summary)
        ).fetchone()
        if not exists:
            self.con.execute(
                "INSERT INTO handoffs(run_id, kind, ref, summary, owner, status, created_at) VALUES (?,?,?,?,?,?,?)",
                (self.run_id, "flag", ref, summary, self.pack.owner, "open", db.now()),
            )

    def item(self, item_id: str):
        return self.con.execute("SELECT * FROM items WHERE item_id=?", (item_id,)).fetchone()

    def title(self, row: dict) -> str:
        return " ".join(row.get(f, "") for f in self.pack["feed"]["title_fields"] if row.get(f))

    def details(self, row: dict) -> dict:
        return {f: row.get(f, "") for f in self.pack["feed"]["detail_fields"] if row.get(f)}

    def open_queue(self, *, item_id: str | None = None, recipient: str | None = None, kinds: tuple = ("ad", "email")):
        rows = self.con.execute(
            f"SELECT * FROM queue WHERE status IN ('pending','approved') AND kind IN ({','.join('?' * len(kinds))})", kinds
        ).fetchall()
        result = []
        for row in rows:
            if item_id is not None and item_id not in db.loads(row["item_ids"], []):
                continue
            if recipient is not None and row["recipient"] != recipient:
                continue
            result.append(row)
        return result

    def withdraw(self, row, reason: str) -> None:
        self.con.execute(
            "UPDATE queue SET status='withdrawn', note=? WHERE id=?",
            (f"withdrawn by the run on {self.run_date}: {one_line(reason)}", row["id"]),
        )
        self.decide(f"queue #{row['id']}", "withdraw", f"{row['kind']} draft withdrawn: {reason}")
        if row["kind"] == "email":  # nothing in that email was sent: this person is still owed these cars
            self.owe(row["recipient"], db.loads(row["item_ids"], []))

    def recheck_drafts(self) -> None:
        """Drafts written under older rules: whatever no longer fits today's rules.yaml is withdrawn now and written
        again in this run, so a changed limit, channel, business line or banned wording never goes out the old way."""
        for row in self.open_queue():
            payload = db.loads(row["payload"], {})
            item = self.item(payload.get("item_id")) if row["kind"] == "ad" else None
            problem = validate.breaks_rules(self.pack, row["kind"], row["channel"], payload, db.loads(item["data"], {}) if item else None)
            if not problem and item and payload.get("trigger") == "price_drop" and str(payload.get("old_price") or "").isdigit() and str(payload.get("price") or "").isdigit():
                drop, needed = int(payload["old_price"]) - int(payload["price"]), self.pack.drop_needed(int(payload["old_price"]))
                if drop < needed:  # the threshold was raised after this was drafted
                    self.withdraw(row, f"the rules changed since it was drafted: a drop of {money(drop)} is now under the {money(needed)} threshold")
                    self.con.execute("UPDATE items SET owed=0 WHERE item_id=?", (item["item_id"],))
                    continue
            if problem:
                self.withdraw(row, f"the rules changed since it was drafted: {problem}")
                if item and "photos, and the rules need" in problem:  # the item itself no longer qualifies: a person's call, not a redraft
                    self.con.execute("UPDATE items SET owed=0, flagged=1 WHERE item_id=?", (item["item_id"],))
                    self.flag(item["item_id"], f"{self.title(db.loads(item['data'], {}))}: cannot be advertised under the current rules: {problem}")
                    self.decide(item["item_id"], "flag", f"not advertised, flagged for {self.pack.owner}: {problem}")
                elif item:
                    self.con.execute("UPDATE items SET owed=1 WHERE item_id=?", (item["item_id"],))
        # Ads already published under older rules are a person's call: named once per item, never changed by the run.
        stale: dict[str, list[str]] = {}
        channels_live: dict[str, set] = {}
        for ad in self.con.execute("SELECT a.item_id, a.channel, q.payload FROM ads a LEFT JOIN queue q ON q.id=a.queue_id WHERE a.status='live' ORDER BY a.id").fetchall():
            item = self.item(ad["item_id"])
            channels_live.setdefault(ad["item_id"], set()).add(ad["channel"])
            problem = validate.breaks_rules(self.pack, "ad", ad["channel"], db.loads(ad["payload"], {}), db.loads(item["data"], {}) if item else None) if ad["payload"] else None
            if problem:
                stale.setdefault(ad["item_id"], []).append(f"{ad['channel']}: {problem}")
        for item_id, problems in stale.items():
            item = self.item(item_id)
            self.flag_once(item_id, f"{self.title(db.loads(item['data'], {})) if item else item_id}: {len(problems)} live ad(s) no longer fit the rules ({one_line('; '.join(problems), 200)}); take them down or re-advertise")
        for item_id, live_on in channels_live.items():
            missing = [c for c in self.pack["channels"] if c not in live_on]
            item = self.item(item_id)
            if missing and item_id not in stale and item and not item["flagged"] and not self.open_queue(item_id=item_id, kinds=("ad",)):
                self.flag_once(item_id, f"{self.title(db.loads(item['data'], {}))}: live on {', '.join(sorted(live_on))} only; nothing is live or waiting for {', '.join(missing)}")

    def flag_once(self, ref: str, summary: str) -> None:
        """A flag for something that stays true run after run: raised one time, not again after a person has closed it."""
        summary = one_line(summary)
        if not self.con.execute("SELECT 1 FROM handoffs WHERE kind='flag' AND ref=? AND summary=? AND status NOT LIKE 'closed: the description was read%'", (ref, summary)).fetchone():
            self.flag(ref, summary)
            self.decide(ref, "flag", summary)
        else:
            self.decide(ref, "skip", f"already flagged in an earlier run and unchanged: {summary}")

    def own_flag(self, ref: str, summary: str) -> None:
        """Notes which open flag the description check raised, so it can close that one later and no other."""
        self.con.execute("INSERT OR IGNORE INTO condition_flags(handoff_id) SELECT id FROM handoffs WHERE kind='flag' AND ref=? AND summary=? AND status='open'",
                         (ref, one_line(summary)))

    def carry_conditions(self) -> None:
        """One time per memory file, before today's feed is read: a defect an earlier version found is entered into the
        history under the stamp of the description it was found in (the one memory still holds), whatever stamp format
        that version used, and its open flag is noted as the description check's own."""
        if self.con.execute("SELECT 1 FROM meta WHERE key='conditions_carried'").fetchone():
            return
        field = self.pack["feed"]["description"]
        for item in self.con.execute("SELECT item_id, data, condition FROM items WHERE condition NOT IN ('', ?)", (UNCHECKED,)).fetchall():
            safe = validate.clean_description(db.loads(item["data"], {}).get(field, ""), self.pack)[0]
            if safe:
                self.con.execute("INSERT OR IGNORE INTO item_conditions(item_id, stamp, said) VALUES (?,?,?)", (item["item_id"], describe_stamp(safe), item["condition"]))
        self.con.execute("INSERT OR IGNORE INTO condition_flags(handoff_id) SELECT id FROM handoffs WHERE kind='flag' AND status='open' AND ("
                         "summary LIKE '%: read the drafts and decide what buyers are told before approving. The analyst reports a defect or condition in the description: \"%' "
                         "OR summary LIKE '%: the analyst gave no verdict on this description (\"%so nobody checked it for defects: read it and the drafts before approving')")
        self.con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('conditions_carried', '1')")

    def present(self, item_id: str) -> bool:
        """The item has live ads or ad drafts waiting for a decision."""
        return bool(self.con.execute("SELECT 1 FROM ads WHERE item_id=? AND status='live'", (item_id,)).fetchone()
                    or self.open_queue(item_id=item_id, kinds=("ad",)))

    def suppressed(self, email: str):
        return self.con.execute("SELECT * FROM suppression WHERE email=?", (email,)).fetchone()

    # ------------------------------------------------------------ take-downs

    def takedown(self, item_id: str, why: str) -> int:
        """Withdraws open drafts for the item and takes its live ads down. Returns live ads affected."""
        for row in self.open_queue(item_id=item_id):
            self.withdraw(row, f"{item_id} is no longer for sale ({why})")
        live = self.con.execute("SELECT * FROM ads WHERE item_id=? AND status='live'", (item_id,)).fetchall()
        if not live:
            return 0
        channels = sorted({a["channel"] for a in live})
        payload = {"item_id": item_id, "action": "take down", "channels": channels, "ad_ids": [a["id"] for a in live]}
        reason = f"{item_id} {why}: take down the live ads on {', '.join(channels)}"
        if self.pack["takedown"].get("requires_approval"):
            if any(item_id in db.loads(q["item_ids"], []) for q in self.con.execute(
                    "SELECT item_ids FROM queue WHERE kind='takedown' AND status IN ('pending','approved')")):
                return len(live)  # a take-down for this item is already waiting
            self.con.execute(
                "INSERT INTO queue(run_id, kind, item_ids, payload, reason, status, created_at) VALUES (?,?,?,?,?,?,?)",
                (self.run_id, "takedown", db.dumps([item_id]), db.dumps(payload), reason, "pending", db.now()),
            )
        else:
            self.con.execute(
                "UPDATE ads SET status='taken_down', ended_at=?, end_reason=? WHERE item_id=? AND status='live'",
                (db.now(), why, item_id),
            )
            cur = self.con.execute(
                "INSERT INTO queue(run_id, kind, item_ids, payload, reason, status, created_at, decided_at, decided_by, note) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (self.run_id, "takedown", db.dumps([item_id]), db.dumps(payload), reason, "published", db.now(), db.now(),
                 "auto: safety rule", "applied in the same run; a take-down only removes ads"),
            )
            self.auto_published.append(cur.lastrowid)
        return len(live)

    # ------------------------------------------------------------ memory loads

    def load_suppression(self, rows: list[dict] | None) -> None:
        """The unsubscribe log. Until one clean log has been loaded, no email is drafted: opt-outs could not be checked."""
        needed = self.pack["email"].get("require_unsubscribe_log", True)
        if rows is None:
            if needed and not self.con.execute("SELECT 1 FROM meta WHERE key='unsub_log_ok'").fetchone():
                self.emails_blocked = ("no clean unsubscribe log has been loaded yet, so opt-outs cannot be checked "
                                       "(supply the file, with only its header line if nobody has opted out)")
            return
        unreadable = False
        for row in rows:
            # every cell is read, and what an unquoted comma pushed past the header too: a missed address is a person contacted after opting out
            raw = " ".join(str(v) for k, v in row.items() if k != ROW_PROBLEM and v).lower()
            if not raw:
                continue
            found = [m.group(0) for m in EMAIL.finditer(raw)]
            if not found:
                self.flag("unsubscribe log", f"an unsubscribe-log entry holds no readable address: '{one_line(raw, 60)}'")
                self.decide("unsubscribe log", "flag", f"entry '{one_line(raw, 60)}' is not an address; no email is drafted until a clean log is loaded")
                unreadable = True
                continue
            for email in found:
                if self.suppressed(email):
                    continue
                self.con.execute("INSERT INTO suppression(email, source, at) VALUES (?,?,?)",
                                 (email, "unsubscribe_log", row.get("unsubscribed_at", "")))
                self.decide(email, "suppress", "on the unsubscribe log: never emailed")
        if unreadable:
            self.con.execute("DELETE FROM meta WHERE key='unsub_log_ok'")
            self.emails_blocked = "the unsubscribe log holds an entry that is not a readable address"
        else:
            self.con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('unsub_log_ok', '1')")

    def load_watchers(self, rows: list[dict] | None) -> None:
        opt_in = self.pack["email"]["opt_in_value"]
        in_file: dict[str, dict] = {}
        for row in rows or []:
            watch_id = row.get("watch_id", "")
            if not watch_id:
                continue
            if watch_id in in_file:
                if row != in_file[watch_id]:
                    self.con.execute("UPDATE watchers SET opted_in=0 WHERE watch_id=?", (watch_id,))  # which row is right is a person's call
                    self.flag(one_line(watch_id, 40), f"the watch list has two different rows for {one_line(watch_id, 40)}; not emailed until the list has one")
                    self.decide(one_line(watch_id, 40), "skip", "two different rows for this watch id in the same file; treated as not opted in and flagged")
                continue
            in_file[watch_id] = row
            if row.get(ROW_PROBLEM):
                self.decide(one_line(watch_id, 40), "skip", f"malformed watch-list row ({row[ROW_PROBLEM]}); not loaded, not emailed")
                continue
            email = row.get("email", "").lower()
            if not EMAIL.fullmatch(email):
                email = ""
            opted = 1 if row.get("opted_in", "").upper() == str(opt_in).upper() else 0
            before = self.con.execute("SELECT email FROM watchers WHERE watch_id=?", (watch_id,)).fetchone()
            if before and before["email"] and email and before["email"] != email and self.suppressed(before["email"]) and not self.suppressed(email):
                self.con.execute("INSERT INTO suppression(email, source, at) VALUES (?,?,?)", (email, f"watch id {one_line(watch_id, 40)} opted out under an earlier address", self.run_date))
                self.decide(one_line(watch_id, 40), "suppress", f"this watch id opted out earlier under another address; the new address {email} is suppressed too")
            budget_kind, budget = parse_price(row.get("max_price", ""), "")
            max_price = budget if budget_kind == "ok" else (None if budget_kind in ("missing", "poa") else -1)  # -1: unreadable
            self.con.execute(
                "INSERT INTO watchers(watch_id, name, email, wants, max_price, opted_in, first_run) VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(watch_id) DO UPDATE SET name=excluded.name, email=excluded.email, wants=excluded.wants, "
                "max_price=excluded.max_price, opted_in=excluded.opted_in",
                (watch_id, row.get("name", ""), email, row.get("wants", ""), max_price, opted, self.run_id),
            )

    # ------------------------------------------------------------ feed: rules in code

    def process_feed(self, rows: list[dict]) -> list[dict]:
        id_field = self.pack["feed"]["id"]
        seen: dict[str, dict] = {}
        conflicts: set[str] = set()
        id_format = re.compile(self.pack["feed"].get("formats", {}).get(id_field, r".+"))
        adv = self.pack["advertise"]
        sold = lambda r: r.get(self.pack["feed"]["status"], "").lower() in adv["sold_statuses"] or r.get(self.pack["feed"]["event"], "").lower() in adv["sold_events"]
        off = lambda r: sold(r) or r.get(self.pack["feed"]["status"], "").lower() not in adv["statuses"]
        sold_words = {w.lower() for w in [*adv["sold_statuses"], *adv["sold_events"]]}
        untouched: set[str] = set()
        down_now: set[str] = set()
        for row in rows:
            item_id = canonical_id(row.get(id_field, ""))
            row[id_field] = item_id
            for name in self.pack["feed"].get("numeric_fields", []):  # 114,888 / 114888.0 / "114888 km" are 114888
                number = re.fullmatch(r"\s*(\d{1,3}(?:[.,]\d{3})+|\d+)(?:\.0{1,2})?\s*[A-Za-z]*\s*", row.get(name, ""))
                if number:  # 30.000 is thirty thousand, never 30
                    row[name] = re.sub(r"[.,]", "", number.group(1))
            if not item_id:
                self.flag("feed", f"a feed row has no stock number ({one_line(self.title(row), 80) or 'no details'})")
                self.decide("feed row", "flag", "row has no stock number; cannot be processed")
            elif not id_format.fullmatch(item_id):
                self.flag("feed", f"a feed row has a stock number that is not in the expected form: '{one_line(item_id, 40)}'")
                self.decide("feed row", "flag", f"stock number '{one_line(item_id, 40)}' is not in the expected form; row not processed")
            elif row.get(ROW_PROBLEM):
                says_sold = any(str(v).strip().lower() in sold_words for k, v in row.items() if k not in (ROW_PROBLEM, ROW_EXTRA))
                if says_sold and not self.item(item_id):
                    self.flag(item_id, f"feed row for {item_id} is malformed ({row[ROW_PROBLEM]}) and says sold; nothing is advertised for this number until the feed is clear")
                    self.decide(item_id, "flag", "malformed feed row that says sold, for a stock number not seen before; not advertised, flagged")
                    down_now.add(item_id)
                elif says_sold:  # the columns cannot be trusted, the word "sold" can: down is the safe side
                    count = self.takedown(item_id, "sold")
                    self.con.execute("UPDATE items SET status=? WHERE item_id=?", (adv["sold_statuses"][0], item_id))
                    self.flag(item_id, f"feed row for {item_id} is malformed ({row[ROW_PROBLEM]}) but says sold: {count} live ad(s) taken down; check the row")
                    self.decide(item_id, "takedown" if count else "flag", f"malformed feed row that says sold: {count} live ad(s) taken down, open drafts withdrawn, flagged")
                    down_now.add(item_id)
                else:
                    self.flag(item_id, f"feed row for {item_id} is malformed: {row[ROW_PROBLEM]}; nothing was changed for it")
                    self.decide(item_id, "flag", f"malformed feed row ({row[ROW_PROBLEM]}); not advertised, nothing taken down")
                untouched.add(item_id)
            elif item_id not in seen:
                seen[item_id] = row
            elif row == seen[item_id]:
                self.decide(item_id, "skip", "duplicate row in the same feed; processed once")
            else:
                conflicts.add(item_id)
                if sold(row) or (off(row) and not off(seen[item_id])):
                    seen[item_id] = row  # the row that takes it off sale wins, sold first: taking an ad down is the safe side
        self.in_feed = set(seen) | untouched
        self.conflicts = conflicts
        plans = []
        for item_id, row in seen.items():
            if item_id in down_now:  # another row for it could not be read and says sold: nothing is drafted from this one today
                self.decide(item_id, "skip", "another row for this stock number says sold; not advertised until the feed is clear")
                continue
            if item_id in conflicts:
                self.flag(item_id, f"{self.title(row)}: the feed has two different rows for this stock number")
                if sold(row):
                    count = self.takedown(item_id, "sold")
                    self.con.execute("UPDATE items SET status=? WHERE item_id=?", (adv["sold_statuses"][0], item_id))
                    self.decide(item_id, "takedown" if count else "flag", f"conflicting rows in the feed and one says sold: {count} live ad(s) taken down, flagged")
                elif off(row):
                    status = row.get(self.pack["feed"]["status"], "").lower()
                    shown = status if re.fullmatch(r"[a-z0-9_ -]{1,30}", status) else "not a recognised status"
                    count = self.takedown(item_id, f"status '{shown}'")
                    self.con.execute("UPDATE items SET status=? WHERE item_id=?", (status, item_id))
                    self.decide(item_id, "takedown" if count else "flag", f"conflicting rows in the feed and one has status '{shown}', which is never advertised: {count} live ad(s) taken down, flagged")
                else:
                    for draft in self.open_queue(item_id=item_id):
                        self.withdraw(draft, f"the feed has conflicting rows for {item_id}")
                        if draft["kind"] == "ad":  # still to be advertised once the feed is clear again
                            self.con.execute("UPDATE items SET owed=1 WHERE item_id=?", (item_id,))
                    self.decide(item_id, "flag", "conflicting duplicate rows in the feed; not guessed, flagged")
                continue
            if sold(row) and not self.item(item_id):
                self.flag(item_id, f"the feed marks {item_id} as sold but no {self.pack.noun} with that stock number is on file; check for a mistyped number")
                self.decide(item_id, "flag", "sold row for a stock number never seen before; nothing to take down, flagged")
                self.con.execute("INSERT OR IGNORE INTO items(item_id, data, price, status, flagged, first_run, last_run) VALUES (?,?,?,?,0,?,?)",
                                 (item_id, db.dumps(row), "", adv["sold_statuses"][0], self.run_id, self.run_id))  # so a later row is not read as brand new
                continue
            plan = self.check_item(item_id, row)
            if plan:
                plans.append(plan)
        return plans

    def check_item(self, item_id: str, row: dict) -> dict | None:
        feed, adv = self.pack["feed"], self.pack["advertise"]
        mem = self.item(item_id)
        self.ok_before[item_id] = mem["ok_price"] if mem else None
        status = row.get(feed["status"], "").lower()
        event = row.get(feed["event"], "").lower()
        kind, price = parse_price(row.get(feed["price"], ""), adv["price_on_application"])
        if not mem:  # first sight: the feed's own "old price" is the only earlier figure there is
            was_kind, was = parse_price(row.get(feed["old_price"], ""), adv["price_on_application"])
            self.ok_before[item_id] = was if was_kind == "ok" else None
        self.settle_price(item_id, price if kind == "ok" else None)
        photos = parse_int(row.get(feed["photos"], "")) if feed["photos"] else NO_COUNT
        title = self.title(row)
        live = self.con.execute("SELECT * FROM ads WHERE item_id=? AND status='live'", (item_id,)).fetchall()
        flagged, plan = 0, None

        if status in adv["sold_statuses"] or event in adv["sold_events"]:
            gone = status if status in adv["sold_statuses"] else adv["sold_statuses"][0]  # this business's own word: sold, leased
            count = self.takedown(item_id, gone)
            if count and self.pack["takedown"].get("requires_approval"):
                self.decide(item_id, "takedown", f"{gone}: take-down of {count} live ad(s) queued for approval")
            elif count:
                self.decide(item_id, "takedown", f"{gone}: {count} live ad(s) taken down in this run")
            else:
                self.decide(item_id, "skip", f"{gone}: no live ads to take down")
            status = status if status in adv["sold_statuses"] else adv["sold_statuses"][0]
        elif status not in adv["statuses"]:
            shown = status if re.fullmatch(r"[a-z0-9_ -]{1,30}", status) else "not a recognised status"
            count = self.takedown(item_id, f"status '{shown}'")
            extra = f"; {count} live ad(s) taken down" if count else ""
            self.decide(item_id, "skip", f"status '{shown}' is never advertised{extra}")
            if status not in adv.get("known_statuses", []):  # a blank or mistyped status column would quietly empty the yard
                self.flag(item_id, f"{title}: status '{shown}' is not one the rules know, so it is not advertised{extra}; check the feed")
        else:
            for stale in self.open_queue(item_id=item_id, kinds=("takedown",)):
                self.withdraw(stale, f"{item_id} is available again")
            problems = []
            known_events = {"", *(e.lower() for key in ("sold_events", "price_change_events", "new_events", "known_events") for e in adv.get(key, ["new"] if key == "new_events" else NEUTRAL_EVENTS if key == "known_events" else []))}
            if event not in known_events:
                shown = event if re.fullmatch(r"[a-z0-9_ -]{1,30}", event) else "not a recognised event"
                self.flag(item_id, f"{title}: the feed event '{shown}' is not one the rules know; it was read as no event, check whether this {self.pack.noun} is still for sale")
                self.decide(item_id, "flag", f"feed event '{shown}' is not one the rules know; treated as no event and flagged")
            low, high = adv.get("min_price"), adv.get("max_price")
            if kind == "ok" and ((low is not None and price < low) or (high is not None and price > high)):
                problems.append(f"the price {money(price)} is outside the range the rules expect ({money(low or 0)} to {money(high) if high is not None else 'no upper limit'}), so it reads as a typo")
            if photos is None:
                problems.append("photo count is missing or not a number")
            elif photos < adv["min_photos"]:
                problems.append(f"{photos} photos, needs at least {adv['min_photos']}")
            if kind == "missing":
                problems.append(f"no price and not marked {adv['price_on_application']}")
            elif kind == "invalid":
                problems.append("the price is not a valid amount")
            limit, formats = feed.get("max_field_length", 60), feed.get("formats", {})
            name_words = {w.lower() for w in feed.get("name_words_allowed", [])}
            for name in dict.fromkeys([feed["id"], *feed["title_fields"], *feed["detail_fields"]]):
                value = row.get(name, "")
                if len(value) > limit or validate.looks_like_instruction(value, self.pack) or (
                        name in formats and not re.fullmatch(formats[name], value)):
                    problems.append(f"the '{name}' field holds unexpected text, so no copy is written from it")
                elif not validate.plain_script(value):
                    problems.append(f"the '{name}' field holds letters from another alphabet, so no copy is written from it")
                elif name != feed["id"] and ([h for h in validate.banned_hits(value, self.pack) if h.lower() not in name_words] or
                                             set(validate.words_in(value)) & {w.lower() for w in feed.get("name_banned_words", [])}):
                    # these fields go into every ad and email word for word, so they get the same check as copy
                    which = sorted({h.lower() for h in validate.banned_hits(value, self.pack) if h.lower() not in name_words} |
                                   (set(validate.words_in(value)) & {w.lower() for w in feed.get("name_banned_words", [])}))
                    problems.append(f"the '{name}' field holds wording that ads may not use ({one_line(', '.join(which), 60)}), so no copy is written from it")
            if problems and live:
                problems.append(f"{len(live)} live ad(s) stay up and may be out of date")
            if problems:
                flagged = 1
                for draft in self.open_queue(item_id=item_id):
                    self.withdraw(draft, f"{item_id} no longer meets the requirements to be advertised")
                text = "; ".join(problems)
                self.flag(item_id, f"{title}: cannot be advertised yet: {text}")
                self.decide(item_id, "flag", f"not advertised, flagged for {self.pack.owner}: {text}")
            else:
                plan = self.trigger(item_id, row, mem, event, price, photos, live)
                if plan and not mem:
                    same = lambda d: tuple(" ".join(re.findall(r"[a-z0-9]+", str(d.get(f) or "").lower())) for f in [*feed["title_fields"], *feed["detail_fields"]])
                    twins = [it["item_id"] for it in self.con.execute("SELECT item_id, data FROM items WHERE item_id<>? AND status IN (%s)" % ",".join("?" * len(adv["statuses"])),
                                                                     (item_id, *adv["statuses"])) if same(db.loads(it["data"], {})) == same(row) and self.present(it["item_id"])]
                    if twins:
                        self.flag(item_id, f"{title}: same name and details as {', '.join(twins[:3])}, which is already advertised; check it is not one {self.pack.noun} under two stock numbers")
                        self.decide(item_id, "flag", f"same name and details as {', '.join(twins[:3])}, already advertised; drafted, and flagged in case it is the same {self.pack.noun}")

        price_text = str(price) if kind == "ok" else (adv["price_on_application"] if kind == "poa" else "")
        # The price a later drop is measured from moves only when this one is not in doubt, whatever the row's status:
        # a typo on a sold, deposit or photo-less row must not become its own yardstick.
        ok_price = self.ok_before[item_id]
        approved = bool(live) and all((a["price"] or "") == price_text for a in live)  # a person approved ads at exactly this price
        if kind == "ok" and (approved or (item_id not in self.price_held and not validate.price_in_doubt(self.pack, price, ok_price))):
            ok_price = price
        self.con.execute(
            "INSERT INTO items(item_id, data, price, status, flagged, first_run, last_run, ok_price) VALUES (?,?,?,?,?,?,?,?) "
            "ON CONFLICT(item_id) DO UPDATE SET data=excluded.data, price=excluded.price, status=excluded.status, "
            "flagged=excluded.flagged, last_run=excluded.last_run, ok_price=excluded.ok_price",
            (item_id, db.dumps(row), price_text, status, flagged, self.run_id, self.run_id, ok_price),
        )
        if kind == "ok" and ok_price != price and item_id not in self.price_held and status in adv["statuses"] and not flagged:
            self.too_big(item_id, title, None, price)  # in doubt, and no path above raised it (ads at POA, say): flagged here
        if item_id in self.price_settled and not plan and item_id not in self.price_held and approved:
            self.con.execute("UPDATE items SET owed=0 WHERE item_id=?", (item_id,))
        if plan or item_id in self.price_held:  # stays owed until its drafts are queued: through failed copy, a full run, a price change or a price on hold
            self.con.execute("UPDATE items SET owed=1 WHERE item_id=?", (item_id,))
        return plan

    def trigger(self, item_id, row, mem, event, price, photos, live) -> dict | None:
        """The item may be advertised. Decide whether this feed row is a reason to."""
        feed, adv = self.pack["feed"], self.pack["advertise"]
        threshold = 0
        poa = adv["price_on_application"]
        current = str(price) if price is not None else poa
        price_label = money(price) if price is not None else adv["poa_text"]
        drafts = self.open_queue(item_id=item_id, kinds=("ad",))
        present = bool(live or drafts)  # the item has live ads or drafts waiting for approval
        base = {"id": item_id, "row": row, "price": price, "old_price": None}

        def withdraw_drafts(why: str) -> None:
            for draft in drafts + self.open_queue(item_id=item_id, kinds=("email",)):  # an unsent email shows the old price too
                self.withdraw(draft, why)

        cap = adv.get("max_draft_attempts", 3)
        retry = mem["retry"] if mem else 0
        if mem and retry and (mem["price"] or "") != current:  # a new price is a new start for copy that kept failing
            self.con.execute("UPDATE items SET retry=0 WHERE item_id=?", (item_id,))
            retry = 0

        def go(plan: dict, withdraw: str | None = None, fresh: bool = False) -> dict | None:
            """Every reason to advertise passes here: a rejection, the retry limit and the typo check hold whatever the reason."""
            if not feed["photos"] and plan.get("reason"):  # this business counts no photos: its reasons do not mention them
                plan["reason"] = re.sub(r"[,;:]?\s*%d photos\b" % NO_COUNT, "", plan["reason"])
            if retry >= cap:
                self.decide(item_id, "skip", f"copy failed the checks in {retry} runs; not retried again, see the flags")
                return None
            who = None if fresh else self.rejected_at(item_id, current, live)
            if who:
                self.decide(item_id, "skip", f"ads were rejected by {who} at this price; not drafted again until the price changes")
                return None
            if not plan.get("probe") and not plan.get("reused"):
                shown = [int(a["price"]) for a in live if (a["price"] or "").isdigit()]
                shown += [int(p) for p in (db.loads(d["payload"], {}).get("price") for d in drafts) if str(p or "").isdigit()]
                shown += [int(mem["price"])] if mem and (mem["price"] or "").isdigit() else []
                if self.too_big(item_id, self.title(row), shown[0] if shown else None, price):
                    return None
            if withdraw:
                withdraw_drafts(withdraw)
            return plan

        was = (mem["status"] if mem else "") or ""
        was = was if re.fullmatch(r"[a-z0-9_ -]{1,30}", was) else "not a recognised status"
        if mem and mem["status"] in adv["sold_statuses"]:
            return go({**base, "trigger": "new", "reason": f"back in the feed as available after being sold; {photos} photos, {price_label}"}, fresh=True)
        if mem and mem["flagged"] and not present:
            return go({**base, "trigger": "new", "reason": f"was flagged, now meets the requirements: {photos} photos, {price_label}"})
        if mem and mem["status"] not in adv["statuses"] and not present:
            return go({**base, "trigger": "new", "reason": f"available again (was '{was}'); {photos} photos, {price_label}"})

        if mem and mem["owed"] and not present:  # decided earlier, never queued: the copy failed, the run was full, or a draft was withdrawn
            why = "copy failed the checks in an earlier run, trying again" if retry else "held over from an earlier run"
            return go({**base, "trigger": "new", "owed": True, "reason": f"{why}; {photos} photos, {price_label}"})

        # A correction in the feed that leaves the price alone still changes what an ad may say.
        def shown_data(data: dict) -> tuple:
            return tuple(" ".join(re.findall(r"[a-z0-9]+", (data.get(f) or "").lower())) for f in [*feed["title_fields"], *feed["detail_fields"], feed["description"]])
        changed = bool(mem and present and shown_data(db.loads(mem["data"], {})) != shown_data(row))
        if changed and drafts and not live:
            return go({**base, "trigger": "redraft", "reason": f"the feed changed this {self.pack.noun}'s details before the first ads were approved; drafts rewritten from the current data ({price_label})"},
                      f"the feed changed this {self.pack.noun}'s details before the drafts were approved")
        if changed and live:
            titles = feed["title_fields"]
            core = titles[:-1] if len(titles) >= 4 else titles  # with four or more, the last one (a variant, a trim) is corrected often: it does not decide
            squash = lambda d, f: re.sub(r"[^a-z0-9]", "", str(d.get(f) or "").lower())
            before = db.loads(mem["data"], {})
            other = [f for f in core if squash(before, f) and squash(row, f) and not same_name(squash(before, f), squash(row, f))]
            if other:  # a make or model that is neither the old one nor a fuller spelling of it: another item under a reused number
                self.ok_before[item_id] = None  # the old item's price says nothing about this one
                self.con.execute("UPDATE items SET ok_price=NULL WHERE item_id=?", (item_id,))
                count = self.takedown(item_id, f"the stock number now belongs to another {self.pack.noun}")
                self.flag(item_id, f"{self.title(row)}: stock number {item_id} was advertised as {one_line(self.title(db.loads(mem['data'], {})), 60)}; those {count} live ad(s) were taken down and this {self.pack.noun} is drafted as new")
                self.decide(item_id, "takedown", f"the stock number now names a different {self.pack.noun}: {count} live ad(s) for the old one taken down")
                return go({**base, "trigger": "new", "reused": True, "reason": f"new {self.pack.noun} under a reused stock number; {photos} photos, {price_label}"}, fresh=True)
            for draft in drafts:
                self.withdraw(draft, f"the feed changed this {self.pack.noun}'s details after the draft was written")
            drafts = []
            self.flag(item_id, f"{self.title(row)}: the feed changed this {self.pack.noun}'s details (name, details or description) but the live ads still show the old ones")
            self.decide(item_id, "flag", "details changed in the feed while ads are live; flagged, since a change of details alone is not a reason to re-advertise")
            if all((a["price"] or "") == current for a in live):
                return None  # otherwise the price logic below writes the waiting price drop again, from the current data

        # Rejected at another price and nothing live: any price change is a new start, whatever the feed calls the row.
        latest = self.con.execute("SELECT * FROM queue WHERE kind='ad' AND item_ids=? ORDER BY id DESC LIMIT 1", (db.dumps([item_id]),)).fetchone()
        if mem and not present and latest and latest["status"] == "rejected" and db.loads(latest["payload"], {}).get("price") != current:
            return go({**base, "trigger": "new", "reason": f"ads were rejected at the old price; the price is now {price_label}, so drafted again"})

        # Drafts that were never published and now show an out-of-date price are rewritten, whatever the size of the change.
        if drafts and not live and mem and any(db.loads(d["payload"], {}).get("price") != current for d in drafts):
            return go({**base, "trigger": "redraft", "reason": f"price changed to {price_label} before the first ads were approved; drafts rewritten at the current price"},
                      f"the price changed to {price_label} before the drafts were approved")

        # The price a buyer can see today: the live ad's price if there is one, else what memory holds, else the feed's old price.
        seen = [a["price"] for a in live if (a["price"] or "").isdigit()]
        if live:
            baseline, baseline_text = (int(seen[0]) if seen else None), (live[0]["price"] or "")
        elif mem and (mem["price"] or "").isdigit():
            baseline, baseline_text = int(mem["price"]), mem["price"]
        else:
            baseline = parse_price(row.get(feed["old_price"], ""), poa)[1]
            baseline_text = str(baseline) if baseline is not None else ""

        if event in adv["price_change_events"] or (present and baseline_text != current):
            if baseline is None or price is None:
                if not mem and not present:
                    self.flag(item_id, f"{self.title(row)}: first seen as a price change with no old price, so the drop cannot be judged")
                    self.decide(item_id, "flag", "first seen as a price change without an old price; not advertised, flagged")
                elif live and baseline_text != current:
                    old_label = money(baseline) if baseline is not None else adv["poa_text"]
                    if drafts and all(db.loads(d["payload"], {}).get("price") == current for d in drafts):
                        self.decide(item_id, "skip", f"corrected drafts at {price_label} are already waiting for a decision")
                        return None
                    plan = go({**base, "trigger": "redraft", "reason": f"price changed from {old_label} to {price_label} while ads are live: corrected drafts queued, the live ads stay up until they are approved"},
                              f"superseded by the price {price_label}")
                    self.flag_once(item_id, f"{self.title(row)}: price is now {price_label} but the live ads show {old_label}; " +
                                   ("corrected drafts are in the queue" if plan else "no corrected drafts are queued, so the live ads are out of date"))
                    return plan
                else:
                    self.decide(item_id, "skip", "price change without two comparable prices; not re-advertised")
                return None
            drop = baseline - price
            threshold = self.pack.drop_needed(baseline)
            if drop >= threshold:
                if drafts and all(db.loads(d["payload"], {}).get("price") == current for d in drafts):
                    self.decide(item_id, "skip", f"drafts at {money(price)} are already waiting for a decision; not drafted again")
                    return None
                if self.too_big(item_id, self.title(row), baseline, price):
                    return None
                return go({**base, "trigger": "price_drop", "old_price": baseline,
                           "reason": f"price dropped from {money(baseline)} to {money(price)}: {money(drop)} meets the {money(threshold)} threshold"},
                          f"superseded by the new price {money(price)}")
            if drop > 0:
                against = " against the live ad" if live else ""
                self.decide(item_id, "skip", f"price drop of {money(drop)} ({money(baseline)} to {money(price)}){against} is under {money(threshold)}; not re-advertised")
            elif drop < 0:
                limit = adv.get("max_price_drop_percent", 100)
                if live and limit < 100 and price * (100 - limit) > baseline * 100:  # a jump that large reads as a typo: nothing is drafted at it
                    self.flag_once(item_id, f"{self.title(row)}: price rose from {money(baseline)} to {money(price)}, which is unusually large and may be a typo; nothing is drafted at it, live ads still show the old price")
                elif live:
                    if drafts and all(db.loads(d["payload"], {}).get("price") == current for d in drafts):
                        self.decide(item_id, "skip", f"corrected drafts at {money(price)} are already waiting for a decision")
                        return None
                    plan = go({**base, "trigger": "redraft", "reason": f"price rose from {money(baseline)} to {money(price)} while ads are live: corrected drafts queued, the live ads stay up until they are approved"},
                              f"superseded by the price {money(price)}")
                    self.flag_once(item_id, f"{self.title(row)}: price rose from {money(baseline)} to {money(price)}; live ads still show the old price, " +
                                   ("corrected drafts are in the queue" if plan else "no corrected drafts are queued, so the live ads are out of date"))
                    return plan
                else:
                    self.decide(item_id, "skip", f"price rose by {money(-drop)}; a rise is not a reason to advertise")
            else:
                self.decide(item_id, "skip", "price change event but the price is the same; not re-advertised")
            return None

        if present:
            self.decide(item_id, "skip", "already advertised and nothing changed")
            return None
        if not mem:
            return go({**base, "trigger": "new", "reason": f"new to the feed, {row.get(feed['status'], '').lower() or 'available'}, {photos} photos, {price_label}"})
        if event in adv.get("new_events", ["new"]):
            return go({**base, "trigger": "new", "reason": f"listed as new again and not advertised yet; {photos} photos, {price_label}"})
        if go({"probe": True}) is None:  # a rejection or the retry limit is why nothing happens, and it said so
            return None
        self.decide(item_id, "skip", "seen before and not advertised; nothing in this row makes it advertisable now")
        return None

    # ------------------------------------------------------------ replies

    FILLER = set("i'd id pls thx ta please thanks thank you me now from your the this that list lists mailing emails email all kindly hi hello dear regards "
                 "cheers and to of my it these any more sending us address off im i'm am want would like can could just asap "
                 "immediately team sir madam".split())

    def reads_stop(self, message: str, name: str = "") -> tuple[bool, bool, bool]:
        """(a plain request to stop and nothing else, stop wording in the sender's own words, stop wording only under a quote).

        Our own unsubscribe line and dealer line are taken out first: a quoted copy of our email holds the word
        "Unsubscribe" too, and a mail client may wrap, quote-mark or restyle that copy, so both are compared on bare
        words. Only the first value ever opts anyone out; the other two send the reply to a person."""
        patterns = self.pack.patterns("replies", "unsubscribe_patterns")
        straight = (message or "").replace("’", "'").replace("‘", "'")
        plain = lambda t: re.sub(r"\s+", " ", re.sub(r"[>*_]", " ", t)).strip()
        quote = re.search(r"(^|\s)>|\bOn [^\n]{0,100}?\bwrote:|-{2,}\s*Original Message|\bFrom:\s|forwarded message|\bSent from my\b", straight, re.IGNORECASE)
        text, above = plain(straight), plain(straight[:quote.start()] if quote else straight)
        for line in (self.pack["email"]["unsubscribe_line"], self.pack.footer):
            ours = re.escape(plain(line.replace("’", "'")))
            text, above = re.sub(ours, " ", text, flags=re.IGNORECASE), re.sub(ours, " ", above, flags=re.IGNORECASE)
        said_above = any(p.search(above) for p in patterns)
        said_below = not said_above and any(p.search(text) for p in patterns)
        negated = re.search(r"\b(do not|don'?t|never|not)\s+(unsubscribe|opt|remove|take me off)", above, re.IGNORECASE)
        rest = above
        for p in patterns:
            rest = p.sub(" ", rest)
        ignore = self.FILLER | set(re.findall(r"[a-z']{2,}", (name or "").lower()))
        rest = [w for w in re.findall(r"[a-z']{2,}|\d", rest.lower()) if w not in ignore]
        return bool(said_above and not rest and not negated), said_above, said_below

    def watcher_by_id(self, ref: str):
        """The watcher a reference names: the exact id, or the same id in another case when only one watcher has it."""
        exact = self.con.execute("SELECT * FROM watchers WHERE watch_id=?", (ref,)).fetchone()
        if exact:
            return exact
        close = self.con.execute("SELECT * FROM watchers WHERE watch_id=? COLLATE NOCASE", (ref,)).fetchall()
        return close[0] if len(close) == 1 else None

    def sender(self, ref: str):
        """(watcher on file, address) behind a reply reference: a watch id, or an address, bare or decorated."""
        watcher = self.watcher_by_id(ref)
        address = EMAIL.search((ref or "").lower())
        if not watcher and address:
            watcher = self.con.execute("SELECT * FROM watchers WHERE email=? ORDER BY watch_id", (address.group(0),)).fetchone()
        return watcher, (watcher["email"] if watcher else (address.group(0) if address else ""))

    def by_optout_channel(self, row: dict) -> bool:
        return row.get("channel", "").strip().lower() in [c.lower() for c in self.pack["replies"].get("optout_channels", ["email"])]

    def plain_optouts(self, rows: list[dict] | None, why: str = "recorded although the run stopped") -> int:
        """Opt-outs that need no model: recorded even when the rest of the run cannot go ahead. Nothing else is touched."""
        count = 0
        for row in rows or []:
            watcher, email = self.sender(row.get("reply_to", ""))
            plain = self.reads_stop(row.get("message", ""), watcher["name"] if watcher else "")[0]
            if plain and email and self.by_optout_channel(row) and not row.get(ROW_PROBLEM) and not row.get(ROW_CUT) and not self.suppressed(email):
                self.con.execute("INSERT INTO suppression(email, source, at) VALUES (?,?,?)",
                                 (email, f"reply via {row.get('channel', '')}", row.get("received_at", "")))
                for draft in self.open_queue(recipient=email, kinds=("email",)):
                    self.withdraw(draft, f"{email} unsubscribed")
                self.decide(f"reply {one_line(row.get('reply_to', ''), 40)}", "unsubscribe", f"asked to stop: {email} is suppressed for good ({why})")
                count += 1
        return count

    def sold_takedowns(self, rows: list[dict] | None) -> int:
        """Take-downs for cars the feed marks sold: applied even when the rest of the run cannot go ahead."""
        feed, adv, count = self.pack["feed"], self.pack["advertise"], 0
        for row in rows or []:
            item_id = canonical_id(row.get(feed["id"], ""))
            sold = row.get(feed["status"], "").lower() in adv["sold_statuses"] or row.get(feed["event"], "").lower() in adv["sold_events"]
            if not (sold and not row.get(ROW_PROBLEM) and self.item(item_id)):
                continue
            waiting = bool(self.open_queue(item_id=item_id))
            if self.takedown(item_id, "sold") or waiting:
                self.con.execute("UPDATE items SET status=? WHERE item_id=?", (adv["sold_statuses"][0], item_id))
                self.decide(item_id, "takedown", "marked sold in the feed: live ads taken down and open drafts withdrawn although the run stopped")
                count += 1
        return count

    def process_replies(self, rows: list[dict] | None) -> None:
        fresh = []
        for row in rows or []:
            if row.get(ROW_EXTRA):  # an unquoted comma cut the message: put it back together, and trust the row less
                row["message"] = f"{row.get('message', '')},{row.pop(ROW_EXTRA)}"
            digest = hashlib.sha256(db.dumps(row).encode()).hexdigest()
            core = hashlib.sha256(db.dumps(["reply", row.get("reply_to", "").strip().lower(), row.get("channel", "").strip().lower(),
                                            row.get("received_at", "").strip(), " ".join(row.get("message", "").split())]).encode()).hexdigest()
            if self.con.execute("SELECT 1 FROM replies_seen WHERE hash IN (?,?)", (digest, core)).fetchone():
                continue
            self.con.execute("INSERT OR IGNORE INTO replies_seen(hash, run_id) VALUES (?,?)", (core, self.run_id))
            row["_core"] = core
            fresh.append(row)
        limit = self.pack["replies"].get("max_per_run", 200)
        if len(fresh) > limit:  # the rest are not marked as seen, so the next run reads them
            for row in fresh[limit:]:
                self.con.execute("DELETE FROM replies_seen WHERE hash=?", (row["_core"],))
            self.flag("replies", f"the replies file holds {len(fresh)} new replies; {limit} were read in this run, the rest follow in the next")
            self.decide("replies", "defer", f"{len(fresh) - limit} replies over the limit of {limit} per run are read in the next run")
            self.plain_optouts(fresh[limit:], "recorded now; the rest of that reply is read in the next run")  # an opt-out never waits its turn
            for row in fresh[limit:]:  # and wording that may be one holds that address until its reply is read
                watcher, email = self.sender(row.get("reply_to", ""))
                if email and not self.suppressed(email) and any(self.reads_stop(f"{row.get('message', '')} {row.get(ROW_CUT, '')}")[1:]):
                    self.held_addresses.add(email)
                    self.decide(f"reply {one_line(row.get('reply_to', ''), 40)}", "skip", f"a reply waiting for the next run may ask to stop: {email} is not emailed in this run")
            fresh = fresh[:limit]
        if not fresh:
            return
        adv = self.pack["advertise"]
        unsub_patterns = self.pack.patterns("replies", "unsubscribe_patterns")
        context = []
        for index, row in enumerate(fresh):
            ref = row.get("reply_to", "")
            watcher = self.watcher_by_id(ref)
            address = EMAIL.search(ref.lower())  # the reply may be referenced by the sender's address, bare or decorated
            if not watcher and address:
                watcher = self.con.execute("SELECT * FROM watchers WHERE email=? ORDER BY watch_id", (address.group(0),)).fetchone()
            item = self.con.execute("SELECT * FROM items WHERE item_id=? COLLATE NOCASE", (ref,)).fetchone()
            about = []
            if item:
                about.append(item)
            elif watcher and watcher["email"]:
                for contact in self.con.execute("SELECT item_id FROM contacts WHERE email=?", (watcher["email"],)):
                    found = self.item(contact["item_id"])
                    if found:
                        about.append(found)
            context.append({"row": row, "watcher": watcher, "item": item, "about": about})
        gone = [self.title(db.loads(it["data"], {})) for it in self.con.execute(
            f"SELECT data FROM items WHERE status IN ({','.join('?' * len(adv['sold_statuses']))}) ORDER BY rowid DESC LIMIT 20", tuple(adv["sold_statuses"]))]
        by_index = {}
        for i, c in enumerate(context):  # one call per reply: a hostile message cannot steer how the others are read
            data = {"replies": [{"index": 0, "channel": c["row"].get("channel", ""), "message": c["row"].get("message", ""),
                                 "items_this_reply_is_about": [
                                     {"item": self.title(db.loads(it["data"], {})), "status": it["status"]} for it in c["about"]]}],
                    "recently_sold_items": gone}  # so "is the X still there?" about a sold X is read as that, whoever asks
            try:
                result = self.llm.call("analyst", "classify_replies", roles.classify_system(self.pack), data, roles.classify_schema(self.pack))
            except LLMRefusal:
                self.decide(f"reply {one_line(c['row'].get('reply_to', ''), 40) or '?'}", "note", "the analyst declined to classify this reply; handed off unclassified")
                continue
            found = [r for r in validate.as_list(validate.as_dict(result).get("replies")) if isinstance(r, dict)]
            if found:
                by_index[i] = found[0]
        categories = self.pack.categories
        sold_category = self.pack["replies"].get("sold_category") or next((c for c in categories if c.startswith("sold")), None)
        own_lines = [self.pack["email"]["unsubscribe_line"], self.pack.footer]

        for index, entry in enumerate(context):
            row, watcher = entry["row"], entry["watcher"]
            ref, message = row.get("reply_to", ""), row.get("message", "")
            verdict = by_index.get(index, {})
            category = verdict.get("category") if verdict.get("category") in categories else "other"
            summary = one_line(validate.model_text(verdict.get("summary"), keep_newlines=False) or "reply could not be summarised; read the message", 200)
            if not message.strip():
                summary = "empty message; nothing to act on"
            # Our own unsubscribe line and dealer line are taken out first (a quoted copy of our email holds the word
            # "Unsubscribe" too). What the sender wrote above any quote decides; opt-out wording that only shows up
            # further down may be theirs or may be quoted, so a person decides.
            malformed = bool(row.get(ROW_PROBLEM))  # the columns of this row cannot be trusted, so it never opts anyone out
            said_stop, said_above, said_below = self.reads_stop(message, watcher["name"] if watcher else "")
            cut = row.get(ROW_CUT, "")
            if cut:  # the message was longer than a cell may be: what was cut off is still read for a request to stop
                said_stop = False
                said_below = said_below or (not said_above and any(self.reads_stop(cut)[1:]))
            said_stop = said_stop and not malformed
            if malformed and not (said_above or said_below):  # the wording may sit in the wrong cell
                said_below = any(self.reads_stop(str(v))[1] for k, v in row.items() if k != ROW_PROBLEM and v)
            model_stop = verdict.get("asks_to_stop") is True or category == "unsubscribe"
            subject = f"reply {one_line(ref, 40) or '?'}"
            address = EMAIL.search(ref.lower())
            email = watcher["email"] if watcher else (address.group(0) if address else "")
            if malformed and not watcher and (said_above or said_below):  # the sender may sit in any cell of a row like this
                cells = [part.strip() for k, v in row.items() if k != ROW_PROBLEM and v for part in str(v).split(",") if part.strip()]
                found = [m.group(0) for m in EMAIL.finditer(" ".join(cells).lower())]
                on_list = [a for a in found if self.con.execute("SELECT 1 FROM watchers WHERE email=?", (a,)).fetchone()]
                by_id = self.con.execute(f"SELECT email FROM watchers WHERE watch_id COLLATE NOCASE IN ({','.join('?' * len(cells))})", cells).fetchone() if cells else None
                email = on_list[0] if on_list else (by_id["email"] if by_id else (email or (found[0] if found else "")))  # someone on the watch list first
            name = watcher["name"] if watcher else email
            channel = row.get("channel", "").strip().lower()
            by_email = self.by_optout_channel(row)
            definite = said_stop and by_email and bool(email)
            if definite:
                category = "unsubscribe"
                if not self.suppressed(email):
                    self.con.execute("INSERT INTO suppression(email, source, at) VALUES (?,?,?)",
                                     (email, f"reply via {row.get('channel', '')}", row.get("received_at", "")))
                for draft in self.open_queue(recipient=email, kinds=("email",)):
                    self.withdraw(draft, f"{email} unsubscribed")
                self.decide(subject, "unsubscribe", f"{one_line(name, 40)} asked to stop: {email} is suppressed for good, no reply is sent")
            elif said_above and not email:
                category = "other"
                summary = f"Asks to unsubscribe but the sender is not on the watch list. {summary}"
            elif said_above or said_below or model_stop:
                # An opt-out is permanent, so it is never recorded on a guess: not on the model's reading alone, not from
                # wording under a quote, not from a channel that does not prove who wrote. Until a person resolves it,
                # no email is drafted or published for this address.
                why = ("said on a channel other than email" if said_above and not by_email else "it comes with other text or a question" if said_above else
                       f"the message was cut at {MAX_FIELD} characters and the wording is in the part that was cut" if said_below and cut else
                       "the wording is below a quoted message" if said_below else "the analyst read part of it that way")
                category = "possible_unsubscribe"
                summary = f"May be asking to stop ({why}). No email goes to {email or 'this sender'} until this is resolved (bot resolve). {summary}"
            if category != "unsubscribe":
                notes = []
                if cut:
                    notes.append(f"the message was longer than {MAX_FIELD} characters and was cut; read the original")
                if malformed:
                    notes.append("the row did not match the file's columns (an unquoted comma?); the message was put back together, check it")
                if not watcher and not entry["item"]:
                    notes.append(f"'{one_line(ref, 40)}' matches no {self.pack.noun} or watcher on file")
                if validate.looks_like_instruction(message, self.pack):
                    notes.append("the message holds instruction-like text; treat the summary with care")
                sold = [it["item_id"] for it in entry["about"] if it["status"] in adv["sold_statuses"]]
                if sold:
                    notes.append(f"stock {', '.join(sold)} is {self.pack['advertise']['sold_statuses'][0]}")
                    if category in ("other", "viewing_request") and sold_category:
                        category = sold_category
                full = summary + (f" [{'; '.join(notes)}]" if notes else "")
                self.con.execute(
                    "INSERT INTO handoffs(run_id, kind, ref, channel, received_at, message, category, summary, owner, status, created_at, message_from) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (self.run_id, "reply", ref, row.get("channel", ""), row.get("received_at", ""), message, category,
                     one_line(full), self.pack.owner, "open", db.now(), email),
                )
                self.decide(subject, "handoff", f"to {self.pack.owner} ({category.replace('_', ' ')}): {full}")

    # ------------------------------------------------------------ drafting ads

    def vet_facts(self, plans: list[dict]) -> None:
        """Analyst: which facts in each description may an ad state. Code re-checks every one."""
        field = self.pack["feed"]["description"]
        todo = []
        for plan in plans:
            raw = plan["row"].get(field, "")
            safe, cut = validate.clean_description(raw, self.pack)
            plan.update(safe_description=safe, facts=[], flags=[])
            if cut:
                plan["flags"].append("feed_text_suspicious")
                self.flag(plan["id"], f"{self.title(plan['row'])}: the feed description holds instruction-like text, which was ignored: \"{one_line(cut, 120)}\"")
                self.decide(plan["id"], "ignore", "instruction-like text in the description treated as data and ignored; price and claims come from the feed fields only")
            if safe:
                todo.append(plan)
            else:  # nothing to read: what was known about an earlier description no longer applies
                self.con.execute("UPDATE items SET condition='', condition_of=? WHERE item_id=?", (describe_stamp(""), plan["id"]))
        if not todo:
            return
        size = max(1, self.pack["advertise"].get("vet_items_per_call", 10))  # a large feed is vetted in several calls
        answers: list = []
        for start in range(0, len(todo), size):
            data = {"items": [{"id": p["id"], "item": self.title(p["row"]), "description": p["safe_description"]} for p in todo[start:start + size]]}  # never the cut-off part
            try:
                answers += validate.as_list(validate.as_dict(self.llm.call("analyst", "vet_facts", roles.vet_system(self.pack), data, roles.VET_SCHEMA)).get("items"))
            except LLMRefusal:  # no vetted facts: ads are then written from the structured fields alone
                self.decide("descriptions", "note", "the analyst declined to vet some descriptions; those ads use the structured fields only")
        by_id: dict = {}
        for r in answers:
            if isinstance(r, dict) and isinstance(r.get("id"), str):
                first = by_id.get(r["id"])
                seen = (first["_conditions"] if first else []) + [r.get("conditions")]
                by_id[r["id"]] = {**r, "_conditions": seen, "suspicious": bool((first or {}).get("suspicious") or r.get("suspicious")),
                                  "suspicious_reason": r.get("suspicious_reason") or (first or {}).get("suspicious_reason")}
        fact_banned = {w.lower() for w in self.pack["feed"].get("fact_banned_words", [])}
        for plan in todo:
            verdict = by_id.get(plan["id"], {})
            kept, dropped = [], []
            for fact in validate.as_list(verdict.get("facts"))[:8]:
                fact = one_line(validate.model_text(fact, keep_newlines=False), 80)
                if not fact:
                    continue
                banned = bool(validate.banned_hits(fact, self.pack)) or bool(fact_banned & set(validate.words_in(fact))) or bool(
                    re.search(r"[<>{}\[\]|\\]|https?:|www\.|@|(\b(zero|oh|one|two|three|four|five|six|seven|eight|nine)\b[\s,-]*){4,}", fact, re.IGNORECASE)) or bool(
                    re.search(r"(?<![\d/.])\d{4,}(?![\d/]|\s?(?:km|kms|kw|cc|kg|mm|nm|rpm|l)\b)", fact.replace(",", ""), re.IGNORECASE))  # a bare large number reads as a price
                if validate.grounded(fact, plan["safe_description"]) and not banned and not validate.money_in(fact) and validate.plain_script(fact):
                    kept.append(fact)
                else:
                    dropped.append(fact)
            plan["facts"] = kept
            if dropped:
                self.decide(plan["id"], "drop fact", f"not backed by the safe part of the description, left out: {'; '.join(dropped)}")
            # What the description says and the copy will not: named, so nothing is left out silently, and when it reads
            # like a defect or a condition a buyer should know about, a person decides before any draft is approved.
            unused = [c for c in validate.clauses(plan["safe_description"]) if not any(validate.grounded(c, fact) or validate.grounded(fact, c) for fact in kept)]
            said = [validate._norm(d) for d in dropped]  # already named in the line above, whole or in pieces
            quiet = [c for c in unused if not any(d and d in validate._norm(c) for d in said)]
            if quiet:
                self.decide(plan["id"], "drop fact", f"description text not used in the copy: {one_line('; '.join(quiet), 160)}")
            # A defect or a condition a buyer must be told about is the analyst's reading of the description, not a word list:
            # whenever one is reported, a person reads the drafts before anything is approved.
            # Every answer given for this item counts. One of the wrong shape (not a list, or an entry that is not
            # plain text) means the description was not read properly, whatever the other answers say.
            given = verdict.get("_conditions", [])
            entries = [c for g in given if isinstance(g, list) for c in g]
            texts = [one_line(validate.model_text(c, keep_newlines=False), 100) if isinstance(c, str) else "" for c in entries]
            told = ["unspecified" if t == UNCHECKED else t for t in texts if t]
            checked = bool(given) and all(isinstance(g, list) for g in given) and all(texts)
            stamp = describe_stamp(plan["safe_description"])
            known = self.item(plan["id"])
            # A condition found in a description stays with that wording for good: a later "nothing" about the same words,
            # or the words coming back after a change, never clears it. Only a different description read clean is clean.
            history = self.con.execute("SELECT said FROM item_conditions WHERE item_id=? AND stamp=?", (plan["id"], stamp)).fetchone()
            if not told and history:
                told = [history["said"]]
            title = self.title(plan["row"])
            found = f"{title}: read the drafts and decide what buyers are told before approving. The analyst reports a defect or condition in the description: "
            unread = f"{title}: the analyst gave no verdict on this description ("
            if told:
                said = one_line("; ".join(told), 70)
                plan["condition"] = said
                plan["flags"].append("condition_in_description")
                self.flag_once(plan["id"], f"{found}\"{said}\"")
                self.own_flag(plan["id"], f"{found}\"{said}\"")
                self.decide(plan["id"], "flag", "the analyst found a defect or condition in the description; drafts carry the flag condition_in_description, so a plain 'approve --all' leaves them out")
                self.con.execute("UPDATE items SET condition=?, condition_of=? WHERE item_id=?", (said, stamp, plan["id"]))
                self.con.execute("INSERT OR IGNORE INTO item_conditions(item_id, stamp, said) VALUES (?,?,?)", (plan["id"], stamp, said))
            elif not checked:  # a refusal, a missing entry, an answer of the wrong shape: nobody read this description
                plan["flags"].append("description_not_checked")
                self.flag_once(plan["id"], f"{unread}\"{one_line(plan['safe_description'], 60)}\"), so nobody checked it for defects: read it and the drafts before approving")
                self.own_flag(plan["id"], f"{unread}\"{one_line(plan['safe_description'], 60)}\"), so nobody checked it for defects: read it and the drafts before approving")
                self.con.execute("UPDATE items SET condition=?, condition_of=? WHERE item_id=?", (UNCHECKED, stamp, plan["id"]))
            else:  # read, and nothing to tell: an earlier hold on this item is over, and its own open flags with it
                self.con.execute("UPDATE items SET condition='', condition_of=? WHERE item_id=?", (stamp, plan["id"]))
                self.con.execute("UPDATE handoffs SET status='closed: the description was read and holds no condition (' || status || ')' WHERE kind='flag' AND ref=? "
                                 "AND status='open' AND id IN (SELECT handoff_id FROM condition_flags)", (plan["id"],))  # only flags this step raised, by id
            if verdict.get("suspicious") and "feed_text_suspicious" not in plan["flags"]:
                plan["flags"].append("feed_text_suspicious")
                self.flag(plan["id"], f"{self.title(plan['row'])}: the analyst found suspicious text in the description: {one_line(validate.model_text(verdict.get('suspicious_reason'), keep_newlines=False), 120)}")

    def allowed_numbers(self, plan: dict) -> set[str]:
        numbers = validate.numbers_in(" ".join(self.details(plan["row"]).values()))
        numbers |= validate.numbers_in(" ".join(plan.get("facts", [])))
        for value in (plan["price"], plan["old_price"]):
            if value is not None:
                numbers.add(str(value))
        return numbers

    def warm_ads(self, plans: list[dict]) -> None:
        """Asks the writer for every item's first draft side by side. Nothing else changes: each draft is still checked,
        reviewed, retried and queued one item at a time, in order, and an error surfaces at that item's turn."""
        workers = int(self.config.get("parallel_calls", 1) or 1)
        if workers < 2 or len(plans) < 2:
            return
        ahead = workers  # only a few items ahead of the one being checked: a run that stops early wastes little
        cap, usage = self.config.get("max_tokens_per_run"), getattr(self.llm, "usage", None)
        if cap and usage is not None and usage.calls:  # near the token cap the look-ahead shrinks to what still fits, down to one at a time
            each = max(1, max(c["input"] + c["output"] + c["cache_write"] + c["cache_read"] for c in list(usage.calls)))
            waiting = sum(1 for f in self.warm.values() if not f.done())
            ahead = max(1, min(workers, (cap - usage.total_tokens() - waiting * each) // (2 * each)))
        if ahead < 2 and not self.warm:
            return
        if self.pool is None:
            self.pool = ThreadPoolExecutor(max_workers=workers)
        for plan in plans[:ahead]:
            if plan["id"] not in self.warmed:
                self.warmed.add(plan["id"])
                self.warm[plan["id"]] = self.pool.submit(self.llm.call, "writer", "write_ads", roles.writer_system(self.pack), self.ads_request(plan), roles.ads_schema(self.pack))

    def stop_warm(self, wait: bool = True) -> None:
        """No call is left waiting once drafting ends, however it ends. Calls already in flight are finished and counted,
        except after Ctrl-C, which is reported at once."""
        for future in self.warm.values():
            future.cancel()
        self.warm.clear()
        if self.pool is not None:
            self.pool.shutdown(wait=wait, cancel_futures=True)
            self.pool = None

    def ads_request(self, plan: dict) -> dict:
        """What the writer is given for one item: its name, details, price as shown, vetted facts and each channel's room."""
        pack, row = self.pack, plan["row"]
        adv = pack["advertise"]
        price = plan["price"]
        channels = {}
        for name, spec in pack["channels"].items():
            budget = {}
            for field, limit in spec["fields"].items():
                tags = spec.get("max_hashtags") if field == spec["footer_field"] else None
                budget[field] = validate.footer_budget(limit, pack.footer, tags) if field == spec["footer_field"] else limit
            channels[name] = {"what": spec.get("label", name), "character_budget": budget}
            if spec.get("max_hashtags") is not None:
                channels[name]["max_hashtags"] = spec["max_hashtags"]
        data = {
            "item": self.title(row),
            "details": self.details(row),
            "price_display": validate.shown(self.pack, price) if price is not None else adv["poa_text"],
            "facts": plan["facts"],
            "why_now": {"price_drop": "price drop", "new": "new in stock"}.get(plan["trigger"], "in stock"),
            "channels": channels,
        }
        if plan["old_price"] is not None:
            data["old_price_display"] = validate.shown(self.pack, plan["old_price"])
        return data

    def draft_ads(self, plan: dict) -> bool:
        """Writer drafts all channels for one item; code and the reviewer check; one retry."""
        pack, row = self.pack, plan["row"]
        adv = pack["advertise"]
        price = plan["price"]
        prices = {v for v in (price, plan["old_price"]) if v is not None}
        ahead = self.warm.pop(plan["id"], None)
        data = self.ads_request(plan)
        source = {k: data[k] for k in ("item", "details", "price_display", "facts", "why_now")}
        if "old_price_display" in data:
            source["old_price_display"] = data["old_price_display"]

        problems: list[str] = []
        final: dict[str, dict] = {}
        unverified: list[str] = []
        attempts = max(1, int(adv.get("copy_attempts", 2)))
        times = "twice" if attempts == 2 else f"{attempts} time(s)"
        flag_mode = pack["copy"].get("vocabulary_mode", "flag") == "flag"
        numbers = self.allowed_numbers(plan)
        names = [row.get(f, "") for f in pack["feed"]["title_fields"]]
        own = " ".join([self.title(row), *self.details(row).values(), *plan["facts"]])  # not the reason line: "new to the feed" proves nothing about the car
        if plan["old_price"] is not None:
            own += " " + str(pack["copy"].get("vocabulary_price_drop", ""))
        known = validate.known_words(pack, own)
        number_rules = validate.number_rules(pack, row, prices, plan["facts"])
        for attempt in range(1, attempts + 1):
            if problems:
                data["problems"] = problems
            try:
                first, ahead = ahead, None
                draft = validate.as_dict(first.result() if first else self.llm.call("writer", "write_ads", roles.writer_system(pack), data, roles.ads_schema(pack)))
            except LLMRefusal:
                problems = ["the writer declined to write this item"]
                break
            problems, final = [], {}
            for name in pack["channels"]:
                fields, found = validate.assemble_channel(name, draft.get(name), pack, known, numbers)
                text = "\n".join(fields.values()).replace(pack.footer, " ")  # the dealer line is code's own; its numbers are not the model's to use
                found += [f"{name}: {p}" for p in validate.check_number_use(text, number_rules)]
                if plan["old_price"] is not None and price is not None:
                    found += [f"{name}: {p}" for p in validate.check_price_drop_wording(text, plan["old_price"], price)]
                found += [f"{name}: {p}" for p in validate.check_text(text, pack=pack, allowed_prices=prices, allowed_numbers=numbers, source=own, names=names)]
                found += [f"{name}: {p}" for p in validate.check_price_shown(text, pack=pack, price=price)]
                problems += found
                final[name] = fields
            soft = [p for p in problems if validate.is_soft(p)]
            if len(soft) < len(problems) or (soft and not (flag_mode and attempt == attempts)):
                continue  # a hard failure, or wording to fix while there is still an attempt left
            if self.config.get("reviewer_enabled", True):
                try:
                    review = validate.as_dict(self.llm.call("reviewer", "review_ads", roles.reviewer_system(pack), {"source": source, "draft": final}, roles.REVIEW_SCHEMA))
                except LLMRefusal:
                    review = {"ok": False, "unsupported": ["the reviewer declined to check this draft"]}
                if review.get("ok") is not True:
                    problems = [f"reviewer: {one_line(validate.model_text(p, keep_newlines=False), 160)}" for p in validate.as_list(review.get("unsupported"))] or ["reviewer: draft not approved"]
                    continue
            problems, unverified = [], soft
            break
        if problems:
            text = "; ".join(problems[:4])
            self.flag(plan["id"], f"{self.title(row)}: ad copy failed the checks {times} and was not queued: {text}")
            self.decide(plan["id"], "flag", f"copy failed the checks {times}, nothing queued: {text}")
            self.con.execute("UPDATE items SET retry=MAX(retry, 0)+1 WHERE item_id=?", (plan["id"],))  # tried again in the next run
            return False

        flags, reason = list(plan["flags"]), plan["reason"]
        if plan.get("condition"):  # the queue names what was found, so the hold explains itself
            reason = one_line(f"{reason}; the description says: \"{plan['condition']}\"", 300)
        if unverified:
            words = one_line(", ".join(dict.fromkeys(w.strip() for p in unverified for w in p.rsplit(": ", 1)[-1].split(","))), 150)
            flags.append("unverified_wording")
            reason = f"{reason}; wording code could not check against the data: {words}"
            self.flag(plan["id"], f"{self.title(row)}: the drafts use wording that is not in the {self.pack.noun}'s data or the allowed wording ({words}); queued with a flag, read before approving")
            self.decide(plan["id"], "note", f"drafts carry the flag unverified_wording ({words}); a plain 'approve --all' leaves them out")
        price_text = str(price) if price is not None else adv["price_on_application"]
        for name, fields in final.items():
            payload = {"item_id": plan["id"], "item": self.title(row), "channel": name, "trigger": plan["trigger"],
                       "old_price": plan.get("old_price"), "price": price_text, "fields": fields, "characters": {k: len(v) for k, v in fields.items()}}
            self.con.execute(
                "INSERT INTO queue(run_id, kind, item_ids, channel, payload, reason, flags, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (self.run_id, "ad", db.dumps([plan["id"]]), name, db.dumps(payload), reason, db.dumps(flags), "pending", db.now()),
            )
        self.decide(plan["id"], "advertise", f"{plan['reason']}; {len(final)} drafts queued for approval")
        self.con.execute("UPDATE items SET retry=0, owed=0 WHERE item_id=?", (plan["id"],))
        return True

    def retry_plans(self) -> list[dict]:
        """Cars still owed copy (it failed the checks, or a large feed pushed them to a later run) that this feed does not list."""
        adv, plans = self.pack["advertise"], []
        rows = self.con.execute("SELECT * FROM items WHERE owed=1 AND retry < ? AND flagged=0 ORDER BY item_id",
                                (adv.get("max_draft_attempts", 3),)).fetchall()
        for item in rows:
            item_id = item["item_id"]
            if item_id in self.in_feed or item["status"] not in adv["statuses"] or self.open_queue(item_id=item_id, kinds=("ad",)):
                continue
            price = int(item["price"]) if (item["price"] or "").isdigit() else None
            count = parse_int(db.loads(item["data"], {}).get(self.pack["feed"]["photos"] or "", "")) if self.pack["feed"]["photos"] else None
            if count is not None and count < adv["min_photos"]:
                self.con.execute("UPDATE items SET owed=0, flagged=1 WHERE item_id=?", (item_id,))
                self.flag(item_id, f"{self.title(db.loads(item['data'], {}))}: cannot be advertised under the current rules: {count} photos, needs at least {adv['min_photos']}")
                self.decide(item_id, "flag", f"not advertised, flagged for {self.pack.owner}: {count} photos, needs at least {adv['min_photos']}")
                continue
            plan = {"id": item_id, "row": db.loads(item["data"], {}), "price": price, "old_price": None, "trigger": "new", "owed": True,
                    "reason": "held over from an earlier run, drafted now"}
            live = self.con.execute("SELECT * FROM ads WHERE item_id=? AND status='live'", (item_id,)).fetchall()
            who = self.rejected_at(item_id, item["price"] or "", live)
            if who:
                self.decide(item_id, "skip", f"ads were rejected by {who} at this price; not drafted again until the price changes")
                self.con.execute("UPDATE items SET owed=0 WHERE item_id=?", (item_id,))
                continue
            shown_now = next((int(a["price"]) for a in live if (a["price"] or "").isdigit()), None)
            self.settle_price(item_id, price)
            if self.too_big(item_id, self.title(plan["row"]), shown_now, price):
                continue
            if live:  # still advertised at an older price: the owed work is the price drop
                shown = live[0]["price"] or ""
                if price is None or not shown.isdigit() or int(shown) - price < self.pack.drop_needed(int(shown)):
                    continue
                plan.update(trigger="price_drop", old_price=int(shown),
                            reason=f"price drop from {money(int(shown))} to {money(price)} held over from an earlier run")
            plans.append(plan)
        return plans

    # ------------------------------------------------------------ watch-list emails

    def match_and_email(self, plans: list[dict]) -> None:
        self._match_and_email(plans)
        # An owed email that was tried and failed, or whose person could not be emailed, has used one of its tries; after
        # the last one it is dropped, with a reason. One that only waited its turn, or is on hold, has not.
        tries = self.pack["advertise"].get("max_draft_attempts", 3)
        on_hold = {r["message_from"] for r in self.con.execute(
            "SELECT message_from FROM handoffs WHERE category='possible_unsubscribe' AND status='open'") if r["message_from"]}
        for row in self.con.execute("SELECT * FROM email_owed").fetchall():
            if self.emails_blocked or row["email"] in on_hold or (row["email"], row["item_id"]) in self.owed_waiting or self.price_on_hold(row["item_id"]):
                continue
            if row["tries"] + 1 >= tries:
                self.decide(one_line(row["email"], 60), "skip", f"an email about {row['item_id']} was owed but could not be queued in {tries} runs; dropped, see the flags")
                self.con.execute("DELETE FROM email_owed WHERE email=? AND item_id=?", (row["email"], row["item_id"]))
            else:
                self.con.execute("UPDATE email_owed SET tries=tries+1 WHERE email=? AND item_id=?", (row["email"], row["item_id"]))

    def _match_and_email(self, plans: list[dict]) -> None:
        pack, rules = self.pack, self.pack["email"]
        cap = pack["advertise"].get("max_draft_attempts", 3)
        on_sale = lambda it: bool(it and it["status"] in pack["advertise"]["statuses"] and not it["flagged"] and self.present(it["item_id"]))
        advertised = lambda it: on_sale(it) and not self.price_on_hold(it["item_id"])  # a price on hold: the email waits, it is not dropped
        for owed in self.con.execute("SELECT * FROM email_owed").fetchall():  # no longer advertised, or opted out: nothing is owed
            if not on_sale(self.item(owed["item_id"])) or self.suppressed(owed["email"]):
                self.con.execute("DELETE FROM email_owed WHERE email=? AND item_id=?", (owed["email"], owed["item_id"]))
        owed_pairs = {(r["email"], r["item_id"]) for r in self.con.execute("SELECT email, item_id FROM email_owed")}
        gave_up: set = set()
        again = {i for _, i in owed_pairs} - self.conflicts  # an unsent email was withdrawn, left out or failed
        triggered = {p["id"] for p in plans if p.get("drafted") and p["trigger"] in [*rules["triggers"], "redraft"]}
        # Cars advertised while no email could be drafted (no clean unsubscribe log yet): still to be matched for everyone.
        stored = self.con.execute("SELECT value FROM meta WHERE key='email_backlog'").fetchone()
        backlog = {i for i in db.loads(stored["value"], []) if isinstance(i, str) and advertised(self.item(i))} if stored else set()
        only_owed = again - triggered - backlog  # these cars are matched only for the people who are owed them, nobody else
        candidates = [p for p in plans if p.get("drafted") and (p["id"] in triggered or p["id"] in again or p["id"] in backlog)]
        for item_id in sorted((again | backlog) - {p["id"] for p in plans}):
            item = self.item(item_id)  # the car is still advertised; only its email is owed
            if advertised(item):
                safe_now = validate.clean_description(db.loads(item["data"], {}).get(self.pack["feed"]["description"], ""), self.pack)[0]
                past = self.con.execute("SELECT said FROM item_conditions WHERE item_id=? AND stamp=?", (item_id, describe_stamp(safe_now))).fetchone()
                said = past["said"] if past else item["condition"] if item["condition"] not in ("", UNCHECKED) and item["condition_of"] == describe_stamp(safe_now) else ""
                if not safe_now:
                    held = []
                elif said:
                    held = ["condition_in_description"]
                elif item["condition_of"] != describe_stamp(safe_now) or item["condition"]:
                    held = ["description_not_checked"]  # the description changed since it was last read, or was never read
                else:
                    held = []
                candidates.append({"id": item_id, "row": db.loads(item["data"], {}), "trigger": "new", "facts": [], "flags": held, "condition": said if safe_now else "",
                                   "price": int(item["price"]) if (item["price"] or "").isdigit() else None})
        watchers = self.con.execute("SELECT * FROM watchers ORDER BY watch_id").fetchall()
        eligible, first_by_email = [], {}
        declined = {w["email"] for w in watchers if w["email"] and not w["opted_in"]}  # any entry without opt-in blocks the address
        on_hold = {r["message_from"] for r in self.con.execute(
            "SELECT message_from FROM handoffs WHERE category='possible_unsubscribe' AND status='open'") if r["message_from"]}
        if self.emails_blocked and watchers:
            self.flag("watch list", f"no watch-list email was drafted in this run: {self.emails_blocked}")
            self.decide("watch list", "skip", f"no email drafted: {self.emails_blocked}")
            self.con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('email_backlog', ?)", (db.dumps(sorted(backlog | triggered)),))
            return
        self.con.execute("DELETE FROM meta WHERE key='email_backlog'")
        for w in watchers:
            label = one_line(f"{w['watch_id']} {w['name']}", 60)
            if any(len(w[k] or "") > 80 or validate.looks_like_instruction(w[k] or "", pack) for k in ("watch_id", "name", "wants")) or re.search(
                    r"[<>{}\[\]\\|]|https?:|www\.|\d{4,}", w["name"] or ""):  # a name goes into the greeting word for word
                self.flag(w["watch_id"][:40], f"watch-list entry {one_line(w['watch_id'], 40)} holds unexpected text in its name or wants; not emailed")
                self.decide(label, "skip", "the name or wants field holds unexpected text; not sent to the model, not emailed")
            elif not w["wants"]:
                self.decide(label, "skip", "no 'wants' on the watch list, so nothing can match")
            elif w["max_price"] is not None and w["max_price"] < 0:
                self.decide(label, "skip", "the budget on the watch list is not a readable amount; not guessed, not emailed")
            elif not w["email"]:
                self.decide(label, "skip", "no valid email address on the watch list")
            elif not w["opted_in"]:
                self.decide(label, "skip", f"not opted in (needs '{rules['opt_in_value']}'): never emailed")
            elif w["email"] in on_hold or w["email"] in self.held_addresses:
                self.decide(label, "skip", "a reply from this address may be a request to stop; not emailed until a person resolves it")
                self.owe(w["email"], [p["id"] for p in candidates if p["id"] in triggered])  # matched once the hold is lifted
            elif w["email"] in declined:
                self.decide(label, "skip", "another watch-list entry for this address is not opted in; consent is unclear, so not emailed")
            elif self.suppressed(w["email"]):
                stop = self.suppressed(w["email"])
                self.decide(label, "skip", f"unsubscribed ({stop['source']}, {stop['at'] or 'date unknown'}): permanent, never emailed")
            else:
                if w["email"] in first_by_email:
                    self.decide(label, "merge", f"same email as {first_by_email[w['email']]}: treated as one person, one email per run")
                else:
                    first_by_email[w["email"]] = w["watch_id"]
                eligible.append(w)
        if not eligible:
            return
        if not candidates:
            for w in eligible:
                self.decide(f"{w['watch_id']} {w['name']}", "skip", f"no newly advertised {self.pack.noun} in this run to match")
            return
        rejected = {(q["recipient"], i) for q in self.con.execute("SELECT recipient, item_ids FROM queue WHERE kind='email' AND status='rejected'")
                    for i in db.loads(q["item_ids"], [])}

        by_item = {p["id"]: p for p in candidates}
        items = [{"item_id": p["id"], "item": self.title(p["row"]), "details": self.details(p["row"]), "facts": p.get("facts", [])} for p in candidates]
        size = max(1, rules.get("match_pairs_per_call", 150) // max(1, len(items)))  # a long watch list is matched in several calls
        results: list = []
        try:
            for start in range(0, len(eligible), size):
                data = {"watchers": [{"watch_id": w["watch_id"], "wants": w["wants"]} for w in eligible[start:start + size]],  # no names or emails needed to match
                        "items": items}
                answer = self.llm.call("analyst", "match_watchers", roles.match_system(pack), data, roles.MATCH_SCHEMA)
                results += validate.as_list(validate.as_dict(answer).get("results"))
        except LLMRefusal:
            self.flag("watch list", "the analyst declined to match the watch list in this run; no email was drafted")
            self.decide("watch list", "skip", f"the analyst declined to match watchers to {self.pack.noun}s; no email drafted, flagged")
            return
        verdicts = {}
        known = {w["watch_id"] for w in eligible}
        for r in results:
            if isinstance(r, dict) and isinstance(r.get("item_id"), str) and isinstance(r.get("watch_id"), str) and r["item_id"] in by_item and r["watch_id"] in known:
                verdicts[(r["watch_id"], r["item_id"])] = (r.get("match") is True, one_line(validate.model_text(r.get("reason"), keep_newlines=False), 140))

        people: dict[str, dict] = {}
        for w in eligible:
            label = one_line(f"{w['watch_id']} {w['name']}", 60)
            person = people.setdefault(w["email"], {"name": w["name"], "wants": [], "items": {}, "labels": []})
            person["labels"].append(label)
            misses = []
            for item_id, plan in by_item.items():
                if item_id in only_owed and (w["email"], item_id) not in owed_pairs:
                    continue
                matched, why = verdicts.get((w["watch_id"], item_id), (False, "analyst gave no verdict"))
                name = f"{item_id} {self.title(plan['row'])}"
                if not matched:
                    misses.append(f"{item_id}: {why}")
                    continue
                price, ceiling = plan["price"], w["max_price"]
                if price is None and not rules.get("poa_can_match", False):
                    self.decide(label, "skip", f"{name} fits '{w['wants']}' but has no price to check against the budget")
                elif price is not None and ceiling is not None and price > ceiling:
                    self.decide(label, "skip", f"{name} fits '{w['wants']}' but {money(price)} is over the {money(ceiling)} limit")
                elif rules.get("contact_policy") == "once_ever" and self.con.execute("SELECT 1 FROM contacts WHERE email=?", (w["email"],)).fetchone():
                    self.decide(label, "skip", f"{name} fits but this person was already contacted once (policy: once ever)")
                elif (w["email"], item_id) in gave_up:
                    self.decide(label, "skip", f"{name} fits but the email about it failed the checks in {cap} runs; not tried again, see the flags")
                elif (w["email"], item_id) in rejected:
                    self.decide(label, "skip", f"{name} fits but an email about it to this person was rejected; not drafted again")
                elif self.con.execute("SELECT 1 FROM contacts WHERE email=? AND item_id=?", (w["email"], item_id)).fetchone() or any(
                        True for q in self.open_queue(item_id=item_id, recipient=w["email"], kinds=("email",))):
                    self.decide(label, "skip", f"{name} fits but this person was already contacted about it: no double contact")
                else:
                    budget = "price on application, so the email says so and makes no budget claim" if price is None else (
                        f"{money(price)} is within {money(ceiling)}" if ceiling is not None else f"{money(price)}, no price limit given")
                    self.decide(label, "match", f"{name} fits '{w['wants']}' ({why}); {budget}")
                    person["items"][item_id] = plan
                    if w["wants"] not in person["wants"]:
                        person["wants"].append(w["wants"])
            if not any(verdicts.get((w["watch_id"], i), (False, ""))[0] for i in by_item):
                self.decide(label, "skip", f"no new {self.pack.noun} fits '{w['wants']}': {one_line('; '.join(misses), 170)}")

        for email, person in people.items():
            if not person["items"]:
                continue
            self.con.execute("SAVEPOINT mail")
            try:
                self.draft_email(email, person)
            except (LLMError, LLMRefusal, sqlite3.Error):
                raise
            except Exception as exc:  # one odd model answer must not cost the whole run
                self.con.execute("ROLLBACK TO mail")
                self.flag(email, f"watch-list email to {one_line(person['name'], 40)} could not be drafted ({type(exc).__name__}); tried again in the next run")
                self.decide("; ".join(person["labels"]), "flag", f"email not drafted because of an unexpected error ({type(exc).__name__}); nothing queued")
                self.owe(email, person["items"], failed=True)
            self.con.execute("RELEASE mail")

    def item_line(self, plan: dict, with_facts: bool = True) -> str:
        """One line per car, built by code: the model never places a price next to a car."""
        row, adv = plan["row"], self.pack["advertise"]
        titles = self.pack["feed"]["title_fields"]
        labels = self.pack["feed"].get("detail_labels") or {}  # what a detail is called in copy: length_ft -> ft
        extras = ", ".join(f"{int(v):,} {labels.get(k, k)}" if v.isdigit() else f"{v} {labels.get(k, k)}" for k, v in self.details(row).items() if k not in titles)
        price = validate.shown(self.pack, plan["price"]) if plan["price"] is not None else adv["poa_text"]
        facts = "".join(f" {f[:1].upper()}{f[1:].rstrip('.')}." for f in plan.get("facts", [])[:3]) if with_facts else ""
        return f"- {self.title(row)}{f' ({extras})' if extras else ''}: {price}.{facts}"

    def draft_email(self, email: str, person: dict) -> None:
        pack, rules, adv = self.pack, self.pack["email"], self.pack["advertise"]
        plans = list(person["items"].values())
        label = "; ".join(person["labels"])
        limit = rules.get("max_items", 5)
        if len(plans) > limit:
            left = ", ".join(p["id"] for p in plans[limit:])
            self.decide(label, "skip", f"more than {limit} {self.pack.noun}s match; {left} left out of this email and sent in a later one")
            self.owe(email, [p["id"] for p in plans[limit:]])
            plans = plans[:limit]
        own_patterns = pack.patterns("email", "banned_patterns")
        # 'wants' is the person's own free text. It reaches the writer only when it is plain: a want such as
        # "CX-5 under $25k" would otherwise be repeated and fail the no-price rule every time.
        wants = [w for w in person["wants"] if re.fullmatch(r"[A-Za-z][A-Za-z0-9 '&/-]*", w) and not validate.banned_hits(w, pack)
                 and not any(pt.search(w) for pt in own_patterns)]
        build = lambda facts: "\n\n" + "\n".join(self.item_line(p, facts) for p in plans) + f"\n\n{rules['closing_line']}\n\n{rules['unsubscribe_line']}\n{pack.footer}"
        tail = build(True)
        if rules["body_max"] - len(tail) < 200:  # long facts on several cars: the list keeps the cars and prices, the opening keeps its room
            tail = build(False)
        data = {
            "first_name": person["name"].split()[0] if person["name"].strip() else "there",
            "wants": wants,
            "items": [{"item": self.title(p["row"])} for p in plans],
            "subject_budget": rules["subject_max"],
            "intro_budget": min(400, rules["body_max"] - len(tail)),
        }
        numbers: set[str] = set()
        for p in plans:
            numbers |= validate.numbers_in(self.title(p["row"]))
        names = [p["row"].get(f, "") for p in plans for f in pack["feed"]["title_fields"]]
        # The model may use the person's first name and the cars' names. What they asked for may be quoted word for
        # word, but its words are not added to what the model may say: a "wants" of "lifetime warranty" proves nothing.
        own = " ".join([data["first_name"], *(self.title(p["row"]) for p in plans)])
        own += " " + str(pack["copy"].get("vocabulary_email", ""))
        attempts = max(1, int(adv.get("copy_attempts", 2)))
        times = "twice" if attempts == 2 else f"{attempts} time(s)"
        flag_mode = pack["copy"].get("vocabulary_mode", "flag") == "flag"
        problems: list[str] = []
        unverified: list[str] = []
        subject = body = ""
        for attempt in range(1, attempts + 1):
            if problems:
                data["problems"] = problems
            try:
                draft = validate.as_dict(self.llm.call("writer", "write_email", roles.email_system(pack), data, roles.EMAIL_SCHEMA))
            except LLMRefusal:
                problems = ["the writer declined to write this email"]
                break
            subject = one_line(validate.model_text(draft.get("subject"), keep_newlines=False), 400)
            intro = validate.model_text(draft.get("body"))
            problems = []
            if not subject:
                problems.append("subject is empty")
            if len(subject) > rules["subject_max"]:
                problems.append(f"subject is {len(subject)} characters, limit {rules['subject_max']}")
            if not intro:
                problems.append("the intro is empty")
            elif len(intro) > data["intro_budget"]:
                problems.append(f"the intro is {len(intro)} characters, limit {data['intro_budget']}")
            elif intro[-1] not in ".!?:":
                problems.append("the intro must end with a full sentence")
            elif re.search(r"^\s*[-*\u2022]", intro, re.MULTILINE):
                problems.append(f"the intro must not hold list lines; code adds the list of {self.pack.noun}s")
            written = f"{subject}\n{intro}"
            problems += validate.check_text(written, pack=pack, allowed_prices=set(), allowed_numbers=numbers, source=own, names=[*names, data["first_name"]], phrases=wants)
            masked = written
            for name in sorted({n for n in [*names, data["first_name"]] if len(n) >= 2}, key=len, reverse=True):
                masked = re.sub(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", " ", masked, flags=re.IGNORECASE)  # a "Budget Direct Special" is a car name
            for pattern in own_patterns:
                hit = pattern.search(masked)
                if hit:
                    problems.append(f"not allowed in the part you write (code adds the {self.pack.noun}s and prices): '{hit.group(0)}'")
            body = intro + tail
            if len(body) > rules["body_max"]:
                problems.append(f"body is {len(body)} characters, limit {rules['body_max']}")
            if body.count(rules["unsubscribe_line"]) != 1 or body.count(pack.footer) != 1:
                problems.append("the unsubscribe line and the business line must each appear exactly once")
            soft = [p for p in problems if validate.is_soft(p)]
            if len(soft) < len(problems) or (soft and not (flag_mode and attempt == attempts)):
                continue
            if self.config.get("reviewer_enabled", True):
                source = {"first_name": data["first_name"], "wants": data["wants"], "why_now": "new in stock",
                          "items": [{"item": self.title(p["row"]), "details": self.details(p["row"]), "facts": p.get("facts", []),
                                     "price_display": validate.shown(self.pack, p["price"]) if p["price"] is not None else adv["poa_text"]} for p in plans]}
                try:
                    review = validate.as_dict(self.llm.call("reviewer", "review_email", roles.reviewer_system(pack),
                                                            {"source": source, "draft": {"subject": subject, "body": body}}, roles.REVIEW_SCHEMA))
                except LLMRefusal:
                    review = {"ok": False, "unsupported": ["the reviewer declined to check this draft"]}
                if review.get("ok") is not True:
                    problems = [f"reviewer: {one_line(validate.model_text(p, keep_newlines=False), 160)}" for p in validate.as_list(review.get("unsupported"))] or ["reviewer: draft not approved"]
                    continue
            problems, unverified = [], soft
            break
        if problems:
            text = "; ".join(problems[:4])
            self.flag(email, f"watch-list email to {person['name']} failed the checks {times} and was not queued: {text}")
            self.decide(label, "flag", f"email failed the checks {times}, nothing queued; tried again in the next run: {text}")
            self.owe(email, [p["id"] for p in plans], failed=True)
            return
        item_ids = [p["id"] for p in plans]
        payload = {"to": email, "name": person["name"], "subject": subject, "body": body, "item_ids": item_ids,
                   "prices": {p["id"]: (str(p["price"]) if p["price"] is not None else adv["price_on_application"]) for p in plans}}
        flags = sorted({f for p in plans for f in p.get("flags", [])})
        reason = f"opted in, not unsubscribed, not contacted before about {', '.join(item_ids)}; one email for this run"
        for p in plans:
            if p.get("condition"):  # the queue names what was found, so the hold explains itself
                reason = one_line(f"{reason}; the description of {p['id']} says: \"{p['condition']}\"", 300)
        if unverified:
            words = one_line(", ".join(dict.fromkeys(w.strip() for p in unverified for w in p.rsplit(": ", 1)[-1].split(","))), 150)
            flags.append("unverified_wording")
            reason = f"{reason}; wording code could not check against the data: {words}"
            self.flag(email, f"watch-list email to {one_line(person['name'], 40)} uses wording that is not in the data or the allowed wording ({words}); queued with a flag, read before approving")
        self.con.executemany("DELETE FROM email_owed WHERE email=? AND item_id=?", [(email, i) for i in item_ids])
        self.con.execute(
            "INSERT INTO queue(run_id, kind, item_ids, recipient, payload, reason, flags, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (self.run_id, "email", db.dumps(item_ids), email, db.dumps(payload), reason, db.dumps(flags), "pending", db.now()),
        )
        self.decide(label, "email", f"one email about {', '.join(item_ids)} queued for approval")


# ---------------------------------------------------------------- outbox and alerts

def outbox_record(row, db_id: str) -> dict:
    return {
        "uid": f"{db_id}:{row['id']}", "queue_id": row["id"], "kind": row["kind"], "channel": row["channel"], "recipient": row["recipient"],
        "item_ids": db.loads(row["item_ids"], []), "payload": db.loads(row["payload"], {}), "reason": row["reason"],
        "approved_by": row["decided_by"], "approved_at": row["decided_at"], "note": row["note"],
        "written_at": db.now(),
        "delivery": "none: this file is the outbox, nothing is sent or published anywhere",
    }


class OutboxError(Exception):
    """The outbox file cannot be read: stop rather than risk writing an item twice."""


def outbox_ids(out_dir: Path) -> set[str]:
    """The uid of every record in the outbox file (memory id + queue id, so another memory file never collides)."""
    path = out_dir / "outbox.jsonl"
    done: set[str] = set()
    if not path.exists():
        return done
    number = 0
    try:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.strip():
                record = json.loads(line)
                done.add(str(record.get("uid") or f"legacy:{int(record['queue_id'])}"))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise OutboxError(f"outbox file {path} is damaged near line {number}; fix or move it before publishing") from exc
    return done


def sync_outbox(con, out_dir: Path) -> int:
    """Writes any item that memory says is published but the outbox file does not hold (for example after a crash).

    Reading the file, appending to it and logging what was written happen under the memory file's write lock, so a run
    and a publish finishing at the same moment cannot both write the same record.
    """
    try:
        con.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        raise OutboxError("the memory file is in use, so the outbox was not written; run 'bot publish' again") from exc
    try:
        rows = con.execute("SELECT * FROM queue WHERE status='published' AND id NOT IN (SELECT queue_id FROM outbox_log) ORDER BY id").fetchall()
        legacy = bool(con.execute("SELECT 1 FROM outbox_log WHERE written_at='before the outbox log' LIMIT 1").fetchone())
        written = append_outbox(out_dir, rows, db.db_id(con), legacy) if rows else 0  # skips any record the file already holds
        con.executemany("INSERT OR IGNORE INTO outbox_log(queue_id, written_at) VALUES (?,?)", [(r["id"], db.now()) for r in rows])
        con.execute("COMMIT")
    except BaseException:
        con.execute("ROLLBACK")
        raise
    return written


BLOCK_FILE = "publish-blocked.txt"


def stopped_dates(out_dir: Path) -> list[str]:
    """The run dates of the alerts that block publishing right now."""
    try:
        lines = (out_dir / "alerts" / BLOCK_FILE).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return sorted({m.group(1) for m in (re.search(r"\(alert-(\d{4}-\d{2}-\d{2})-\d{8}T\d+Z\.json\)\s*$", line) for line in lines) if m})


def blocking_alert(con, out_dir: Path) -> str | None:
    """Set when a run stops with an alert, cleared when a run completes: approvals may be out of date in between."""
    path = out_dir / "alerts" / BLOCK_FILE
    try:
        return (path.read_text(encoding="utf-8", errors="replace").strip().splitlines() or ["a run stopped with an alert"])[-1]
    except FileNotFoundError:
        return None
    except OSError:
        return f"{BLOCK_FILE} exists but cannot be read; a run may have stopped"


def append_outbox(out_dir: Path, rows, db_id: str, legacy: bool = False) -> int:
    """Appends records to the outbox file. A queue id is never written twice."""
    path = out_dir / "outbox.jsonl"
    out_dir.mkdir(parents=True, exist_ok=True)
    if path.exists() and not path.read_bytes().endswith(b"\n"):
        lines = path.read_text(encoding="utf-8", errors="replace").split("\n")
        try:
            json.loads(lines[-1] or "{}")
        except ValueError:  # a crash cut the last record short: memory never logged it, so it is set aside and written again
            (out_dir / "outbox.torn").write_text(lines[-1] + "\n", encoding="utf-8")
            path.write_text("".join(line + "\n" for line in lines[:-1]), encoding="utf-8")
    done = outbox_ids(out_dir)
    written = 0
    glued = path.exists() and path.stat().st_size > 0 and not path.read_bytes().endswith(b"\n")
    with path.open("a", encoding="utf-8") as handle:
        if glued:
            handle.write("\n")  # the last record has no line end: never glue the next one onto it
        for row in rows:
            record = outbox_record(row, db_id)
            if record["uid"] not in done and not (legacy and f"legacy:{row['id']}" in done):  # legacy: this memory's records from before uids
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
                written += 1
        handle.flush()
        os.fsync(handle.fileno())
    return written


def write_alert(out_dir: Path, run_date: str, kind: str, message: str, exit_code: int) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    folder = out_dir / "alerts"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"alert-{run_date}-{stamp}.json"
    stopped = kind != "outbox"
    effect = ("run stopped; nothing was drafted or queued (readable opt-outs and take-downs for sold items are still recorded)" if stopped else
              "the run completed and is in memory; only the outbox file was not written")
    alert = {"level": "error", "kind": kind, "run_date": run_date, "message": message, "at": db.now(), "exit_code": exit_code, "effect": effect}
    path.write_text(json.dumps(alert, indent=2) + "\n", encoding="utf-8")
    if stopped and kind != "run_order":  # until a run completes, 'bot publish' refuses: yesterday's approvals may no longer hold
        try:
            with (folder / BLOCK_FILE).open("a", encoding="utf-8") as block:  # one line per stopped run, so no stopped day is forgotten
                block.write(f"{one_line(message, 400)} ({path.name})\n")
        except OSError as exc:
            print(f"ALERT [alerts] could not write {BLOCK_FILE}: {exc}", file=sys.stderr)
        log_run(out_dir, {"run_date": run_date, "status": "failed", "kind": kind, "message": message, "alert": str(path.name), "at": db.now()})
    print(f"ALERT [{kind}] {message}", file=sys.stderr)
    print(("Run stopped. Nothing was drafted or queued." if stopped else "The run completed; the outbox file was not written.")
          + f" Alert written to {path}", file=sys.stderr)
    return path


def log_run(out_dir: Path, record: dict) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "run_log.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- the run

def keep_safe(db_path: Path, pack: Pack, config: dict, out_dir: Path, run_date: str, data_dir: Path,
              unsub_rows, reply_rows, feed_rows) -> None:
    """A stopped run still records what needs neither the model nor a complete run: opt-outs (a stop is permanent
    from the moment it is readable) and take-downs for cars the feed marks sold. Nothing is drafted. If there is
    nothing of the kind, memory is left byte for byte as it was."""
    if not db_path.exists():
        return
    try:
        con = db.connect(db_path)
        con.execute("BEGIN IMMEDIATE")
    except (sqlite3.Error, db.GuardError):
        return
    try:
        cur = con.execute("INSERT INTO runs(run_date, data_dir, input_hash, status, started_at) VALUES (?,?,?,?,?)",
                          (run_date, str(data_dir), "", "stopped", db.now()))
        run = Run(con, pack, None, config, cur.lastrowid, run_date)
        known = con.execute("SELECT COUNT(*) FROM suppression").fetchone()[0]
        run.load_suppression(unsub_rows)
        run.plain_optouts(reply_rows)
        last = con.execute("SELECT MAX(run_date) d FROM runs WHERE status='completed'").fetchone()["d"]
        down = 0 if last and run_date < last else run.sold_takedowns(feed_rows)  # an older day's "sold" says nothing about today
        stopped = con.execute("SELECT COUNT(*) FROM suppression").fetchone()[0] - known
        if not stopped and not down:
            con.execute("ROLLBACK")
            return
        con.execute("UPDATE runs SET finished_at=?, counts=? WHERE id=?",
                    (db.now(), db.dumps({"opt_outs_recorded": stopped, "sold_cars_taken_down": down}), run.run_id))
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        return
    try:
        sync_outbox(con, out_dir)
    except (OutboxError, OSError):
        pass  # memory has it; the next publish or run writes it
    print(f"Kept safe although the run stopped: {stopped} opt-out(s) recorded, {down} sold {pack.noun}(s) taken down. Nothing was drafted.", file=sys.stderr)


def execute(*, run_date: str, data_dir: Path, pack: Pack, config: dict, llm_factory, db_path: Path, out_dir: Path,
            any_date: bool = False) -> int:
    files = pack["files"]
    feed_path = data_dir / files["feed"]
    feed_rows = watch_rows = unsub_rows = reply_rows = None

    # 1. Fail safe: the key data file is checked before memory is opened and before any model call.
    columns, problem = pack.rules.get("columns", {}), None
    renames = pack.rules.get("rename") or {}  # per file: its own column names -> the names the rules use
    loaded = {}
    via_mcp = bool(config.get("mcp_data", True))
    if via_mcp:  # the day's files are read through the MCP server; an answer that does not come is a data failure
        from . import mcp_client
        try:
            answers = mcp_client.read_files(pack.path, db_path, data_dir, ["feed", "unsubscribe_log", "replies", "watch_list"])
        except mcp_client.McpDataError as exc:
            problem = FeedError(f"the data server (MCP) did not answer, so the stock feed could not be read: {one_line(str(exc), 200)}")
            answers = {}
        for name in ("feed", "unsubscribe_log", "replies", "watch_list"):
            answer = answers.get(name) or {}
            loaded[name] = answer.get("rows") if answer.get("status") == "ok" else None
            if answer.get("status") == "error":
                problem = problem or FeedError(str(answer.get("message", "")))
        feed_rows = loaded["feed"]
        if feed_rows is None and not problem:
            problem = FeedError(f"stock feed file is missing: {feed_path}")
    else:
        try:
            feed_rows = read_feed(feed_path, pack["feed"]["required_columns"], renames.get("feed"))
        except FeedError as exc:
            problem = exc
        for name in ("unsubscribe_log", "replies", "watch_list"):
            try:
                loaded[name] = read_optional(data_dir / files[name], columns.get(name), renames.get(name))
            except FeedError as exc:
                loaded[name], problem = None, problem or exc
    unsub_rows, reply_rows, watch_rows = loaded["unsubscribe_log"], loaded["replies"], loaded["watch_list"]
    if problem:
        write_alert(out_dir, run_date, "data_file", str(problem), EXIT_DATA)
        keep_safe(db_path, pack, config, out_dir, run_date, data_dir, unsub_rows, reply_rows, feed_rows)
        return EXIT_DATA

    try:
        con = db.connect(db_path)
    except (sqlite3.Error, db.GuardError) as exc:
        write_alert(out_dir, run_date, "memory", f"the memory file {db_path.name} cannot be used: {exc}", EXIT_RUNTIME)
        return EXIT_RUNTIME
    inputs = [data_dir / name for name in files.values()] + [pack.path / "rules.yaml", pack.path / "SKILL.md"]
    input_hash = hash_inputs(inputs)
    try:
        con.execute("BEGIN IMMEDIATE")  # one writer at a time: a second run or a publish waits, then gives up
    except sqlite3.OperationalError:
        write_alert(out_dir, run_date, "busy", "another run or publish is using the memory file; try again when it has finished", EXIT_RUNTIME)
        return EXIT_RUNTIME
    try:
        same = con.execute("SELECT id FROM runs WHERE run_date=? AND input_hash=? AND status='completed'", (run_date, input_hash)).fetchone()
        if same:
            con.execute("ROLLBACK")
            if all(d == run_date for d in stopped_dates(out_dir)):  # memory already reflects exactly these inputs; another day's stop still blocks
                (out_dir / "alerts" / BLOCK_FILE).unlink(missing_ok=True)
            print(f"Run for {run_date} with these exact inputs already completed (run #{same['id']}). Nothing to do.")
            other = [d for d in stopped_dates(out_dir) if d != run_date]
            if other:
                print(f"Publishing stays blocked: a run for {', '.join(other)} stopped. It clears when the next run completes.")
            return EXIT_OK
        last = con.execute("SELECT MAX(run_date) d FROM runs WHERE status='completed'").fetchone()["d"]
        if last and run_date < last and not any_date:
            con.execute("ROLLBACK")
            write_alert(out_dir, run_date, "run_order", f"the last completed run was for {last}; a run for the earlier date {run_date} would act on newer memory "
                        "(if that last date was a typo, repeat this run with --any-date)", EXIT_DATA)
            return EXIT_DATA
        first_run = last is None
        # One memory file, one business: a second client's pack on the same file would email the first client's watchers.
        mine = {"name": str(pack["business"]["name"]), "feed": files["feed"], "id": pack["feed"]["id"], "noun": pack.noun}
        bound = con.execute("SELECT value FROM meta WHERE key='business'").fetchone()
        theirs = db.loads(bound["value"], {}) if bound else {}
        renamed = {str(n).strip().lower() for n in pack["business"].get("previous_names") or []}
        if theirs and theirs.get("name") != mine["name"] and str(theirs.get("name")).strip().lower() not in renamed:
            con.execute("ROLLBACK")
            write_alert(out_dir, run_date, "memory", f"the memory file {db_path.name} belongs to '{one_line(str(theirs.get('name')), 60)}' and this pack is '{mine['name']}'; "
                        "give this business its own --state and --out (if the same business was renamed, list the old name under business.previous_names)", EXIT_DATA)
            return EXIT_DATA
        llm = llm_factory()
        cur = con.execute("INSERT INTO runs(run_date, data_dir, input_hash, status, started_at) VALUES (?,?,?,?,?)",
                          (run_date, str(data_dir), input_hash, "running", db.now()))
        run = Run(con, pack, llm, config, cur.lastrowid, run_date)
        con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('business', ?)", (db.dumps(mine),))
        rules_now = hash_inputs([pack.path / "rules.yaml", pack.path / "SKILL.md"])
        rules_then = con.execute("SELECT value FROM meta WHERE key='rules_hash'").fetchone()
        if rules_then and rules_then["value"] != rules_now:
            again = con.execute("UPDATE items SET retry=0 WHERE retry>0").rowcount  # copy that kept failing the old rules gets a fresh start
            run.decide("rules", "note", "rules.yaml or SKILL.md changed since the last run: drafts and live ads are checked against the rules as they are now"
                       + (f"; {again} {pack.noun}(s) whose copy kept failing are tried again" if again else ""))
        con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('rules_hash', ?)", (rules_now,))
        for earlier in stopped_dates(out_dir):  # a stopped day that was never repeated
            if earlier != run_date and not con.execute("SELECT 1 FROM runs WHERE run_date=? AND status='completed'", (earlier,)).fetchone():
                run.flag("run", f"the run for {earlier} stopped and no run for that date completed since; that day's data (sold {pack.noun}s, replies, new {pack.noun}s) may never have been processed")
                run.decide("run", "flag", f"an earlier run ({earlier}) stopped and was not repeated; flagged so its data is checked")
        if via_mcp:
            read = [files[n] for n in ("feed", "watch_list", "unsubscribe_log", "replies") if loaded.get(n) is not None]
            run.decide("data", "note", f"data files read through the MCP server stockbot-data (tool read_data): {', '.join(read)}")
        if watch_rows is None:
            run.decide("data", "note", f"no {files['watch_list']} in this run: the watch list in memory is unchanged")
        if unsub_rows is None:
            run.decide("data", "note", f"no {files['unsubscribe_log']} in this run: the opt-outs in memory still apply")
        if reply_rows is None:
            run.decide("data", "note", f"no {files['replies']} in this run: no replies to handle")
        run.load_suppression(unsub_rows)
        run.load_watchers(watch_rows)
        run.carry_conditions()                    # once per memory file: defects an earlier version found are put into the history
        run.recheck_drafts()                      # drafts from before a rule change are withdrawn and written again
        plans = run.process_feed(feed_rows)      # rules in code; take-downs happen here
        run.process_replies(reply_rows)           # opt-outs land before any email is drafted
        plans += run.retry_plans()
        plans.sort(key=lambda plan: not plan.get("owed"))  # work held over from earlier runs goes first, so it cannot starve
        cap = pack["advertise"].get("max_drafted_per_run", 40)
        for plan in plans[cap:]:  # an unusually large feed is spread over runs instead of failing half way
            run.decide(plan["id"], "defer", f"more than {cap} {pack.noun}s to draft in one run; this one is drafted in the next run")
        plans = plans[:cap]
        run.vet_facts(plans)
        spent = False
        for index, plan in enumerate(plans):
            if spent:  # the token cap for this run is reached: the rest stay owed and go first next time
                plan["drafted"] = False
                run.decide(plan["id"], "defer", "the token cap for one run was reached; this one is drafted in the next run")
                continue
            con.execute("SAVEPOINT item")
            try:
                run.warm_ads(plans[index:])
                plan["drafted"] = run.draft_ads(plan)
            except LLMBudget:
                con.execute("ROLLBACK TO item")
                plan["drafted"], spent = False, True
                run.stop_warm()
                run.flag("run", f"the token cap for one run was reached; the remaining {pack.noun}s and this run's watch-list emails are held over to the next run")
                run.decide(plan["id"], "defer", "the token cap for one run was reached; this one is drafted in the next run")
            except BaseException as exc:
                if isinstance(exc, (LLMError, LLMRefusal, sqlite3.Error)) or not isinstance(exc, Exception):
                    run.stop_warm(wait=isinstance(exc, Exception))  # the run is stopping: nothing more is asked of the model
                    raise
                # one odd model answer must not cost the whole run, and it is not counted as failed copy
                con.execute("ROLLBACK TO item")
                plan["drafted"] = False
                run.flag(plan["id"], f"{run.title(plan['row'])}: copy could not be drafted ({type(exc).__name__}); nothing queued for it, tried again in the next run")
                run.decide(plan["id"], "flag", f"not drafted because of an unexpected error ({type(exc).__name__}); nothing queued")
            con.execute("RELEASE item")
        run.stop_warm()
        if not spent:
            con.execute("SAVEPOINT mails")
            try:
                run.match_and_email(plans)
            except LLMBudget:
                con.execute("ROLLBACK TO mails")
                run.flag("watch list", "the token cap for one run was reached before the watch-list emails were drafted; none was queued in this run")
                run.decide("watch list", "defer", "token cap reached; no watch-list email drafted in this run")
            con.execute("RELEASE mails")

        counts = {r["action"]: r["n"] for r in con.execute(
            "SELECT action, COUNT(*) n FROM decisions WHERE run_id=? GROUP BY action", (run.run_id,))}
        queued = {r["kind"]: r["n"] for r in con.execute(
            "SELECT kind, COUNT(*) n FROM queue WHERE run_id=? AND status='pending' GROUP BY kind", (run.run_id,))}
        taken_down = len(run.auto_published)
        handoffs = {r["kind"]: r["n"] for r in con.execute(
            "SELECT kind, COUNT(*) n FROM handoffs WHERE run_id=? GROUP BY kind", (run.run_id,))}
        usage = llm.usage.summary(config.get("prices", {}))
        summary = {"feed_rows": len(feed_rows), "decisions": counts, "queued": queued, "takedowns_applied": taken_down, "handoffs": handoffs}
        con.execute("UPDATE runs SET status='completed', finished_at=?, counts=?, usage=?, cost_usd=? WHERE id=?",
                    (db.now(), db.dumps(summary), db.dumps(usage), usage["total"]["cost_usd"], run.run_id))
        con.execute("COMMIT")
    except (LLMError, LLMRefusal) as exc:
        con.execute("ROLLBACK")
        con.close()
        write_alert(out_dir, run_date, "model_call", str(exc), EXIT_RUNTIME)
        keep_safe(db_path, pack, config, out_dir, run_date, data_dir, unsub_rows, reply_rows, feed_rows)
        return EXIT_RUNTIME
    except Exception as exc:  # anything unexpected: leave memory exactly as it was
        con.execute("ROLLBACK")
        con.close()
        write_alert(out_dir, run_date, "unexpected", f"{type(exc).__name__}: {exc}", EXIT_RUNTIME)
        keep_safe(db_path, pack, config, out_dir, run_date, data_dir, unsub_rows, reply_rows, feed_rows)
        return EXIT_RUNTIME

    (out_dir / "alerts" / BLOCK_FILE).unlink(missing_ok=True)
    outbox_problem = None
    try:
        sync_outbox(con, out_dir)  # take-downs applied in this run, plus anything a crash left unwritten
    except (OutboxError, OSError) as exc:
        outbox_problem = f"{exc}. The run itself completed and is in memory; run 'bot publish' after fixing the file"
    log_run(out_dir, {"run_id": run.run_id, "run_date": run_date, "status": "completed", "at": db.now(), **summary, "usage": usage})

    from .report import render_report
    reports = out_dir / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    report_path = reports / f"run-{run.run_id:03d}-{run_date}.md"
    report_path.write_text(render_report(con, run.run_id), encoding="utf-8")
    print(f"Run #{run.run_id} for {run_date} completed.")
    print(f"  decisions: {counts}")
    print(f"  queued for approval: {queued or 'nothing'}   take-downs applied: {taken_down}   hand-offs and flags: {handoffs or 'none'}")
    print(f"  Claude: {usage['total']['calls']} calls, {usage['total']['input']} in / {usage['total']['output']} out tokens, ${usage['total']['cost_usd']:.4f}")
    print(f"  report: {report_path}")
    if outbox_problem:
        write_alert(out_dir, run_date, "outbox", outbox_problem, EXIT_RUNTIME)
        return EXIT_RUNTIME
    return EXIT_OK
