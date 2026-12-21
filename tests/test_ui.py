"""The local approval desk: same approval gate as the command line, this computer only, data never rendered as markup."""
import json
import re
import socket
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from stockbot import db, queue_ops, ui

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


def _ad(desk, title, channel="marketplace"):
    return next(q for q in desk.state()["queue"] if q["kind"] == "ad" and q["status"] == "pending" and q["channel"] == channel and title in q["items"][0]["title"])


def _try(desk, draft, **fields):
    return desk.post("edit", {"id": draft["id"], "fields": fields})


def test_an_edited_ad_cannot_say_what_a_model_draft_could_not(desk):
    """The desk is held to the pipeline's checks: the feed's price, no number the data does not hold, the dealer line last."""
    mazda = _ad(desk, "CX-3")
    text = next(f["text"] for f in mazda["fields"] if f["name"] == "description")
    footer = desk.state()["footer"]
    body = text.replace(footer, "").strip()
    for why, bad in {
        "price without the dollar sign": text.replace("$16,880", "Now 9990"),
        "price removed": text.replace("$16,880.", ""),
        "another year and odometer": text.replace("114,888", "14,888"),
        "spaced-out banned word": body + " G u a r a n t e e d. " + footer,
        "text after the dealer line": f"{body}\n\n{footer}\n\nUrgent, must go.",
        "second copy of the dealer line": f"{body} {footer.lower()}.\n\n{footer}",
        "nothing but the dealer line": footer,
        "longer than a field can hold": "x" * 2500,
    }.items():
        refused = _try(desk, mazda, description=bad)
        assert not refused["ok"] and "Not saved" in refused["message"], why
    poa = _ad(desk, "Silverado")
    poa_text = next(f["text"] for f in poa["fields"] if f["name"] == "description")
    assert not _try(desk, poa, description=poa_text.replace("Enquire for price", "59,990 ono"))["ok"]
    assert not _try(desk, poa, description=poa_text.replace("Enquire for price", "Good value"))["ok"]
    drop = _ad(desk, "ASX")
    drop_text = next(f["text"] for f in drop["fields"] if f["name"] == "description")
    assert "$15,980" in drop_text
    assert not _try(desk, drop, description=drop_text.replace("$15,980", "$16,480"))["ok"]  # only the old price left
    assert desk.state()["counts"]["pending"] == 21  # nothing above was saved


def test_wording_code_cannot_check_is_saved_with_a_flag(desk):
    mg = _ad(desk, "ZST")
    text = next(f["text"] for f in mg["fields"] if f["name"] == "description")
    footer = desk.state()["footer"]
    saved = _try(desk, mg, description=text.replace(footer, "").strip() + " Lady driven, new tyres.\n\n" + footer)
    assert saved["ok"], saved
    new = {q["id"]: q for q in desk.state()["queue"]}[saved["id"]]
    assert "unverified_wording" in new["flags"]
    assert len(new["fields"][-1]["text"]) == len(text) + len(" Lady driven, new tyres.")
    desk.post("decide", {"ids": [saved["id"]], "decision": "approve"})  # a bulk approval leaves a flagged draft where it is
    assert {q["id"]: q for q in desk.state()["queue"]}[saved["id"]]["status"] == "pending"
    edits = [d for d in desk.state()["runs"][0]["decisions"] if d["action"] == "edit"]
    assert edits and "Shane" in edits[0]["reason"] and f"#{saved['id']}" in edits[0]["reason"]


def test_in_an_email_only_the_subject_and_opening_can_change(desk):
    mail = next(q for q in desk.state()["queue"] if q["kind"] == "email" and q["status"] == "pending" and not q["flags"] and len(q["items"]) == 2)
    subject, body = (f["text"] for f in mail["fields"])
    tail = mail["locked"]
    assert tail and body.endswith(tail) and "Unsubscribe" in tail and "$16,880" in tail and desk.state()["footer"] in tail
    opening = body[:-len(tail)]
    for why, bad in {
        "prices swapped": body.replace("$16,880", "$1").replace("$19,980", "$16,880").replace("$1.", "$19,980."),
        "a price without the dollar sign": body.replace("$16,880", "9,990"),
        "another car in the list": body.replace("Mazda CX-3", "Toyota LandCruiser"),
        "unsubscribe line removed": opening + tail.replace("Reply Unsubscribe", "Reply"),
        "pitch after the closing lines": body + "\nBuy now.",
        "finance and a phone number in the opening": "Hi Amy,\n\nNever been in an accident, guaranteed. 99 per week on finance. Ring 0412 345 678:" + tail,
        "a list line in the opening": "Hi Amy,\n\n- 2024 Toyota LandCruiser: $9,990." + tail,
        "empty opening": tail.lstrip(),
    }.items():
        refused = _try(desk, mail, body=bad)
        assert not refused["ok"] and "Not saved" in refused["message"], why
    assert not _try(desk, mail, subject="")["ok"]
    saved = _try(desk, mail, subject="Two small SUVs for you", body="Hi Amy,\n\nTwo cars that fit what you asked for have just come in:" + tail)
    assert saved["ok"], saved
    new = {q["id"]: q for q in desk.state()["queue"]}[saved["id"]]
    assert new["fields"][1]["text"].endswith(tail) and new["locked"] == tail and new["recipient"] == mail["recipient"]


def test_rejecting_every_draft_of_a_car_still_counts_after_one_was_edited(bot):
    bot.run("2026-12-21", "day1")
    one, two, three = (r["id"] for r in bot.rows("SELECT id FROM queue WHERE kind='ad' AND item_ids=? ORDER BY id", '["10628"]'))
    payload = db.loads(bot.rows("SELECT payload FROM queue WHERE id=?", one)[0]["payload"], {})
    fields = dict(payload["fields"])
    fields["title"] = fields["title"] + " in stock"
    new = queue_ops.edit(bot.con, bot.pack, one, "Shane", fields)
    queue_ops.decide(bot.con, [new, two, three], "rejected", "Shane", "not this week")
    bot.run("2026-12-22", "day1")
    assert not bot.rows("SELECT id FROM queue WHERE kind='ad' AND item_ids=? AND run_id=2", '["10628"]')
    assert any("rejected by Shane" in reason for _, reason in bot.decisions("10628"))


def test_an_edit_cannot_reuse_a_number_or_reword_a_price(desk):
    """A number stays the thing it was: the 3 of "CX-3" is not 3 km, "$16,480" is not "$16480", and letters split by signs are still the word."""
    mazda = _ad(desk, "CX-3")
    text = next(f["text"] for f in mazda["fields"] if f["name"] == "description")
    footer = desk.state()["footer"]
    body = text.replace(footer, "").strip()
    for why, bad in {
        "model number as km": f"{body} Just 3 km on the clock.\n\n{footer}",
        "year as a price": f"{body} Yours for 2017.\n\n{footer}",
        "price with cents": text.replace("$16,880", "$16,880.99"),
        "small invented number": f"{body} Only 50 km.\n\n{footer}",
        "price in words": f"{body} Or fifteen thou.\n\n{footer}",
        "free": f"{body} Rego is free.\n\n{footer}",
        "letters split by signs": f"{body} G+u+a+r+a+n+t+e+e+d, n/o a/c/c/i/d/e/n/t/s.\n\n{footer}",
        "dealer line glued to the text": f"{body}{footer}",
    }.items():
        refused = _try(desk, mazda, description=bad)
        assert not refused["ok"] and "Not saved" in refused["message"], why
    drop = _ad(desk, "ASX")
    drop_text = next(f["text"] for f in drop["fields"] if f["name"] == "description")
    assert "$16,480" in drop_text
    for why, bad in {"old price as the price": drop_text.replace("$15,980", "$16480").replace("$16,480", "$15,980", 1),
                     "old price without was": drop_text.replace("was $16,480", "now from $16,480"),
                     "old price respaced": drop_text.replace("$16,480", "$ 16,480")}.items():
        assert not _try(desk, drop, description=bad)["ok"], why
    silverado = _ad(desk, "Silverado")
    s_text = next(f["text"] for f in silverado["fields"] if f["name"] == "description")
    assert not _try(desk, silverado, description=s_text.replace("Enquire for price", "1500 km. Enquire for price"))["ok"]
    assert desk.state()["counts"]["pending"] == 21


def test_an_email_opening_keeps_its_greeting_and_cannot_imitate_the_list(desk):
    mail = next(q for q in desk.state()["queue"] if q["kind"] == "email" and q["status"] == "pending" and not q["flags"] and len(q["items"]) == 2)
    body, tail = mail["fields"][1]["text"], mail["locked"]
    greeting = body.split("\n")[0]
    assert mail["opening_limit"] >= len(body) - len(tail)
    for why, opening in {
        "another person": "Hi Will,\n\nNew in stock:",
        "no greeting": "New in stock:",
        "list line with a middle dot": f"{greeting}\n\n· 2017 Mazda CX-3 Maxx DK: Enquire.",
        "list line with a dash": f"{greeting}\n\n– 2017 Mazda CX-3 Maxx DK: Enquire.",
        "list pushed out of view": f"{greeting}\n\nNew in stock." + "\n ." * 30,
        "model number as km": f"{greeting}\n\nThe Mazda CX-3 has 3 km on the clock.",
        "price in words": f"{greeting}\n\nThe Mazda is fifteen thou.",
    }.items():
        refused = _try(desk, mail, body=opening + tail)
        assert not refused["ok"] and "Not saved" in refused["message"], why
    assert _try(desk, mail, body=f"{greeting}\n\nGood news, these have just come in:" + tail)["ok"]


def test_ids_out_of_range_are_refused_not_crashed(desk):
    assert not desk.post("edit", {"id": 10**30, "fields": {"title": "x"}})["ok"]
    assert not desk.post("decide", {"ids": [10**30], "decision": "approve"})["ok"]
    assert not desk.post("decide", {"ids": [0], "decision": "approve"})["ok"]


def test_ordinary_edits_are_saved(desk):
    """The rules stop invented figures and claims, not a person fixing the copy."""
    footer = desk.state()["footer"]
    mazda = _ad(desk, "CX-3")
    text = next(f["text"] for f in mazda["fields"] if f["name"] == "description")
    body = text.replace(footer, "").strip()
    saved = _try(desk, mazda, title="2017 Mazda CX-3", description=f"{body} Come and see this CX-3.\n\n{footer}")
    assert saved["ok"] and not {q["id"]: q for q in desk.state()["queue"]}[saved["id"]]["flags"], saved
    meta = _ad(desk, "ZST", "meta_ad")
    primary = next(f for f in meta["fields"] if footer in f["text"])
    assert _try(desk, meta, **{primary["name"]: primary["text"].replace(footer, "").strip() + " Call in and see it. " + footer})["ok"]
    drop = _ad(desk, "ASX")
    drop_text = next(f["text"] for f in drop["fields"] if f["name"] == "description")
    assert _try(desk, drop, description=drop_text.replace("Tidy", "Very tidy") if "Tidy" in drop_text else drop_text.replace(footer, "Call in and see it.\n\n" + footer))["ok"]
    mail = next(q for q in desk.state()["queue"] if q["kind"] == "email" and q["status"] == "pending" and not q["flags"] and len(q["items"]) == 2)
    body, tail = mail["fields"][1]["text"], mail["locked"]
    assert _try(desk, mail, body=body[:-len(tail)] + " Have a look." + tail)["ok"]  # the model's own opening, one sentence longer


def test_an_edit_cannot_turn_a_price_drop_around_or_dress_the_price(desk):
    footer = desk.state()["footer"]
    drop = _ad(desk, "ASX")
    text = next(f["text"] for f in drop["fields"] if f["name"] == "description")
    body = text.replace(footer, "").strip()
    for why, bad in {"drop turned around": text.replace("$15,980", "$1").replace("$16,480", "$15,980").replace("$1", "$16,480"),
                     "old price as from": f"2019 Mitsubishi ASX ES XD. 107,849 km. Now from $16,480, $15,980 previously.\n\n{footer}",
                     "dealer line on the same line": f"{body} {footer}",
                     "letters one per line": body + " " + "\n".join("Guaranteed") + f".\n\n{footer}"}.items():
        assert not _try(desk, drop, description=bad)["ok"], why
    mazda = _ad(desk, "CX-3")
    m_text = next(f["text"] for f in mazda["fields"] if f["name"] == "description")
    for extra in ("$16,880 plus delivery", "$16,880 each", "from $16,880"):
        assert not _try(desk, mazda, description=m_text.replace("$16,880", extra))["ok"], extra
    mail = next(q for q in desk.state()["queue"] if q["kind"] == "email" and q["status"] == "pending" and not q["flags"] and len(q["items"]) == 2)
    tail, greeting = mail["locked"], mail["fields"][1]["text"].split("\n")[0]
    for opening in (f"{greeting}\n\n2017 Mazda CX-3 Maxx DK: finance and warranty available.", f"{greeting}\n\no 2017 Mazda CX-3 Maxx DK is here.", f"{greeting}\n\nMazda CX-3: ask us now."):
        assert not _try(desk, mail, body=opening + tail)["ok"], opening


def test_fourth_round_edit_rules(desk):
    footer = desk.state()["footer"]
    insta = _ad(desk, "ASX", "instagram")
    caption = next(f["text"] for f in insta["fields"] if footer in f["text"])
    head = caption.split(footer)[0]
    for tags in ("#now16480 #was15980", "#16480", "#15980each"):
        assert not _try(desk, insta, caption=f"{head}{footer}\n\n{tags}")["ok"], tags
    mazda = _ad(desk, "CX-3")
    text = next(f["text"] for f in mazda["fields"] if f["name"] == "description")
    assert not _try(desk, mazda, description=text.replace("$16,880.", "$16,880\neach."))["ok"]
    assert _try(desk, mazda, title="2017 CX-3 Maxx")["ok"]
    drop = _ad(desk, "ASX")
    d = next(f["text"] for f in drop["fields"] if f["name"] == "description")
    body = d.replace(footer, "").strip()
    start = body.split("$")[0].rsplit(".", 1)[0] if "." in body.split("$")[0] else "2019 Mitsubishi ASX ES XD"
    assert _try(desk, drop, description=f"{start}. Now $15,980, was $16,480.\n\n{footer}")["ok"]
    silverado = _ad(desk, "Silverado")
    s = next(f["text"] for f in silverado["fields"] if f["name"] == "description")
    assert _try(desk, silverado, description=s.replace(footer, "This Silverado 1500 is ready to view.\n\n" + footer))["ok"]
    s2 = next(f["text"] for f in _ad(desk, "Silverado")["fields"] if f["name"] == "description")
    assert not _try(desk, _ad(desk, "Silverado"), description=s2.replace(footer, "Yours for 1500 today.\n\n" + footer))["ok"]


def test_previews_get_feed_facts_and_photos_only_from_the_pack_folder(bot, tmp_path):
    bot.run("2026-12-21", "day1")
    desk = Desk(bot)
    car = next(q for q in desk.state()["queue"] if q["kind"] == "ad" and q["items"][0]["id"] == "10628")["items"][0]
    assert car["price"] == "$16,880" and car["photos"] == "18" and car["facts"] == ["114,888 km"] and car["photo"] == ""  # no file, no picture
    poa = next(q for q in desk.state()["queue"] if q["kind"] == "ad" and q["items"][0]["id"] == "PROMO5")["items"][0]
    assert poa["price"] == "Enquire for price"
    (bot.pack_dir / "photos").mkdir(exist_ok=True)
    (bot.pack_dir / "photos" / "10628.jpg").write_bytes(b"sample-bytes")
    (bot.pack_dir / "secret.jpg").write_bytes(b"not for the page")
    car = next(q for q in desk.state()["queue"] if q["kind"] == "ad" and q["items"][0]["id"] == "10628")["items"][0]
    assert car["photo"] == "/photos/10628.jpg"
    status, _, headers = desk.ask("/photos/10628.jpg", token=None)
    assert status == 200 and headers["Content-Type"] == "image/jpeg" and headers["X-Content-Type-Options"] == "nosniff"
    for name in ("../secret.jpg", "..%2Fsecret.jpg", "10628.jpg/../../secret.jpg", "rules.yaml", "nothere.jpg", ".jpg", "a" * 80 + ".jpg"):
        assert desk.ask("/photos/" + name, token=None)[0] == 404, name
    assert desk.ask("/photos/10628.jpg", token=None, headers={"Host": "evil.example"})[0] == 403
    page = desk.ask("/", token=None)
    assert "img-src 'self'" in page[2]["Content-Security-Policy"] and "http" not in re.findall(r'src="([^"]*)"', page[1]).__repr__()
