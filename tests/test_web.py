"""The hosted demo: memory travels with the browser, signed; with a password set, nothing works without it."""
import pytest

from stockbot import web


def go(blob="", **body):
    return web.handle({"bundle": blob, **body})


@pytest.fixture(autouse=True)
def no_real(monkeypatch):
    monkeypatch.delenv("DEMO_ACCESS_CODE", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("VERCEL", raising=False)


def test_three_runs_with_memory_carried_by_the_browser():
    start = go(action="state")
    assert start["ok"] and start["state"] is None and "bundle" not in start
    one = go(action="run", day="day1")
    assert one["ok"] and one["exit_code"] == 0 and one["state"]["counts"]["pending"] == 21 and "/tmp" not in one["console"] and "/var/" not in one["console"]
    ids = [q["id"] for q in one["state"]["queue"]]
    approved = go(one["bundle"], action="decide", ids=ids, decision="approve", include_flagged=True)
    published = go(approved["bundle"], action="publish")
    assert published["ok"] and published["state"]["counts"]["published"] == 21 and published["state"]["counts"]["live"] == 18
    two = go(published["bundle"], action="run", day="day2")
    assert two["ok"] and two["state"]["counts"]["optouts"] == 2 and two["state"]["counts"]["live"] == 15  # Amy opted out, the sold car is down
    assert [d for d in two["state"]["runs"][0]["decisions"] if d["subject"] == "10609" and d["action"] == "takedown"]
    three = go(two["bundle"], action="run", day="day2_no_feed")
    assert not three["ok"] and three["exit_code"] == 2 and "ALERT" in three["console"]
    assert three["state"]["counts"] == two["state"]["counts"] and three["state"]["blocked"]
    assert "stock_feed.csv" in three["state"]["blocked"] and "/tmp" not in three["state"]["blocked"] and "/var/" not in three["state"]["blocked"]
    again = go(three["bundle"], action="run", day="day2")  # a good run clears the alert, so the visitor can publish again
    assert again["ok"] and not again["state"]["blocked"]


def test_missing_feed_as_the_very_first_run_stops_cleanly():
    first = go(action="run", day="day2_no_feed")
    assert first["exit_code"] == 2 and first["state"] is None and "ALERT" in first["console"]


def test_an_edited_or_foreign_blob_is_refused_and_dropped(monkeypatch):
    blob = go(action="run", day="day1")["bundle"]
    version, body, sig = blob.split(".")
    for bad in (f"{version}.{body[:-8]}AAAAAAAA.{sig}", f"{version}.{body}.{'0' * 64}", "v1.bm90IGEgemlw.00", "junk", f"v2.{body}.{sig}"):
        answer = go(bad, action="state")
        assert not answer["ok"] and answer["drop_state"] and answer["state"] is None
    monkeypatch.setenv("STATE_SECRET", "another-server-key-entirely")
    assert go(blob, action="state")["drop_state"]


def test_nothing_is_published_without_an_approval():
    one = go(action="run", day="day1")
    published = go(one["bundle"], action="publish")
    assert published["state"]["counts"]["published"] == 0
    assert not go(action="decide", ids=[1], decision="approve")["ok"]  # no memory yet


def test_real_runs_need_the_key_the_code_and_stay_within_the_cap(monkeypatch, tmp_path):
    assert "not switched on" in go(action="run", day="day1", real=True, code="x")["message"]
    monkeypatch.setenv("DEMO_ACCESS_CODE", "right-code")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-key")
    for code in ("", "wrong", None, 5):
        for action in ("state", "run", "decide", "edit", "publish", "resolve"):
            answer = go(action=action, day="day1", real=True, code=code)
            assert not answer["ok"] and answer["locked"] and "password" in answer["message"] and "bundle" not in answer and "state" not in answer
    assert go(action="state", code="right-code")["ok"] and go(action="state", code="right-code")["demo"]["real_ready"]
    (tmp_path / "meta.json").write_text('{"real_runs": %d}' % web.MAX_REAL_RUNS)
    answer = go(web.pack_state(tmp_path), action="run", day="day1", real=True, code="right-code")
    assert not answer["ok"] and "real runs" in answer["message"] and answer["demo"]["real_runs_left"] == 0


def test_on_the_host_a_missing_signing_key_is_an_error_not_a_default(monkeypatch):
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.delenv("STATE_SECRET", raising=False)
    with pytest.raises(web.ConfigError):
        go(action="run", day="day1")


def test_unknown_actions_and_runs_are_refused():
    assert not go(action="shell")["ok"] and not go(action="run", day="../day1")["ok"] and not go()["ok"]
