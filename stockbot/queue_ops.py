"""The approval queue: approve, reject, publish. Publishing means appending to the outbox file."""
from __future__ import annotations

import csv
import re
from pathlib import Path

from . import db, validate
from .ingest import MAX_FIELD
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


LOCKED = "the list, the reply line, the unsubscribe line and the business line are written by code and cannot be changed; edit the subject and the opening"


PRICE_WORDS = re.compile(r"\b(free|thou|grand|thousand|hundred|million|dollars?|bucks?|cents?|half[- ]price|per (?:week|month|day)|weekly|monthly)\b", re.IGNORECASE)


PRICE_TWISTS = {"from", "plus", "each", "over", "above", "under", "below", "about", "around", "approx", "approximately", "previously", "before",
                "earlier", "was", "were", "deposit", "per", "weekly", "monthly", "excluding", "ex", "less", "off", "minus", "starting", "upwards"}


def number_uses(parts) -> set[tuple[str, str]]:
    """Every figure in the given texts as it is written. A person at the desk may reword a draft, but a number stays
    the thing it was. A name with a digit in it ("CX-3", "183kW") may stand anywhere, as itself: ("cx3", "*").
    A price is its exact written form: ("$16,880", "$"). A bare number keeps the word after it, read within one field:
    ("114,888", "km"), ("2017", "mazda"), so the 3 of "CX-3" cannot become "3 km" and a year cannot become a price."""
    uses = set()
    for text in parts:
        chunks = re.sub(r"#\w+", " ", text).split()  # hashtags have their own check
        for i, chunk in enumerate(chunks):
            if not any(ch.isdigit() for ch in chunk):
                continue
            core = chunk.lstrip("([\"'").rstrip(".,;:!?)]\"'")
            if core.startswith("$"):
                uses.add((core, "$"))
            elif any(ch.isalpha() for ch in core):
                uses.add((re.sub(r"[^a-z0-9]", "", core.lower()), "*"))
            else:
                word = re.match(r"[A-Za-z]+", chunks[i + 1]) if chunk.endswith(core[-1:]) and i + 1 < len(chunks) else None
                uses.add((core, word.group(0).lower() if word else ""))
    return uses


def kept_numbers(before: list[str], after: list[str], price: int | None = None, earlier: set[int] = frozenset(),
                 titles: list[list[str]] = (), unit: str = "") -> list[str]:
    """What an edit may not do with figures. `before` is what the draft and the item's own name already said, one
    text per field; `after` is the edited draft, one text per field; `titles` are the name parts of each item."""
    old, new, problems = "\n".join(before), "\n".join(after), []

    def in_its_name(core: str, follows: str) -> bool:
        """A number that is part of the item's name may be used where the name is: "Silverado 1500 is ready" after
        its make or model, "2017 CX-3" before another part of the name."""
        for parts in titles:
            tokens = " ".join(parts).split()
            if core not in tokens:
                continue
            at = tokens.index(core)
            if at == 0:
                return bool(follows) and any(re.match(r"[A-Za-z]+", t) and re.match(r"[A-Za-z]+", t).group(0).lower() == follows for t in tokens[1:])
            return len(re.findall(rf"(?<![\w,.]){re.escape(core)}(?![\w,])", new)) == len(
                re.findall(rf"\b{re.escape(tokens[at - 1])}\s+{re.escape(core)}(?![\w,])", new, re.IGNORECASE))
        return False

    for core, kind in sorted(number_uses(after) - number_uses(before)):
        if kind not in ("$", "*") and in_its_name(core, kind):
            continue
        shown = core if kind in ("$", "*", "") else f"{core} {kind}"
        problems.append(f"a number must stay as the draft wrote it; '{shown}' is new")
    for word in PRICE_WORDS.findall(new):
        if not re.search(rf"\b{re.escape(word)}\b", old, re.IGNORECASE):
            problems.append(f"'{word}' reads as a price or a payment, and those come from the feed only")
    around = lambda text, figure: {(m.group(1) or "").lower() for m in re.finditer(rf"(?:([A-Za-z]+)[^A-Za-z0-9$]*)?{re.escape(figure)}(?!,?\d)", text)}
    for value in earlier:  # the earlier price keeps the word that stood before it ("was $16,480"), or goes
        figure = validate.money(value)
        if new.count(figure) > old.count(figure) or around(new, figure) - around(old, figure) - {"was"}:
            problems.append(f"the earlier price {figure} must stay worded as it was")
    if price is not None:  # words put around the price can change what it means: "from", "plus", "each", "previously"
        figure = validate.money(price)
        def plain(text: str) -> str:  # "now $15,980, was $16,480": the words that lead into the earlier price belong to it
            for value in earlier:
                text = re.sub(rf"\(?\b(?:was|were|previously|down from|reduced from)\s+{re.escape(validate.money(value))}(?!,?\d)\)?", " ", text, flags=re.IGNORECASE)
            return text
        units = r"(?:\s+" + r"\s+".join(re.escape(word) for word in unit.split()) + r"(?![A-Za-z]))?+" if unit.split() else ""  # "per week" belongs to the price
        after_it = lambda text: {m.group(1).lower() for m in re.finditer(rf"{re.escape(figure)}(?!,?\d){units}[^A-Za-z0-9$.!?]*([A-Za-z]+)", text, re.IGNORECASE)}
        fresh = (around(plain(new), figure) - around(plain(old), figure) - {""}) | (after_it(plain(new)) - after_it(plain(old)))
        hard = sorted(w for w in fresh if w in PRICE_TWISTS)
        if hard:
            problems.append(f"'{hard[0]}' next to the price changes what the price means")
        elif fresh:
            problems.append(f"{validate.SOFT}: the wording around the price changed ('{sorted(fresh)[0]}')")
    return problems


def email_tail(pack: Pack, body: str) -> str:
    """The part of a watch-list email that code wrote: the list of items with their prices, the closing line, the
    unsubscribe line and the business line. A person at the desk may rewrite what stands before it, never this."""
    for mark in ("\n\n- ", "\n\n" + pack["email"]["closing_line"], "\n\n" + pack["email"]["unsubscribe_line"]):
        cut = body.find(mark)
        if cut > 0:
            return body[cut:]
    return ""


def _edited_ad(con, pack: Pack, row, payload: dict, fields: dict) -> tuple[dict, list[str]]:
    spec = pack["channels"].get(row["channel"] or "")
    if not spec:
        raise EditRefused(f"the rules no longer list the channel '{row['channel']}'")
    footer = pack.footer
    old = {k: str(v) for k, v in (payload.get("fields") or {}).items()}
    new = {}
    for name, text in old.items():
        value = fields.get(name, text)
        if not isinstance(value, str):
            raise EditRefused(f"{name} is not usable text")
        if len(value) > MAX_FIELD:
            raise EditRefused(f"{name} is longer than {MAX_FIELD} characters, the most one field can hold")
        new[name] = validate.model_text(value, keep_newlines=spec["fields"].get(name, 0) > 200).strip()
    if new == old:
        raise EditRefused("nothing was changed")
    for name, text in new.items():  # the business line: once, in its own field, with nothing but hashtags after it
        count = text.lower().count(footer.lower())
        if name != spec["footer_field"]:
            if count:
                raise EditRefused(f"the business line belongs in the {spec['footer_field']} only")
            continue
        if count != 1 or footer not in text:
            raise EditRefused(f"the text must carry the business line exactly once, as the rules give it ('{footer}')")
        head, after = text.split(footer)
        if head and not (head.endswith("\n") if spec["fields"].get(name, 0) > 200 else head[-1].isspace()):
            raise EditRefused("the business line stands on its own line")
        if not head.strip():
            raise EditRefused(f"{name} has no text of its own")
        if head.strip()[-1] not in ".!?":
            raise EditRefused(f"{name} must end with a full sentence before the business line")
        if "#" in head and spec.get("max_hashtags") is not None:
            raise EditRefused("hashtags go after the business line, not in the text")
        if any(not validate.HASHTAG.match(word) for word in after.split()) or (after.strip() and spec.get("max_hashtags") is None):
            raise EditRefused("only hashtags may follow the business line")
    strip = lambda parts: "\n".join(parts.values()).replace(footer, " ")
    before, after = strip(old), strip(new)
    item = con.execute("SELECT data FROM items WHERE item_id=?", (payload.get("item_id"),)).fetchone()
    data = db.loads(item["data"], {}) if item else {}
    names = [str(data.get(f, "")) for f in pack["feed"]["title_fields"] if data.get(f)]
    own = " ".join([*names, *(str(data.get(f, "")) for f in pack["feed"]["detail_fields"] if data.get(f))])
    price = int(payload["price"]) if str(payload.get("price") or "").isdigit() else None
    prices = set(validate.money_in(before)) | ({price} if price is not None else set())  # what the feed gave this draft
    numbers = validate.numbers_in(before) | validate.numbers_in(own) | {str(v) for v in prices}
    source = f"{before} {own}"
    if payload.get("trigger") == "price_drop":
        source += " " + str(pack["copy"].get("vocabulary_price_drop", ""))
    found = validate.check_text(after, pack=pack, allowed_prices=prices, allowed_numbers=numbers, source=source, names=names)
    found += validate.check_price_shown(after, pack=pack, price=price)
    earlier = prices - {price}
    if payload.get("trigger") == "price_drop" and price is not None and len(earlier) == 1:
        found += validate.check_price_drop_wording(after, next(iter(earlier)), price)
    bare = lambda parts: [text.replace(footer, " ") for text in parts.values()]
    found += kept_numbers([*bare(old), " ".join(names)], bare(new), price, earlier, [names], unit=str(pack["advertise"].get("price_suffix") or ""))
    rules = validate.number_rules(pack, data, prices)
    was = validate.check_number_use(before, rules)
    found += [p for p in validate.check_number_use(after, rules) if p not in was]
    known = validate.known_words(pack, source)
    had = {t.lower() for t in re.findall(r"#\w+", before)}
    for tag in re.findall(r"#\w+", after):
        if tag.lower() in had:
            continue
        if known is not None and not validate.hashtag_ok(tag, known, numbers):
            found.append(f"the hashtag {tag} is not made of words from the data")
        elif {run for run in re.findall(r"\d+", tag)} & {str(v) for v in prices}:
            found.append(f"the hashtag {tag} carries a price; prices stand in the text, as the feed gave them")
    changed = dict(payload)
    changed["fields"] = new
    changed["characters"] = {k: len(v) for k, v in new.items()}
    return changed, found


def _edited_email(con, pack: Pack, row, payload: dict, fields: dict) -> tuple[dict, list[str]]:
    rules = pack["email"]
    old_subject, old_body = str(payload.get("subject") or ""), str(payload.get("body") or "")
    tail = email_tail(pack, old_body)
    if not tail:
        raise EditRefused("this email has no part a person can edit")
    subject, body = fields.get("subject", old_subject), fields.get("body", old_body)
    if not isinstance(subject, str) or not isinstance(body, str) or len(subject) > MAX_FIELD or len(body) > MAX_FIELD:
        raise EditRefused("the email is not usable text")
    body = body.replace("\r\n", "\n").rstrip()
    if not body.endswith(tail):
        raise EditRefused(LOCKED)
    subject = validate.model_text(subject, keep_newlines=False).strip()
    intro, old_intro = validate.model_text(body[:len(body) - len(tail)]).strip(), old_body[:len(old_body) - len(tail)]
    if subject == old_subject and intro == old_intro:
        raise EditRefused("nothing was changed")
    budget = min(400, rules["body_max"] - len(tail))
    if not subject:
        raise EditRefused("the subject is empty")
    if len(subject) > rules["subject_max"]:
        raise EditRefused(f"the subject is {len(subject)} characters and the limit is {rules['subject_max']}")
    if not intro:
        raise EditRefused("the opening is empty")
    if len(intro) > max(budget, len(old_intro)):
        raise EditRefused(f"the opening is {len(intro)} characters and the limit is {max(budget, len(old_intro))}")
    if intro[-1] not in ".!?:":
        raise EditRefused("the opening must end with a full sentence")
    lines = [line.strip().lstrip("\"'\u201c\u2018") for line in intro.split("\n")[1:] if line.strip()]
    if any(not re.match(r"[A-Za-z]{2,}|[AaI]\b", line) for line in lines):
        raise EditRefused("every line of the opening is a plain sentence; code writes the list")
    labels = [re.split(r"[.!?]\s", line.split(":")[0])[-1] for line in lines if re.search(r":\s*\S", line)]
    if intro.split("\n")[0].strip() != old_intro.strip().split("\n")[0].strip():
        raise EditRefused(f"the greeting stays as it is ('{old_intro.strip().splitlines()[0]}')")
    if len(intro.split("\n")) > len(old_intro.strip().split("\n")) + 4:
        raise EditRefused("the opening is a few lines at most, so the list stays in view")
    if rules["unsubscribe_line"] in intro or pack.footer.lower() in f"{subject}\n{intro}".lower():
        raise EditRefused(LOCKED)
    titles = []
    for item_id in db.loads(row["item_ids"], []):
        item = con.execute("SELECT data FROM items WHERE item_id=?", (item_id,)).fetchone()
        data = db.loads(item["data"], {}) if item else {}
        titles.append([str(data.get(f, "")) for f in pack["feed"]["title_fields"] if data.get(f)])
    first = str(payload.get("name") or "").split()[0] if str(payload.get("name") or "").strip() else "there"
    names = [*(n for parts in titles for n in parts), first]
    before, written = f"{old_subject}\n{old_intro}", f"{subject}\n{intro}"
    source = " ".join([before, first, *(" ".join(parts) for parts in titles), str(pack["copy"].get("vocabulary_email", ""))])
    numbers = validate.numbers_in(before) | validate.numbers_in(" ".join(" ".join(parts) for parts in titles))
    found = validate.check_text(written, pack=pack, allowed_prices=set(), allowed_numbers=numbers, source=source, names=names)

    def own_hits(text: str) -> list[str]:  # the opening names no price, finance or contact detail: code adds the items and prices
        for name in sorted({n for n in names if len(n) >= 2}, key=len, reverse=True):
            text = re.sub(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", " ", text, flags=re.IGNORECASE)
        return [hit.group(0) for hit in (pattern.search(text) for pattern in pack.patterns("email", "banned_patterns")) if hit]

    named = {t.lower() for parts in titles for t in " ".join(parts).split() if len(t) >= 3}
    if any(re.search(r"\d", label) or named & set(label.lower().split()) for label in labels):  # "Mazda CX-3: ..." reads as a list line
        raise EditRefused("every line of the opening is a plain sentence; code writes the list")
    found += kept_numbers([old_subject, old_intro, *(" ".join(parts) for parts in titles)], [subject, intro], titles=titles)
    was = own_hits(before)
    found += [f"not allowed in the part a person writes (code adds the {pack.noun}s and prices): '{h}'" for h in own_hits(written) if h not in was]
    changed = dict(payload)
    changed.update(subject=subject, body=intro + tail)
    return changed, found


def edit(con, pack: Pack, queue_id: int, by: str, fields: dict) -> int:
    """A person rewrites a pending draft. The stored draft is never changed: it is withdrawn and the edited text becomes
    a new pending draft, after the checks a model-written draft gets, with the draft being replaced as the proof of
    what the data says: the same price, no number it did not have, the dealer line in its place. In an email only the
    subject and the opening can change; the list with the prices stays as code wrote it. Wording that code cannot check
    against the data adds the flag unverified_wording, so a plain approve-all leaves the draft out.
    Returns the id of the new draft."""
    if not by.strip():
        raise ValueError("an edit must name who made it")
    row = con.execute("SELECT * FROM queue WHERE id=?", (queue_id,)).fetchone()
    if not row or row["status"] != "pending" or row["kind"] not in ("ad", "email"):
        raise EditRefused("only a draft that is still waiting can be edited")
    payload = db.loads(row["payload"], {})
    changed, found = (_edited_ad if row["kind"] == "ad" else _edited_email)(con, pack, row, payload, fields)
    hard = [p for p in found if not validate.is_soft(p)]
    if hard:
        raise EditRefused(hard[0])
    item = con.execute("SELECT data FROM items WHERE item_id=?", (payload.get("item_id"),)).fetchone() if row["kind"] == "ad" else None
    problem = validate.breaks_rules(pack, row["kind"], row["channel"], changed, db.loads(item["data"], {}) if item else None)
    if problem:
        raise EditRefused(problem)
    flags = db.loads(row["flags"], [])
    if len(found) > len(hard) and "unverified_wording" not in flags:
        flags.append("unverified_wording")
    who = by.strip()
    reason, _, editors = row["reason"].partition(" · edited by ")
    people = [e for e in editors.split(", ") if e]
    reason = f"{reason} · edited by {', '.join(people + [who] if who not in people else people)}"
    con.execute("SAVEPOINT desk_edit")
    try:
        cur = con.execute(
            "INSERT INTO queue(run_id, kind, item_ids, channel, recipient, payload, reason, flags, status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (row["run_id"], row["kind"], row["item_ids"], row["channel"], row["recipient"], db.dumps(changed), reason, db.dumps(flags), "pending", db.now()))
        done = con.execute("UPDATE queue SET status='withdrawn', note=? WHERE id=? AND status='pending'",
                           (f"edited by {who}: replaced by #{cur.lastrowid}", queue_id))
        if not done.rowcount:
            raise EditRefused("only a draft that is still waiting can be edited")
        note = "; flagged, because code could not check its new wording against the data" if len(found) > len(hard) else ""
        con.execute("INSERT INTO decisions(run_id, subject, action, reason) VALUES (?,?,?,?)",
                    (row["run_id"], f"queue #{queue_id}", "edit", f"{who} edited this draft at the desk; #{cur.lastrowid} replaces it and still needs approval{note}"))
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
        try:
            rows = list(csv.DictReader(handle, strict=True))
        except csv.Error as exc:  # a quote left open would swallow the lines after it into one note
            raise ValueError(f"the approvals file cannot be read ({exc}); nothing in it was applied") from exc
        handle.seek(0)
        reader = csv.DictReader(handle)
        header = [(n or "").strip().lower() for n in reader.fieldnames or []]
        names = {(n or "").strip().lower(): n for n in reader.fieldnames or []}
        if "id" not in names or "decision" not in names:
            raise ValueError("an approvals file needs the columns 'id' and 'decision'")
        twice = sorted({n for n in header if n and header.count(n) > 1})
        if twice:
            raise ValueError(f"the approvals file names a column more than once ({', '.join(twice)}); nothing in it was applied")
        seen: dict[int, str] = {}
        for number, row in enumerate(reader, 2):
            raw_id = (row.get(names["id"]) or "").strip()
            verdict = (row.get(names["decision"]) or "").strip().lower()
            note = (row.get(names.get("note", "")) or "").strip() if "note" in names else ""
            if None in row or row.get(names["id"]) is None or row.get(names["decision"]) is None or "\n" in note:  # a row may leave the note off
                unread.append(f"line {number}: the cells do not match the header")
            elif raw_id.isdigit() and len(raw_id) < 16 and verdict in APPROVE | REJECT:
                verdict = "approved" if verdict in APPROVE else "rejected"
                if seen.get(int(raw_id), verdict) != verdict:  # approve and reject for one id: neither is applied
                    decisions = [d for d in decisions if d[0] != int(raw_id)]
                    unread.append(f"line {number}: id {raw_id} is both approved and rejected in this file; left undecided")
                    seen[int(raw_id)] = "both"
                elif int(raw_id) not in seen:
                    seen[int(raw_id)] = verdict
                    decisions.append((int(raw_id), verdict, note))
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
