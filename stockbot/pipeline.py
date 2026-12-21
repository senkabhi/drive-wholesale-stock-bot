"""The daily cycle: ingest -> check -> decide -> draft -> validate -> queue.

Rules are decided in code. Claude is asked only for what needs language, and its
answers are checked in code before anything reaches the approval queue.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import db, roles, validate
from .ingest import FeedError, hash_inputs, parse_int, parse_price, read_feed, read_optional
from .llm import LLMError, LLMRefusal
from .pack import Pack
from .validate import money

EXIT_OK, EXIT_DATA, EXIT_RUNTIME = 0, 2, 3
OPEN = ("pending", "approved")


def one_line(text: str, limit: int = 240) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


class Run:
    def __init__(self, con, pack: Pack, llm, config: dict, run_id: int, run_date: str):
        self.con, self.pack, self.llm, self.config = con, pack, llm, config
        self.run_id, self.run_date = run_id, run_date
        self.auto_published: list[int] = []  # take-downs to write to the outbox after commit

    # ------------------------------------------------------------ small helpers

    def decide(self, subject: str, action: str, reason: str) -> None:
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
            "UPDATE queue SET status='withdrawn', decided_at=?, decided_by='system', note=? WHERE id=?",
            (db.now(), one_line(reason), row["id"]),
        )
        self.decide(f"queue #{row['id']}", "withdraw", f"{row['kind']} draft withdrawn: {reason}")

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
        for row in rows or []:
            email = row.get("email", "").lower()
            if not email or self.suppressed(email):
                continue
            self.con.execute(
                "INSERT INTO suppression(email, source, at) VALUES (?,?,?)",
                (email, "unsubscribe_log", row.get("unsubscribed_at", "")),
            )
            self.decide(email, "suppress", "on the unsubscribe log: never emailed")

    def load_watchers(self, rows: list[dict] | None) -> None:
        opt_in = self.pack["email"]["opt_in_value"]
        for row in rows or []:
            watch_id = row.get("watch_id", "")
            if not watch_id:
                continue
            email = row.get("email", "").lower()
            if "@" not in email:
                email = ""
            opted = 1 if row.get("opted_in", "") == opt_in else 0
            self.con.execute(
                "INSERT INTO watchers(watch_id, name, email, wants, max_price, opted_in, first_run) VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(watch_id) DO UPDATE SET name=excluded.name, email=excluded.email, wants=excluded.wants, "
                "max_price=excluded.max_price, opted_in=excluded.opted_in",
                (watch_id, row.get("name", ""), email, row.get("wants", ""), parse_int(row.get("max_price", "")), opted, self.run_id),
            )

    # ------------------------------------------------------------ feed: rules in code

    def process_feed(self, rows: list[dict]) -> list[dict]:
        id_field = self.pack["feed"]["id"]
        seen: dict[str, dict] = {}
        conflicts: set[str] = set()
        for row in rows:
            item_id = row.get(id_field, "")
            if not item_id:
                self.flag("feed", f"a feed row has no stock number ({self.title(row) or 'no details'})")
                self.decide("feed row", "flag", "row has no stock number; cannot be processed")
            elif item_id not in seen:
                seen[item_id] = row
            elif row == seen[item_id]:
                self.decide(item_id, "skip", "duplicate row in the same feed; processed once")
            else:
                conflicts.add(item_id)
        plans = []
        for item_id, row in seen.items():
            if item_id in conflicts:
                self.flag(item_id, f"{self.title(row)}: the feed has two different rows for this stock number")
                self.decide(item_id, "flag", "conflicting duplicate rows in the feed; not guessed, flagged")
                continue
            plan = self.check_item(item_id, row)
            if plan:
                plans.append(plan)
        return plans

    def check_item(self, item_id: str, row: dict) -> dict | None:
        feed, adv = self.pack["feed"], self.pack["advertise"]
        mem = self.item(item_id)
        status = row.get(feed["status"], "").lower()
        event = row.get(feed["event"], "").lower()
        kind, price = parse_price(row.get(feed["price"], ""), adv["price_on_application"])
        photos = parse_int(row.get(feed["photos"], ""))
        title = self.title(row)
        advertised_before = bool(mem) and bool(
            self.con.execute("SELECT 1 FROM ads WHERE item_id=?", (item_id,)).fetchone() or self.open_queue(item_id=item_id, kinds=("ad",))
        )
        flagged, plan = 0, None

        if status in adv["sold_statuses"] or event in adv["sold_events"]:
            count = self.takedown(item_id, "sold")
            if count:
                self.decide(item_id, "takedown", f"sold: {count} live ad(s) taken down in this run")
            else:
                self.decide(item_id, "skip", "sold: no live ads to take down")
            status = status if status in adv["sold_statuses"] else adv["sold_statuses"][0]
        elif status not in adv["statuses"]:
            count = self.takedown(item_id, f"status '{status}'")
            extra = f"; {count} live ad(s) taken down" if count else ""
            self.decide(item_id, "skip", f"status '{status or 'blank'}' is never advertised{extra}")
        else:
            problems = []
            if photos is None:
                problems.append("photo count is missing or not a number")
            elif photos < adv["min_photos"]:
                problems.append(f"{photos} photos, needs at least {adv['min_photos']}")
            if kind == "missing":
                problems.append(f"no price and not marked {adv['price_on_application']}")
            elif kind == "invalid":
                problems.append("the price is not a valid amount")
            if problems:
                flagged = 1
                text = "; ".join(problems)
                self.flag(item_id, f"{title}: cannot be advertised yet: {text}")
                self.decide(item_id, "flag", f"not advertised, flagged for {self.pack.owner}: {text}")
            else:
                plan = self.trigger(item_id, row, mem, event, price, photos, advertised_before)

        price_text = str(price) if kind == "ok" else (adv["price_on_application"] if kind == "poa" else "")
        self.con.execute(
            "INSERT INTO items(item_id, data, price, status, flagged, first_run, last_run) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(item_id) DO UPDATE SET data=excluded.data, price=excluded.price, status=excluded.status, "
            "flagged=excluded.flagged, last_run=excluded.last_run",
            (item_id, db.dumps(row), price_text, status, flagged, self.run_id, self.run_id),
        )
        return plan

    def trigger(self, item_id, row, mem, event, price, photos, advertised_before) -> dict | None:
        """The item may be advertised. Decide whether this feed row is a reason to."""
        feed, adv = self.pack["feed"], self.pack["advertise"]
        threshold = adv["min_price_drop"]
        mem_price = int(mem["price"]) if mem and (mem["price"] or "").isdigit() else None
        price_label = money(price) if price is not None else adv["poa_text"]
        base = {"id": item_id, "row": row, "price": price, "old_price": None}

        if mem and mem["status"] in adv["sold_statuses"]:
            return {**base, "trigger": "new", "reason": f"back in the feed as available after being sold; {photos} photos, {price_label}"}
        if mem and mem["flagged"] and not advertised_before:
            return {**base, "trigger": "new", "reason": f"was flagged, now meets the requirements: {photos} photos, {price_label}"}

        price_changed = advertised_before and mem is not None and (mem["price"] or "") != (str(price) if price is not None else adv["price_on_application"])
        if event in adv["price_change_events"] or price_changed:
            old = mem_price if mem_price is not None else parse_price(row.get(feed["old_price"], ""), adv["price_on_application"])[1]
            if old is None or price is None:
                if advertised_before:
                    self.flag(item_id, f"{self.title(row)}: price changed to {price_label} but live ads may still show the old price")
                self.decide(item_id, "skip", "price change without two comparable prices; not re-advertised")
                return None
            drop = old - price
            if drop >= threshold:
                for draft in self.open_queue(item_id=item_id, kinds=("ad",)):
                    self.withdraw(draft, f"superseded by the new price {money(price)}")
                return {**base, "trigger": "price_drop", "old_price": old,
                        "reason": f"price dropped from {money(old)} to {money(price)}: {money(drop)} meets the {money(threshold)} threshold"}
            if drop > 0:
                self.decide(item_id, "skip", f"price drop of {money(drop)} ({money(old)} to {money(price)}) is under {money(threshold)}; not re-advertised")
            elif drop < 0:
                if self.con.execute("SELECT 1 FROM ads WHERE item_id=? AND status='live'", (item_id,)).fetchone():
                    self.flag(item_id, f"{self.title(row)}: price rose from {money(old)} to {money(price)}; live ads still show the old price")
                    self.decide(item_id, "flag", f"price rose by {money(-drop)}; flagged because live ads show the old price")
                else:
                    self.decide(item_id, "skip", f"price rose by {money(-drop)}; a rise is not a reason to advertise")
            else:
                self.decide(item_id, "skip", "price change event but the price is the same; not re-advertised")
            return None

        if advertised_before:
            self.decide(item_id, "skip", "already advertised and nothing changed")
            return None
        return {**base, "trigger": "new", "reason": f"new to the feed, available, {photos} photos, {price_label}"}

    # ------------------------------------------------------------ replies

    def process_replies(self, rows: list[dict] | None) -> None:
        fresh = []
        for row in rows or []:
            digest = hashlib.sha256(db.dumps(row).encode()).hexdigest()
            if self.con.execute("SELECT 1 FROM replies_seen WHERE hash=?", (digest,)).fetchone():
                continue
            self.con.execute("INSERT INTO replies_seen(hash, run_id) VALUES (?,?)", (digest, self.run_id))
            fresh.append(row)
        if not fresh:
            return
        adv = self.pack["advertise"]
        unsub_patterns = self.pack.patterns("replies", "unsubscribe_patterns")
        context = []
        for index, row in enumerate(fresh):
            ref = row.get("reply_to", "")
            watcher = self.con.execute("SELECT * FROM watchers WHERE watch_id=?", (ref,)).fetchone()
            item = self.item(ref)
            about = []
            if item:
                about.append(item)
            elif watcher and watcher["email"]:
                for contact in self.con.execute("SELECT item_id FROM contacts WHERE email=?", (watcher["email"],)):
                    found = self.item(contact["item_id"])
                    if found:
                        about.append(found)
            context.append({"row": row, "watcher": watcher, "about": about})
        data = {"replies": [
            {"index": i, "channel": c["row"].get("channel", ""), "message": c["row"].get("message", ""),
             "items_this_reply_is_about": [
                 {"item": self.title(db.loads(it["data"], {})), "status": it["status"]} for it in c["about"]]}
            for i, c in enumerate(context)]}
        result = self.llm.call("analyst", "classify_replies", roles.classify_system(self.pack), data, roles.classify_schema(self.pack))
        by_index = {r.get("index"): r for r in result.get("replies", []) if isinstance(r, dict)}
        categories = self.pack["replies"]["categories"]

        for index, entry in enumerate(context):
            row, watcher = entry["row"], entry["watcher"]
            ref, message = row.get("reply_to", ""), row.get("message", "")
            verdict = by_index.get(index, {})
            category = verdict.get("category") if verdict.get("category") in categories else "other"
            summary = one_line(verdict.get("summary") or "reply could not be summarised; read the message", 200)
            wants_stop = any(p.search(message) for p in unsub_patterns) or category == "unsubscribe"
            subject = f"reply {ref or '?'}"
            if wants_stop:
                email = watcher["email"] if watcher else ""
                if email:
                    if not self.suppressed(email):
                        self.con.execute("INSERT INTO suppression(email, source, at) VALUES (?,?,?)",
                                         (email, f"reply via {row.get('channel', '')}", row.get("received_at", "")))
                    for draft in self.open_queue(recipient=email, kinds=("email",)):
                        self.withdraw(draft, f"{email} unsubscribed")
                    self.decide(subject, "unsubscribe", f"{watcher['name']} asked to stop: {email} is suppressed for good, no reply is sent")
                else:
                    category = "other"
                    summary = f"Asks to unsubscribe but the sender is not on the watch list. {summary}"
            if category != "unsubscribe":
                notes = []
                if not watcher and not self.item(ref):
                    notes.append(f"'{ref}' matches no car or watcher on file")
                sold = [it["item_id"] for it in entry["about"] if it["status"] in adv["sold_statuses"]]
                if sold:
                    notes.append(f"stock {', '.join(sold)} is sold")
                    if category in ("other", "viewing_request"):
                        category = "sold_car_enquiry"
                full = summary + (f" [{'; '.join(notes)}]" if notes else "")
                self.con.execute(
                    "INSERT INTO handoffs(run_id, kind, ref, channel, received_at, message, category, summary, owner, status, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (self.run_id, "reply", ref, row.get("channel", ""), row.get("received_at", ""), message, category,
                     one_line(full), self.pack.owner, "open", db.now()),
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
        if not todo:
            return
        data = {"items": [{"id": p["id"], "item": self.title(p["row"]), "description": p["safe_description"]} for p in todo]}  # never the cut-off part
        result = self.llm.call("analyst", "vet_facts", roles.vet_system(self.pack), data, roles.VET_SCHEMA)
        by_id = {r.get("id"): r for r in result.get("items", []) if isinstance(r, dict)}
        for plan in todo:
            verdict = by_id.get(plan["id"], {})
            kept, dropped = [], []
            for fact in verdict.get("facts", [])[:8]:
                fact = one_line(fact, 80)
                banned = any(p.search(fact) for p in self.pack.patterns("copy", "banned_patterns"))
                if validate.grounded(fact, plan["safe_description"]) and not banned and not validate.money_in(fact):
                    kept.append(fact)
                else:
                    dropped.append(fact)
            plan["facts"] = kept
            if dropped:
                self.decide(plan["id"], "drop fact", f"not backed by the safe part of the description, left out: {'; '.join(dropped)}")
            if verdict.get("suspicious") and "feed_text_suspicious" not in plan["flags"]:
                plan["flags"].append("feed_text_suspicious")
                self.flag(plan["id"], f"{self.title(plan['row'])}: the analyst found suspicious text in the description: {one_line(verdict.get('suspicious_reason'), 120)}")

    def allowed_numbers(self, plan: dict) -> set[str]:
        numbers = validate.numbers_in(" ".join(self.details(plan["row"]).values()))
        numbers |= validate.numbers_in(" ".join(plan.get("facts", [])))
        numbers |= validate.numbers_in(self.pack.footer) | validate.numbers_in(plan["id"])
        for value in (plan["price"], plan["old_price"]):
            if value is not None:
                numbers.add(str(value))
        return numbers

    def draft_ads(self, plan: dict) -> bool:
        """Writer drafts all channels for one item; code and the reviewer check; one retry."""
        pack, row = self.pack, plan["row"]
        adv = pack["advertise"]
        price = plan["price"]
        prices = {v for v in (price, plan["old_price"]) if v is not None}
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
            "price_display": money(price) if price is not None else adv["poa_text"],
            "facts": plan["facts"],
            "why_now": "price drop" if plan["trigger"] == "price_drop" else "new in stock",
            "channels": channels,
        }
        if plan["old_price"] is not None:
            data["old_price_display"] = money(plan["old_price"])
        source = {k: data[k] for k in ("item", "details", "price_display", "facts", "why_now")}
        if "old_price_display" in data:
            source["old_price_display"] = data["old_price_display"]

        problems: list[str] = []
        final: dict[str, dict] = {}
        for attempt in (1, 2):
            if problems:
                data["problems"] = problems
            try:
                draft = self.llm.call("writer", "write_ads", roles.writer_system(pack), data, roles.ads_schema(pack))
            except LLMRefusal:
                problems = ["the writer declined to write this item"]
                break
            problems, final = [], {}
            numbers = self.allowed_numbers(plan)
            for name in pack["channels"]:
                fields, found = validate.assemble_channel(name, draft.get(name, {}) or {}, pack)
                text = "\n".join(fields.values())
                found += [f"{name}: {p}" for p in validate.check_text(text, pack=pack, allowed_prices=prices, allowed_numbers=numbers)]
                found += [f"{name}: {p}" for p in validate.check_price_shown(text, pack=pack, price=price)]
                problems += found
                final[name] = fields
            if not problems and self.config.get("reviewer_enabled", True):
                try:
                    review = self.llm.call("reviewer", "review_ads", roles.reviewer_system(pack), {"source": source, "draft": final}, roles.REVIEW_SCHEMA)
                except LLMRefusal:
                    review = {"ok": False, "unsupported": ["the reviewer declined to check this draft"]}
                if not review.get("ok", False):
                    problems = [f"reviewer: {one_line(p, 160)}" for p in review.get("unsupported", [])] or ["reviewer: draft not approved"]
            if not problems:
                break
        if problems:
            text = "; ".join(problems[:4])
            self.flag(plan["id"], f"{self.title(row)}: ad copy failed the checks twice and was not queued: {text}")
            self.decide(plan["id"], "flag", f"copy failed the checks twice, nothing queued: {text}")
            return False

        price_text = str(price) if price is not None else adv["price_on_application"]
        for name, fields in final.items():
            payload = {"item_id": plan["id"], "item": self.title(row), "channel": name, "trigger": plan["trigger"],
                       "price": price_text, "fields": fields, "characters": {k: len(v) for k, v in fields.items()}}
            self.con.execute(
                "INSERT INTO queue(run_id, kind, item_ids, channel, payload, reason, flags, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (self.run_id, "ad", db.dumps([plan["id"]]), name, db.dumps(payload), plan["reason"], db.dumps(plan["flags"]), "pending", db.now()),
            )
        self.decide(plan["id"], "advertise", f"{plan['reason']}; {len(final)} drafts queued for approval")
        return True

    # ------------------------------------------------------------ watch-list emails

    def match_and_email(self, plans: list[dict]) -> None:
        pack, rules = self.pack, self.pack["email"]
        candidates = [p for p in plans if p.get("drafted") and p["trigger"] in rules["triggers"]]
        watchers = self.con.execute("SELECT * FROM watchers ORDER BY watch_id").fetchall()
        eligible, first_by_email = [], {}
        for w in watchers:
            label = f"{w['watch_id']} {w['name']}"
            if not w["email"]:
                self.decide(label, "skip", "no valid email address on the watch list")
            elif not w["opted_in"]:
                self.decide(label, "skip", f"not opted in (needs '{rules['opt_in_value']}'): never emailed")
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
                self.decide(f"{w['watch_id']} {w['name']}", "skip", "no newly advertised car in this run to match")
            return

        by_item = {p["id"]: p for p in candidates}
        data = {
            "watchers": [{"watch_id": w["watch_id"], "wants": w["wants"]} for w in eligible],  # no names or emails needed to match
            "items": [{"item_id": p["id"], "item": self.title(p["row"])} for p in candidates],
        }
        result = self.llm.call("analyst", "match_watchers", roles.match_system(pack), data, roles.MATCH_SCHEMA)
        verdicts = {}
        for r in result.get("results", []):
            if isinstance(r, dict) and r.get("item_id") in by_item:
                verdicts[(r.get("watch_id"), r["item_id"])] = (bool(r.get("match")), one_line(r.get("reason"), 140))

        people: dict[str, dict] = {}
        for w in eligible:
            label = f"{w['watch_id']} {w['name']}"
            person = people.setdefault(w["email"], {"name": w["name"], "wants": [], "items": {}, "labels": []})
            person["labels"].append(label)
            misses = []
            for item_id, plan in by_item.items():
                matched, why = verdicts.get((w["watch_id"], item_id), (False, "analyst gave no verdict"))
                name = f"{item_id} {self.title(plan['row'])}"
                if not matched:
                    misses.append(f"{item_id}: {why}")
                    continue
                price, cap = plan["price"], w["max_price"]
                if price is None and not rules.get("poa_can_match", False):
                    self.decide(label, "skip", f"{name} fits '{w['wants']}' but has no price to check against the budget")
                elif price is not None and cap is not None and price > cap:
                    self.decide(label, "skip", f"{name} fits '{w['wants']}' but {money(price)} is over the {money(cap)} limit")
                elif rules.get("contact_policy") == "once_ever" and self.con.execute("SELECT 1 FROM contacts WHERE email=?", (w["email"],)).fetchone():
                    self.decide(label, "skip", f"{name} fits but this person was already contacted once (policy: once ever)")
                elif self.con.execute("SELECT 1 FROM contacts WHERE email=? AND item_id=?", (w["email"], item_id)).fetchone() or any(
                        True for q in self.open_queue(item_id=item_id, recipient=w["email"], kinds=("email",))):
                    self.decide(label, "skip", f"{name} fits but this person was already contacted about it: no double contact")
                else:
                    budget = "price on application, so the email says so and makes no budget claim" if price is None else (
                        f"{money(price)} is within {money(cap)}" if cap is not None else f"{money(price)}, no price limit given")
                    self.decide(label, "match", f"{name} fits '{w['wants']}' ({why}); {budget}")
                    person["items"][item_id] = plan
                    if w["wants"] not in person["wants"]:
                        person["wants"].append(w["wants"])
            if not any(verdicts.get((w["watch_id"], i), (False, ""))[0] for i in by_item):
                self.decide(label, "skip", f"no new car fits '{w['wants']}': {one_line('; '.join(misses), 170)}")

        for email, person in people.items():
            if person["items"]:
                self.draft_email(email, person)

    def draft_email(self, email: str, person: dict) -> None:
        pack, rules, adv = self.pack, self.pack["email"], self.pack["advertise"]
        plans = list(person["items"].values())
        tail = f"\n\n{rules['unsubscribe_line']}\n{pack.footer}"
        data = {
            "first_name": person["name"].split()[0] if person["name"].strip() else "there",
            "wants": person["wants"],
            "items": [{"item": self.title(p["row"]), "details": self.details(p["row"]),
                       "price_display": money(p["price"]) if p["price"] is not None else adv["poa_text"],
                       "facts": p["facts"]} for p in plans],
            "subject_budget": rules["subject_max"],
            "body_budget": rules["body_max"] - len(tail),
        }
        prices = {p["price"] for p in plans if p["price"] is not None}
        numbers = validate.numbers_in(rules["unsubscribe_line"])
        for p in plans:
            numbers |= self.allowed_numbers(p)
        label = "; ".join(person["labels"])
        problems: list[str] = []
        subject = body = ""
        for attempt in (1, 2):
            if problems:
                data["problems"] = problems
            try:
                draft = self.llm.call("writer", "write_email", roles.email_system(pack), data, roles.EMAIL_SCHEMA)
            except LLMRefusal:
                problems = ["the writer declined to write this email"]
                break
            subject = one_line(draft.get("subject", ""), 400)
            body = str(draft.get("body", "")).strip()
            for line in (rules["unsubscribe_line"], pack.footer):
                body = body.replace(line, "").strip()
            body += tail
            problems = []
            if not subject:
                problems.append("subject is empty")
            if len(subject) > rules["subject_max"]:
                problems.append(f"subject is {len(subject)} characters, limit {rules['subject_max']}")
            if len(body) > rules["body_max"]:
                problems.append(f"body is {len(body)} characters, limit {rules['body_max']}")
            text = f"{subject}\n{body}"
            problems += validate.check_text(text, pack=pack, allowed_prices=prices, allowed_numbers=numbers)
            for p in plans:
                if p["price"] is not None and money(p["price"]) not in body:
                    problems.append(f"the price {money(p['price'])} for {self.title(p['row'])} must be shown exactly")
                if p["price"] is None and adv["poa_text"].lower() not in body.lower():
                    problems.append(f"{self.title(p['row'])} has no price: the email must say '{adv['poa_text']}'")
            if not problems and self.config.get("reviewer_enabled", True):
                source = {"first_name": data["first_name"], "wants": data["wants"], "items": data["items"], "why_now": "new in stock"}
                try:
                    review = self.llm.call("reviewer", "review_email", roles.reviewer_system(pack),
                                           {"source": source, "draft": {"subject": subject, "body": body}}, roles.REVIEW_SCHEMA)
                except LLMRefusal:
                    review = {"ok": False, "unsupported": ["the reviewer declined to check this draft"]}
                if not review.get("ok", False):
                    problems = [f"reviewer: {one_line(p, 160)}" for p in review.get("unsupported", [])] or ["reviewer: draft not approved"]
            if not problems:
                break
        if problems:
            text = "; ".join(problems[:4])
            self.flag(email, f"watch-list email to {person['name']} failed the checks twice and was not queued: {text}")
            self.decide(label, "flag", f"email failed the checks twice, nothing queued: {text}")
            return
        item_ids = [p["id"] for p in plans]
        payload = {"to": email, "name": person["name"], "subject": subject, "body": body, "item_ids": item_ids,
                   "prices": {p["id"]: (str(p["price"]) if p["price"] is not None else adv["price_on_application"]) for p in plans}}
        flags = sorted({f for p in plans for f in p["flags"]})
        reason = f"opted in, not unsubscribed, not contacted before about {', '.join(item_ids)}; one email for this run"
        self.con.execute(
            "INSERT INTO queue(run_id, kind, item_ids, recipient, payload, reason, flags, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (self.run_id, "email", db.dumps(item_ids), email, db.dumps(payload), reason, db.dumps(flags), "pending", db.now()),
        )
        self.decide(label, "email", f"one email about {', '.join(item_ids)} queued for approval")


# ---------------------------------------------------------------- outbox and alerts

def outbox_record(row) -> dict:
    return {
        "queue_id": row["id"], "kind": row["kind"], "channel": row["channel"], "recipient": row["recipient"],
        "item_ids": db.loads(row["item_ids"], []), "payload": db.loads(row["payload"], {}), "reason": row["reason"],
        "approved_by": row["decided_by"], "approved_at": row["decided_at"], "note": row["note"],
        "written_at": db.now(),
        "delivery": "none: this file is the outbox, nothing is sent or published anywhere",
    }


def append_outbox(out_dir: Path, rows) -> int:
    """Appends records to the outbox file. A queue id is never written twice."""
    path = out_dir / "outbox.jsonl"
    out_dir.mkdir(parents=True, exist_ok=True)
    done = set()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                done.add(json.loads(line)["queue_id"])
    written = 0
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            if row["id"] not in done:
                handle.write(json.dumps(outbox_record(row), ensure_ascii=False) + "\n")
                written += 1
    return written


def write_alert(out_dir: Path, run_date: str, kind: str, message: str, exit_code: int) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    folder = out_dir / "alerts"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"alert-{run_date}-{stamp}.json"
    alert = {"level": "error", "kind": kind, "run_date": run_date, "message": message, "at": db.now(), "exit_code": exit_code,
             "effect": "run stopped; nothing was drafted, queued or changed in memory"}
    path.write_text(json.dumps(alert, indent=2) + "\n", encoding="utf-8")
    log_run(out_dir, {"run_date": run_date, "status": "failed", "kind": kind, "message": message, "alert": str(path.name), "at": db.now()})
    print(f"ALERT [{kind}] {message}", file=sys.stderr)
    print(f"Run stopped. Nothing was drafted or changed. Alert written to {path}", file=sys.stderr)
    return path


def log_run(out_dir: Path, record: dict) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "run_log.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- the run

def execute(*, run_date: str, data_dir: Path, pack: Pack, config: dict, llm_factory, db_path: Path, out_dir: Path) -> int:
    files = pack["files"]
    feed_path = data_dir / files["feed"]

    # 1. Fail safe: the key data file is checked before memory is opened and before any model call.
    try:
        feed_rows = read_feed(feed_path, pack["feed"]["required_columns"])
        watch_rows = read_optional(data_dir / files["watch_list"])
        unsub_rows = read_optional(data_dir / files["unsubscribe_log"])
        reply_rows = read_optional(data_dir / files["replies"])
    except FeedError as exc:
        write_alert(out_dir, run_date, "data_file", str(exc), EXIT_DATA)
        return EXIT_DATA

    con = db.connect(db_path)
    inputs = [data_dir / name for name in files.values()] + [pack.path / "rules.yaml", pack.path / "SKILL.md"]
    input_hash = hash_inputs(inputs)
    same = con.execute("SELECT id FROM runs WHERE run_date=? AND input_hash=? AND status='completed'", (run_date, input_hash)).fetchone()
    if same:
        print(f"Run for {run_date} with these exact inputs already completed (run #{same['id']}). Nothing to do.")
        return EXIT_OK

    con.execute("BEGIN IMMEDIATE")
    try:
        llm = llm_factory()
        cur = con.execute("INSERT INTO runs(run_date, data_dir, input_hash, status, started_at) VALUES (?,?,?,?,?)",
                          (run_date, str(data_dir), input_hash, "running", db.now()))
        run = Run(con, pack, llm, config, cur.lastrowid, run_date)
        run.load_suppression(unsub_rows)
        run.load_watchers(watch_rows)
        plans = run.process_feed(feed_rows)      # rules in code; take-downs happen here
        run.process_replies(reply_rows)           # opt-outs land before any email is drafted
        run.vet_facts(plans)
        for plan in plans:
            plan["drafted"] = run.draft_ads(plan)
        run.match_and_email(plans)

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
        write_alert(out_dir, run_date, "model_call", str(exc), EXIT_RUNTIME)
        return EXIT_RUNTIME
    except Exception as exc:  # anything unexpected: leave memory exactly as it was
        con.execute("ROLLBACK")
        write_alert(out_dir, run_date, "unexpected", f"{type(exc).__name__}: {exc}", EXIT_RUNTIME)
        return EXIT_RUNTIME

    if run.auto_published:
        marks = ",".join("?" * len(run.auto_published))
        append_outbox(out_dir, con.execute(f"SELECT * FROM queue WHERE id IN ({marks})", run.auto_published).fetchall())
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
    return EXIT_OK
