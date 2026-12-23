"""Hosted demo of the approval desk, for a serverless host with no disk of its own (Vercel).

Same pipeline, same approval functions, same page as 'bot ui'. The one difference is where memory lives: a serverless
function keeps no files between requests, so the memory file and the output folder travel with the visitor's browser
as one packed blob, signed by the server (HMAC) so it cannot be edited on the way. Each visitor gets a separate demo.

When the host sets DEMO_ACCESS_CODE the page asks for that password before anything else, and every request must
carry it, so a public link cannot spend the API key. Runs use the offline stand-in unless the visitor asks for real Claude.
Nothing is sent or published anywhere: 'publish' writes the outbox file inside that same blob.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
import traceback
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import db, ui
from .ingest import clean_value
from .pack import ROOT, ConfigError, load_config, load_pack
from .pipeline import execute

MAX_BODY = 4_000_000          # the host refuses bodies over 4.5 MB
MAX_STATE = 2_500_000         # packed memory of one demo; far above what the sample data produces
MAX_REAL_RUNS = 6             # runs with real Claude calls per demo state
BY = "Demo visitor"
RUNS = {"day1": ("2026-12-21", "day1", False), "day2": ("2026-12-22", "day2", False), "day2_no_feed": ("2026-12-22", "day2", True)}
NAME_OK = re.compile(r"(bot\.db|meta\.json|out/[A-Za-z0-9._/-]{1,120})")
_LOCAL_SECRET = secrets.token_bytes(32)


class BadState(Exception):
    """The blob from the browser is not one this server signed."""


def _secret() -> bytes:
    value = os.environ.get("STATE_SECRET", "")
    if len(value) >= 16:
        return value.encode()
    if os.environ.get("VERCEL"):  # every instance must sign with the same key
        raise ConfigError("STATE_SECRET is not set on the host")
    return _LOCAL_SECRET  # a developer's own machine: good until the process stops


def pack_state(work: Path) -> str:
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(p for p in work.rglob("*") if p.is_file()):
            name = path.relative_to(work).as_posix()
            if NAME_OK.fullmatch(name) and ".." not in name:
                archive.write(path, name)
    data = raw.getvalue()
    if len(data) > MAX_STATE:
        raise BadState("this demo has grown too large; press Start over to begin again")
    sig = hmac.new(_secret(), data, hashlib.sha256).hexdigest()
    return f"v1.{base64.urlsafe_b64encode(data).decode()}.{sig}"


def unpack_state(blob: str, work: Path) -> None:
    try:
        version, body, sig = blob.split(".")
        data = base64.urlsafe_b64decode(body.encode())
    except (ValueError, TypeError):
        raise BadState("the saved demo could not be read; it was reset") from None
    if version != "v1" or len(data) > MAX_STATE or not hmac.compare_digest(hmac.new(_secret(), data, hashlib.sha256).hexdigest(), sig):
        raise BadState("the saved demo was not signed by this server (or the server key changed); it was reset")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:  # only reached for a blob this server packed itself
        for info in archive.infolist():
            if not NAME_OK.fullmatch(info.filename) or ".." in info.filename or info.file_size > MAX_STATE * 4:
                raise BadState("the saved demo holds a file it should not; it was reset")
            target = work / info.filename
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(info))


def _meta(work: Path) -> dict:
    try:
        return json.loads((work / "meta.json").read_text())
    except (OSError, ValueError):
        return {"real_runs": 0}


def locked(body: dict) -> bool:
    """True when the host set a password and this request does not carry it."""
    code = os.environ.get("DEMO_ACCESS_CODE", "")
    return bool(code) and not secrets.compare_digest(str(body.get("code") or "").encode(), code.encode())


def real_ready() -> bool:
    return bool(os.environ.get("DEMO_ACCESS_CODE")) and bool(os.environ.get("ANTHROPIC_API_KEY"))


def run(work: Path, pack, config: dict, body: dict) -> dict:
    choice = RUNS.get(body.get("day"))
    if not choice:
        return {"ok": False, "message": "unknown run"}
    run_date, folder, drop_feed = choice
    meta = _meta(work)
    if body.get("real"):
        if not real_ready():  # real runs only behind the password, which handle() has already checked
            return {"ok": False, "message": "Real Claude runs are not switched on for this demo yet. The offline stand-in works."}
        if meta["real_runs"] >= MAX_REAL_RUNS:
            return {"ok": False, "message": f"This demo has used its {MAX_REAL_RUNS} real runs. Press Start over to begin again."}
        from .llm import ClaudeLLM
        factory = lambda: ClaudeLLM(config)
    else:
        from .fake_llm import FakeLLM
        factory = FakeLLM
    data_dir = ROOT / "data" / folder
    scratch = None
    if drop_feed:  # the brief's third run: the same day with the stock feed file removed
        scratch = Path(tempfile.mkdtemp())
        shutil.copytree(data_dir, scratch / folder)
        data_dir = scratch / folder
        (data_dir / pack["files"]["feed"]).unlink(missing_ok=True)
    console = io.StringIO()
    try:
        with contextlib.redirect_stdout(console), contextlib.redirect_stderr(console):
            code = execute(run_date=run_date, data_dir=data_dir, pack=pack, config=config, llm_factory=factory,
                           db_path=work / "bot.db", out_dir=work / "out")
    finally:
        if scratch:
            shutil.rmtree(scratch, ignore_errors=True)
    if body.get("real"):
        meta["real_runs"] += 1
        (work / "meta.json").write_text(json.dumps(meta))
    text = console.getvalue().replace(str(work) + "/", "").replace(str(scratch) + "/" if scratch else "\0", "")
    engine = "real Claude" if body.get("real") else "the offline stand-in"
    message = (f"Run finished with {engine} (exit code 0)." if code == 0
               else f"Run stopped with an alert (exit code {code}). Nothing was drafted or published by it.")
    return {"ok": code == 0, "message": message, "console": text[-6000:], "exit_code": code}


def tidy(text):
    """A visitor never needs this server's scratch folders: 'stock_feed.csv is missing' says it without the path."""
    for base in {tempfile.gettempdir(), os.path.realpath(tempfile.gettempdir())}:
        text = re.sub(re.escape(base) + r"/[^/\s]+/", "", text or "")
    return text


def handle(body: dict) -> dict:
    """One request from the page: unpack the visitor's memory, do the one thing asked, pack it again."""
    action = body.get("action")
    if action not in ("state", "run", "decide", "edit", "publish", "resolve"):
        return {"ok": False, "message": "unknown action"}
    if locked(body):
        return {"ok": False, "locked": True, "message": "That password is not right." if body.get("code") else "This demo needs a password."}
    config = load_config()
    config["mcp_data"] = False  # a serverless function should not start child processes; the files are read directly
    pack = load_pack(ROOT / config["pack"])
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        db_path, out_dir = work / "bot.db", work / "out"
        blob = body.get("bundle")
        if blob:
            if not isinstance(blob, str):
                return {"ok": False, "message": "bad request"}
            try:
                unpack_state(blob, work)
            except (BadState, zipfile.BadZipFile) as exc:
                return {"ok": False, "message": str(exc), "drop_state": True, "state": None}
        if action == "state":
            result = {"ok": True}
        elif action == "run":
            result = run(work, pack, config, body)
        elif not db_path.exists():
            result = {"ok": False, "message": "Nothing to decide yet: run Day 1 first."}
        else:
            con = db.connect(db_path)
            try:
                if action == "decide" and "note" in body:
                    body["note"] = clean_value(str(body["note"]))[:200]
                result = ui.act(con, pack, out_dir, BY, action, body)
            finally:
                con.close()
        result["state"] = None
        if db_path.exists():
            con = db.connect(db_path)
            try:
                result["state"] = ui.state(con, pack, out_dir, BY)
                if result["state"]["blocked"]:
                    result["state"]["blocked"] = tidy(result["state"]["blocked"])
            finally:
                con.close()
        if any(p.is_file() for p in work.rglob("*")):
            result["bundle"] = pack_state(work)
        result["demo"] = {"real_ready": real_ready(), "real_runs_left": max(0, MAX_REAL_RUNS - _meta(work)["real_runs"]),
                          "business": pack["business"]["name"]}
        return result


class Handler(BaseHTTPRequestHandler):
    server_version = "stockbot-demo"

    def log_message(self, *args):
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

    def do_GET(self):
        if WATCH and self.path == "/__dev":
            self.reply(200, {"v": f"{STARTED}:{ui.PAGE.stat().st_mtime_ns}"})
            return
        wanted = re.search(r"[?&]photo=([^&]*)", self.path)  # on the host every request arrives at /api/index
        if wanted or self.path.startswith("/photos/"):
            name = urllib.parse.unquote(wanted.group(1)) if wanted else self.path.split("?")[0].removeprefix("/photos/")
            try:
                body = ui.photo(load_pack(ROOT / load_config()["pack"]), name)
            except ConfigError:
                body = None
            if body is None:
                self.reply(404, {"ok": False, "message": "not found"})
            else:
                self.send(200, body, "image/jpeg")
            return
        if self.path.split("?")[0] not in ("/", "/api/index"):
            self.reply(404, {"ok": False, "message": "not found"})
            return
        nonce = secrets.token_urlsafe(16)
        html = ui.page("hosted", nonce, "")
        if WATCH:  # local work only: the page reloads itself when ui.html changes or the server restarts
            html = html.replace("</body>", f'<script nonce="{nonce}">{RELOAD}</script></body>')
        self.send(200, html.encode(), "text/html; charset=utf-8", nonce)

    def do_POST(self):
        origin, host = self.headers.get("Origin"), self.headers.get("Host", "")
        if origin and origin.split("://", 1)[-1] != host:  # this page talks to its own server only
            self.reply(403, {"ok": False, "message": "wrong origin"})
            return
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
            self.reply(200, handle(body))
        except ConfigError as exc:
            self.reply(200, {"ok": False, "message": f"The demo is not set up: {exc}"})
        except Exception:  # the visitor gets one plain line; the detail goes to the host's log
            traceback.print_exc(file=sys.stderr)
            self.reply(200, {"ok": False, "message": "Something went wrong on the server. Nothing was changed."})


WATCH, STARTED = False, 0
RELOAD = ("let v=null;setInterval(async()=>{try{const d=await(await fetch('/__dev')).json();"
          "if(v&&d.v!==v&&!document.querySelector('textarea,.copy.editing,.acts input'))location.reload();v=v||d.v;}catch(e){}},700);")


def watch_code(args: list[str]) -> None:
    """Local work only: restart this server when a Python file of the package changes."""
    import os, threading, time
    files = list(Path(__file__).parent.glob("*.py"))
    seen = {f: f.stat().st_mtime_ns for f in files}

    def loop():
        while True:
            time.sleep(1)
            if any(f.exists() and f.stat().st_mtime_ns != seen[f] for f in files):
                os.execv(sys.executable, [sys.executable, "-m", "stockbot.web", *args])
    threading.Thread(target=loop, daemon=True).start()


def main() -> int:
    global WATCH, STARTED
    args = sys.argv[1:]
    if "--watch" in args:
        import time
        WATCH, STARTED = True, time.time_ns()
        watch_code(args)
    numbers = [a for a in args if a.isdigit()]
    port = int(numbers[0]) if numbers else 8770
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"Hosted demo, served locally: http://127.0.0.1:{port}/  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
