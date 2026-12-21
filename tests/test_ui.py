"""The local approval desk: same approval gate as the command line, this computer only, data never rendered as markup."""
import json
import re
import socket
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from stockbot import ui

TOKEN = "test-token"


class Desk:
    def __init__(self, bot):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), ui.make_handler(bot.pack_dir, bot.db_path, bot.out, "Shane", self.port, TOKEN))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def ask(self, path, body=None, token=TOKEN, headers=None, kind="application/json"):
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=None if body is None else json.dumps(body).encode())
        if token:
            request.add_header("X-Desk-Token", token)
        if body is not None:
            request.add_header("Content-Type", kind)
        for k, v in (headers or {}).items():
            request.add_header(k, v)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, response.read().decode(), dict(response.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode(), dict(exc.headers)

    def state(self):
        return json.loads(self.ask("/api/state")[1])["state"]

    def post(self, action, body, **kw):
        return json.loads(self.ask(f"/api/{action}", body, **kw)[1])


@pytest.fixture
def desk(bot):
    bot.day1()
    d = Desk(bot)
    yield d
    d.server.shutdown()
    d.server.server_close()


def test_page_loads_nothing_from_outside_and_is_locked_down(desk):
    status, page, headers = desk.ask("/", token=None)
    assert status == 200 and "__NONCE__" not in page and "__TOKEN__" not in page
    assert not re.search(r"""(src|href)\s*=\s*["']?(https?:)?//""", page) and "@import" not in page
    assert "innerHTML" not in page and "insertAdjacentHTML" not in page and "document.write" not in page
    policy = headers["Content-Security-Policy"]
    assert "default-src 'none'" in policy and "unsafe-inline" not in policy and "frame-ancestors 'none'" in policy


def test_state_shows_queue_reasons_handoffs_and_decisions(desk):
    s = desk.state()
    assert s["counts"]["pending"] == 21 and s["counts"]["handoffs"] == 3 and s["by"] == "Shane"
    assert all(q["reason"] for q in s["queue"]) and len(s["runs"][0]["decisions"]) > 10
    ads = [q for q in s["queue"] if q["kind"] == "ad"]
    assert any({f["name"]: f["limit"] for f in q["fields"]} == {"primary_text": 125, "headline": 40} for q in ads)
    assert all(q["label"] and q["items"][0]["title"] for q in ads)


def test_requests_without_the_token_or_from_elsewhere_change_nothing(desk, bot):
    ids = [q["id"] for q in desk.state()["queue"]]
    assert desk.ask("/api/state", token=None)[0] == 403
    assert desk.ask("/api/decide", {"ids": ids, "decision": "approve"}, token="guess")[0] == 403
    assert desk.ask("/api/decide", {"ids": ids, "decision": "approve"}, headers={"Origin": "http://evil.example"})[0] == 403
    assert desk.ask("/api/decide", {"ids": ids, "decision": "approve"}, headers={"Host": "evil.example"})[0] == 403
    assert desk.ask("/api/decide", {"ids": ids, "decision": "approve"}, kind="text/plain")[0] == 400
    assert desk.ask("/nothing")[0] == 404
    assert bot.rows("SELECT COUNT(*) c FROM queue WHERE status<>'pending'")[0]["c"] == 0


def test_bulk_approve_leaves_flagged_drafts_for_a_single_decision(desk, bot):
    s = desk.state()
    flagged = [q["id"] for q in s["queue"] if q["flags"]]
    assert flagged
    answer = desk.post("decide", {"ids": [q["id"] for q in s["queue"]], "decision": "approve"})
    assert answer["ok"] and f"{len(flagged)} flagged" in answer["message"]
    assert {r["id"] for r in bot.rows("SELECT id FROM queue WHERE status='pending'")} == set(flagged)
    assert desk.post("decide", {"ids": flagged[:1], "decision": "approve", "include_flagged": True})["ok"]
    row = bot.rows("SELECT status, decided_by FROM queue WHERE id=?", flagged[0])[0]
    assert (row["status"], row["decided_by"]) == ("approved", "Shane")


def test_nothing_reaches_the_outbox_without_an_approval(desk, bot):
    assert desk.post("publish", {"go": True})["ok"] and bot.outbox() == []
    first = desk.state()["queue"][-1]["id"]
    desk.post("decide", {"ids": [first], "decision": "approve", "include_flagged": True})
    answer = desk.post("publish", {"go": True})
    assert answer["ok"] and "Nothing was sent" in answer["message"]
    assert [r["queue_id"] for r in bot.outbox()] == [first]


def test_reject_keeps_the_note_and_bad_input_is_refused(desk, bot):
    first = desk.state()["queue"][0]["id"]
    assert desk.post("decide", {"ids": [first], "decision": "reject", "note": "wrong\ncar"})["ok"]
    row = bot.rows("SELECT status, note FROM queue WHERE id=?", first)[0]
    assert row["status"] == "rejected" and "\n" not in row["note"]
    for body in ({"ids": ["1"], "decision": "approve"}, {"ids": [], "decision": "approve"}, {"ids": [True], "decision": "approve"},
                 {"ids": [2], "decision": "publish"}, {"ids": list(range(600)), "decision": "approve"}):
        assert not desk.post("decide", body)["ok"]
    assert not desk.post("run", {"go": True})["ok"]


def test_resolve_closes_a_handoff_once(desk, bot):
    handoff = desk.state()["handoffs"][0]["id"]
    assert "resolved" in desk.post("resolve", {"id": handoff})["message"]
    assert bot.rows("SELECT status FROM handoffs WHERE id=?", handoff)[0]["status"].startswith("resolved by Shane")
    assert "not an open hand-off" in desk.post("resolve", {"id": handoff})["message"]


def test_markup_in_the_feed_arrives_as_plain_text(bot):
    feed = bot.data / "day1" / "stock_feed.csv"
    feed.write_text(feed.read_text().replace("Tidy, two keys.", "Tidy <img src=x onerror=alert(1)> two keys."))
    bot.day1()
    d = Desk(bot)
    try:
        status, body, headers = d.ask("/api/state")
        assert headers["Content-Type"].startswith("application/json") and headers["X-Content-Type-Options"] == "nosniff"
        assert json.loads(body)["ok"]
    finally:
        d.server.shutdown()
        d.server.server_close()


def test_before_the_first_run_the_desk_says_so(bot):
    d = Desk(bot)
    try:
        answer = json.loads(d.ask("/api/state")[1])
        assert not answer["ok"] and "run the bot once first" in answer["message"] and not bot.db_path.exists()
    finally:
        d.server.shutdown()
        d.server.server_close()


def test_edit_replaces_a_pending_draft_and_keeps_the_rules(desk):
    ad = next(q for q in desk.state()["queue"] if q["kind"] == "ad" and q["status"] == "pending" and not q["flags"])
    text = {f["name"]: f["text"] for f in ad["fields"]}
    long_field = max(text, key=lambda k: len(text[k]))
    ok = desk.post("edit", {"id": ad["id"], "fields": {long_field: "Call in and see it. " + text[long_field]}})
    assert ok["ok"], ok
    queue = {q["id"]: q for q in desk.state()["queue"]}
    assert queue[ad["id"]]["status"] == "withdrawn" and queue[ok["id"]]["status"] == "pending"
    assert "edited by Shane" in queue[ok["id"]]["reason"] and queue[ok["id"]]["by"] == ""  # an edit is not an approval
    new = {f["name"]: f["text"] for f in queue[ok["id"]]["fields"]}
    assert new[long_field].startswith("Call in and see it.")

    footer = desk.state()["footer"]
    for bad in (text[long_field].replace(footer, ""),            # the dealer line is not optional
                text[long_field] + " Now only $9,990.",          # a price comes from the feed
                "x" * 5000,                                       # channel limit
                text[long_field] + " Never been in an accident, guaranteed."):
        refused = desk.post("edit", {"id": ok["id"], "fields": {long_field: bad}})
        assert not refused["ok"] and "Not saved" in refused["message"], bad[:40]
    assert {q["id"]: q for q in desk.state()["queue"]}[ok["id"]]["status"] == "pending"
    assert not desk.post("edit", {"id": ad["id"], "fields": {long_field: "anything"}})["ok"]  # the withdrawn original stays as it was
