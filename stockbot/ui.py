"""Local approval desk: a small web page over the same memory file and the same approval functions the CLI uses.

It listens on 127.0.0.1 only, serves one page with no outside resources, and changes nothing by itself: a person
approves, rejects, resolves and publishes, each through the code path the command line uses, so the approval gate
is the same one. Runs are started from the command line, never from here.
"""
from __future__ import annotations

import json
import re
import secrets
import sqlite3
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import db, queue_ops, validate
from .ingest import clean_value
from .pack import ConfigError, load_pack
from .pipeline import OutboxError, blocking_alert

PAGE = Path(__file__).with_name("ui.html")
MAX_BODY = 64_000


def page(mode: str, nonce: str, token: str) -> str:
    """The one page. 'local' talks to 'bot ui' on this computer; 'hosted' carries its memory in the browser (see web.py)."""
    return PAGE.read_text(encoding="utf-8").replace("__NONCE__", nonce).replace("__TOKEN__", token).replace("__MODE__", mode)


PHOTO_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,40}\.jpg")


def photo(pack, name: str) -> bytes | None:
    """A sample photo for the previews, from the pack's own `photos` folder (one file per item id). The feed gives only
    a photo count, so these are stand-ins and the page says so. Nothing is ever loaded from another site."""
    if not PHOTO_NAME.fullmatch(name):
        return None
    path = pack.path / "photos" / name
    try:
        return path.read_bytes() if path.is_file() and path.stat().st_size <= 600_000 else None
    except OSError:
        return None


def item_card(pack, row) -> dict:
    """What the previews show about one item, straight from the feed row the bot stored: nothing here is model text."""
    feed, data = pack["feed"], db.loads(row["data"], {})
    price = str(row["price"] or "")
    facts = []
    for field, label in (feed.get("detail_labels") or {}).items():
        value = str(data.get(field) or "").strip()
        if value:
            facts.append(f"{int(value):,} {label}" if value.isdigit() else f"{value} {label}")
    has_photo = bool(PHOTO_NAME.fullmatch(f"{row['item_id']}.jpg")) and (pack.path / "photos" / f"{row['item_id']}.jpg").is_file()
    return {"title": " ".join(str(data.get(f, "")) for f in feed["title_fields"]).strip(),
            "price": validate.shown(pack, int(price)) if price.isdigit() else pack["advertise"]["poa_text"] if price else "",
            "photos": str(data.get(feed.get("photos") or "", "") or ""), "facts": facts, "status": row["status"] or "",
            "photo": f"/photos/{row['item_id']}.jpg" if has_photo else ""}


def state(con, pack, out_dir: Path, by: str) -> dict:
    """Everything the page shows, as plain data. Text from the feed, the model or a buyer stays text: the page never
    renders it as markup."""
    cards = {r["item_id"]: item_card(pack, r) for r in con.execute("SELECT item_id, data, price, status FROM items")}
    titles = {item_id: card["title"] for item_id, card in cards.items()}
    queue = []
    for row in con.execute("SELECT * FROM queue ORDER BY id DESC LIMIT 600"):
        payload, ids = db.loads(row["payload"], {}), db.loads(row["item_ids"], [])
        entry = {"id": row["id"], "run": row["run_id"], "kind": row["kind"], "channel": row["channel"], "recipient": row["recipient"],
                 "items": [{"id": i, **cards.get(i, {"title": ""})} for i in ids], "reason": row["reason"], "flags": db.loads(row["flags"], []),
                 "status": row["status"], "note": row["note"] or "", "by": row["decided_by"] or "", "at": row["decided_at"] or ""}
        if row["kind"] == "ad":
            limits = (pack["channels"].get(row["channel"]) or {}).get("fields", {})
            entry["label"] = (pack["channels"].get(row["channel"]) or {}).get("label", row["channel"])
            entry["fields"] = [{"name": k, "text": str(v), "limit": limits.get(k)} for k, v in (payload.get("fields") or {}).items()]
        elif row["kind"] == "email":
            entry["name"] = payload.get("name", "")
            entry["locked"] = queue_ops.email_tail(pack, str(payload.get("body", "")))  # written by code; the desk edits what stands before it
            opening = len(str(payload.get("body", ""))) - len(entry["locked"])
            entry["opening_limit"] = max(min(400, pack["email"]["body_max"] - len(entry["locked"])), opening)
            entry["fields"] = [{"name": "subject", "text": str(payload.get("subject", "")), "limit": pack["email"]["subject_max"]},
                               {"name": "body", "text": str(payload.get("body", "")), "limit": pack["email"]["body_max"]}]
        else:
            entry["fields"] = [{"name": "take down", "text": ", ".join(payload.get("channels") or []), "limit": None}]
        queue.append(entry)
    handoffs = [dict(r) for r in con.execute(
        "SELECT id, run_id, kind, ref, channel, received_at, message, category, summary, owner, status, message_from FROM handoffs ORDER BY id DESC LIMIT 300")]
    for h in handoffs:
        h["title"] = titles.get(h["ref"] or "", "")
        h["photo"] = cards.get(h["ref"] or "", {}).get("photo", "")
    runs = []
    for row in con.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 60"):
        usage = db.loads(row["usage"], {}) or {}
        runs.append({"id": row["id"], "date": row["run_date"], "status": row["status"], "counts": db.loads(row["counts"], {}) or {},
                     "calls": (usage.get("total") or {}).get("calls", 0), "cost": row["cost_usd"] or 0,
                     "roles": usage.get("by_role") or {},
                     "decisions": [{"subject": d["subject"], "action": d["action"], "reason": d["reason"]}
                                   for d in con.execute("SELECT subject, action, reason FROM decisions WHERE run_id=? ORDER BY id", (row["id"],))]})
    count = lambda sql: con.execute(sql).fetchone()[0]
    return {
        "business": pack["business"]["name"], "handle": re.sub(r"[^a-z0-9]", "", pack["business"]["name"].lower()), "owner": pack.owner, "noun": pack.noun, "by": by, "footer": pack.footer,
        "blocked": blocking_alert(con, out_dir),
        "counts": {"pending": count("SELECT COUNT(*) FROM queue WHERE status='pending'"),
                   "approved": count("SELECT COUNT(*) FROM queue WHERE status='approved'"),
                   "published": count("SELECT COUNT(*) FROM queue WHERE status='published'"),
                   "live": count("SELECT COUNT(*) FROM ads WHERE status='live'"),
                   "handoffs": count("SELECT COUNT(*) FROM handoffs WHERE status='open'"),
                   "optouts": count("SELECT COUNT(*) FROM suppression")},
        "queue": queue, "handoffs": handoffs, "runs": runs,
    }


def act(con, pack, out_dir: Path, by: str, action: str, body: dict) -> dict:
    """One change asked for by the person at the desk. Returns {'ok': bool, 'message': str}."""
    if action == "decide":
        verdict = {"approve": "approved", "reject": "rejected"}.get(body.get("decision"))
        ids = body.get("ids")
        if not verdict or not isinstance(ids, list) or not ids or len(ids) > 500 or not all(isinstance(i, int) and not isinstance(i, bool) and 0 < i < 2**53 for i in ids):
            return {"ok": False, "message": "nothing to decide"}
        held = []
        if verdict == "approved" and not body.get("include_flagged"):  # a flagged draft is approved one at a time, on purpose
            plain = set(queue_ops.pending_ids(con, include_flagged=False))
            held = [i for i in ids if i not in plain and con.execute("SELECT 1 FROM queue WHERE id=? AND status='pending'", (i,)).fetchone()]
            ids = [i for i in ids if i not in held]
        changed, skipped = queue_ops.decide(con, ids, verdict, by, clean_value(str(body.get("note") or ""))[:300]) if ids else (0, [])
        message = f"{changed} item(s) {verdict} by {by}."
        if held:
            message += f" {len(held)} flagged draft(s) left pending: read them and approve each one."
        if skipped:
            message += f" {len(skipped)} were no longer pending."
        return {"ok": True, "message": message}
    if action == "edit":
        queue_id, fields = body.get("id"), body.get("fields")
        if not isinstance(queue_id, int) or isinstance(queue_id, bool) or not 0 < queue_id < 2**53 or not isinstance(fields, dict) or len(fields) > 12:
            return {"ok": False, "message": "nothing to edit"}
        try:
            new_id = queue_ops.edit(con, pack, queue_id, by, fields)
        except queue_ops.EditRefused as exc:
            return {"ok": False, "message": f"Not saved: {exc}."}
        except sqlite3.OperationalError:
            return {"ok": False, "message": "Not saved: a run or a publish is using the memory file; try again when it has finished."}
        return {"ok": True, "message": "Saved. The edited draft still needs approval.", "id": new_id}
    if action == "publish":
        try:
            result = queue_ops.publish(con, pack, out_dir)
        except queue_ops.PublishBlocked as exc:
            return {"ok": False, "message": f"Not published: the last run stopped with an alert, so approvals may be out of date ({exc}). Fix the cause and run again."}
        except OutboxError as exc:
            return {"ok": False, "message": f"Outbox problem: {exc}"}
        except sqlite3.OperationalError:
            return {"ok": False, "message": "A run or another publish is using the memory file; try again when it has finished."}
        except OSError as exc:
            return {"ok": False, "message": f"The outbox file could not be written ({exc}). Memory is up to date; publish again once the folder is writable."}
        message = f"{result['published']} approved item(s) published to the outbox file. Nothing was sent anywhere."
        if result["withdrawn"]:
            message += f" {len(result['withdrawn'])} withdrawn instead: " + "; ".join(f"#{i} {why}" for i, why in result["withdrawn"][:3])
        if result["waiting"]:
            message += f" {len(result['waiting'])} email(s) kept back until their ads are decided."
        return {"ok": True, "message": message}
    if action == "resolve":
        handoff_id = body.get("id")
        if not isinstance(handoff_id, int) or isinstance(handoff_id, bool):
            return {"ok": False, "message": "no hand-off given"}
        return {"ok": True, "message": queue_ops.resolve(con, handoff_id, by, unsubscribe=bool(body.get("unsubscribe")))}
    return {"ok": False, "message": "unknown action"}


def make_handler(pack_dir: Path, db_path: Path, out_dir: Path, by: str, port: int, token: str):
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        server_version = "stockbot-ui"

        def log_message(self, *args):  # quiet: the desk prints nothing per request
            pass

        def send(self, code: int, body: bytes, kind: str, nonce: str = "") -> None:
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy",
                             f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; img-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def reply(self, code: int, data: dict) -> None:
            self.send(code, json.dumps(data).encode(), "application/json; charset=utf-8")

        def allowed(self, needs_token: bool) -> bool:
            if self.headers.get("Host") not in hosts:  # a page on another site pointing its own name at this port
                self.reply(403, {"ok": False, "message": "wrong host"})
                return False
            origin = self.headers.get("Origin")
            if origin and origin not in {f"http://{h}" for h in hosts}:
                self.reply(403, {"ok": False, "message": "wrong origin"})
                return False
            if needs_token and not secrets.compare_digest(self.headers.get("X-Desk-Token", ""), token):
                self.reply(403, {"ok": False, "message": "open the page again from the address the command printed"})
                return False
            return True

        def open(self):
            pack = load_pack(pack_dir)
            if not db_path.exists():
                raise LookupError("there is no memory file yet: run the bot once first (bot run --date ... --data ...)")
            return db.connect(db_path), pack

        def do_GET(self):
            if self.path == "/":
                if not self.allowed(False):
                    return
                nonce = secrets.token_urlsafe(16)
                self.send(200, page("local", nonce, token).encode(), "text/html; charset=utf-8", nonce)
            elif self.path.startswith("/photos/"):  # sample photos from the pack folder; same checks on the Host as the page
                if not self.allowed(False):
                    return
                try:
                    body = photo(load_pack(pack_dir), self.path.removeprefix("/photos/"))
                except ConfigError:
                    body = None
                if body is None:
                    self.reply(404, {"ok": False, "message": "not found"})
                else:
                    self.send(200, body, "image/jpeg")
            elif self.path == "/api/state":
                if not self.allowed(True):
                    return
                try:
                    con, pack = self.open()
                    self.reply(200, {"ok": True, "state": state(con, pack, out_dir, by)})
                except (LookupError, ConfigError, sqlite3.Error, db.GuardError) as exc:
                    self.reply(200, {"ok": False, "message": str(exc)})
            else:
                self.reply(404, {"ok": False, "message": "not found"})

        def do_POST(self):
            if not self.allowed(True):
                return
            action = self.path.removeprefix("/api/")
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if not 0 < length <= MAX_BODY or "application/json" not in (self.headers.get("Content-Type") or ""):
                    raise ValueError
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError
            except (ValueError, UnicodeDecodeError):
                self.reply(400, {"ok": False, "message": "bad request"})
                return
            try:
                con, pack = self.open()
                self.reply(200, act(con, pack, out_dir, by, action, body))
            except (LookupError, ConfigError, sqlite3.Error, db.GuardError, ValueError) as exc:
                self.reply(200, {"ok": False, "message": str(exc)})

    return Handler


def serve(pack_dir: Path, db_path: Path, out_dir: Path, by: str, port: int = 8765, open_browser: bool = False) -> int:
    token = secrets.token_urlsafe(24)
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(pack_dir, db_path, out_dir, by, port, token))
    except OSError as exc:
        print(f"ALERT [ui] port {port} cannot be used ({exc}); pass another with --port", file=sys.stderr)
        return 3
    url = f"http://127.0.0.1:{port}/"
    print(f"Approval desk for {by}: {url}  (this computer only; Ctrl+C to stop)")
    if open_browser:
        import webbrowser
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
    return 0
