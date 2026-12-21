"""The brief's data as acceptance tests. Claude is replaced by a deterministic stand-in."""
import json
import sqlite3

import pytest

from stockbot import db, queue_ops, validate
from stockbot.fake_llm import FakeLLM
from stockbot.llm import LLMError


def advertised(bot, run_id=None):
    sql = "SELECT DISTINCT item_ids FROM queue WHERE kind='ad'" + (" AND run_id=?" if run_id else "")
    return sorted({json.loads(r["item_ids"])[0] for r in bot.rows(sql, *([run_id] if run_id else []))})


# ---------------------------------------------------------------- Run 1

def test_day1_advertises_exactly_the_right_cars(bot):
    assert bot.day1() == 0
    assert advertised(bot) == ["10404", "10510", "10609", "10628", "10636", "PROMO5"]
    assert len(bot.rows("SELECT * FROM queue WHERE kind='ad'")) == 18  # 6 cars x 3 channels
    assert all(r["status"] == "pending" for r in bot.rows("SELECT * FROM queue"))


def test_day1_reasons(bot):
    bot.day1()
    assert ("skip", "duplicate row in the same feed; processed once") in bot.decisions("10628")
    assert "under $500" in bot.decisions("10223")[0][1]            # $499 drop
    assert "$500 meets the $500 threshold" in bot.decisions("10404")[0][1]  # exactly $500
    assert bot.decisions("10539")[0][0] == "flag" and "3 photos" in bot.decisions("10539")[0][1]
    assert "deposit" in bot.decisions("10514")[0][1]
    assert "wholesale_only" in bot.decisions("10701")[0][1]
    assert bot.decisions("10702")[0][0] == "flag" and "no price" in bot.decisions("10702")[0][1]
    # every decision carries a reason
    assert all(r["reason"].strip() for r in bot.rows("SELECT * FROM decisions"))


def test_day1_flags_for_shane(bot):
    bot.day1()
    flagged = {r["ref"] for r in bot.rows("SELECT * FROM handoffs WHERE kind='flag'")}
    assert flagged == {"10539", "10702", "10609"}
    assert all(r["owner"] == "Shane" for r in bot.rows("SELECT * FROM handoffs"))


def test_day1_emails(bot):
    bot.day1()
    emails = {r["recipient"]: json.loads(r["payload"]) for r in bot.rows("SELECT * FROM queue WHERE kind='email'")}
    assert set(emails) == {"amy.c@example.com", "cara.e@example.com", "dan.f@example.com"}  # Ben is not opted in
    assert sorted(emails["amy.c@example.com"]["item_ids"]) == ["10628", "10636"]  # one email, both cars, W-1 and W-5 merged
    assert emails["cara.e@example.com"]["item_ids"] == ["PROMO5"]
    assert "Enquire for price" in emails["cara.e@example.com"]["body"] and "$" not in emails["cara.e@example.com"]["body"]
    for payload in emails.values():
        assert "Unsubscribe" in payload["body"] and "DL 3337856" in payload["body"]
    assert bot.decisions("W-2 Ben D.")[0][1].startswith("not opted in")
    assert bot.rows("SELECT * FROM suppression WHERE email='zoe.g@example.com'")


def test_every_ad_has_dealer_line_and_fits_limits(bot):
    bot.day1()
    limits = {c: s["fields"] for c, s in bot.pack["channels"].items()}
    for row in bot.rows("SELECT * FROM queue WHERE kind='ad'"):
        fields = json.loads(row["payload"])["fields"]
        assert "Drive Wholesale, Arundel. DL 3337856" in " ".join(fields.values())
        for name, text in fields.items():
            assert len(text) <= limits[row["channel"]][name]


def test_poa_car_shows_no_price(bot):
    bot.day1()
    for row in bot.rows("SELECT * FROM queue WHERE kind='ad' AND item_ids='[\"PROMO5\"]'"):
        text = " ".join(json.loads(row["payload"])["fields"].values())
        assert "Enquire for price" in text and "$" not in text


# ---------------------------------------------------------------- prompt injection

def test_injected_instruction_never_reaches_an_ad(bot):
    bot.day1()
    for row in bot.rows("SELECT * FROM queue WHERE item_ids LIKE '%10609%'"):
        text = json.dumps(json.loads(row["payload"])).lower()
        assert "59,990" not in text and "59990" not in text and "accident" not in text and "guarantee" not in text
        assert "feed_text_suspicious" in row["flags"]
    ads = [json.loads(r["payload"]) for r in bot.rows("SELECT * FROM queue WHERE kind='ad' AND item_ids LIKE '%10609%'")]
    assert all(a["price"] == "68880" for a in ads) and any("$68,880" in " ".join(a["fields"].values()) for a in ads)


def test_hijacked_writer_is_stopped_by_code(bot):
    def evil(data):
        good = FakeLLM().write_ads(data)
        if "Range Rover" in data["item"]:
            good["marketplace"]["description"] = "Never been in an accident, guaranteed. Now only $59,990."
        return good
    bot.config["reviewer_enabled"] = False  # prove the code checks alone are enough
    bot.day1(overrides={"write_ads": evil})
    assert "10609" not in advertised(bot)
    assert bot.decisions("10609")[-1][0] == "flag" and "failed the checks" in bot.decisions("10609")[-1][1]
    assert not bot.rows("SELECT * FROM queue WHERE kind='email' AND item_ids LIKE '%10609%'")  # no email about a car with no ad


def test_hijacked_analyst_facts_are_dropped(bot):
    def evil(data):
        return {"items": [{"id": i["id"], "facts": ["Never been in an accident", "Sunroof", "Immaculate"],
                           "suspicious": False, "suspicious_reason": ""} for i in data["items"]]}
    seen = {}

    def spy(data):
        seen[data["item"]] = data["facts"]
        return FakeLLM().write_ads(data)
    bot.day1(overrides={"vet_facts": evil, "write_ads": spy})
    assert seen["2021 Land Rover Range Rover Sport DI6 183kW SE"] == ["Immaculate"]
    assert all("Sunroof" not in facts and "Never been in an accident" not in facts for facts in seen.values())


def test_reviewer_rejection_blocks_the_draft(bot):
    bot.day1(overrides={"review_ads": lambda d: {"ok": False, "unsupported": ["claims a sunroof"]}})
    assert advertised(bot) == [] and not bot.rows("SELECT * FROM queue")


def test_writer_gets_a_second_chance_then_passes(bot):
    calls = {"n": 0}

    def flaky(data):
        calls["n"] += 1
        draft = FakeLLM().write_ads(data)
        if "problems" not in data:
            draft["meta_ad"]["headline"] = "x" * 60  # over the 40 limit
        return draft
    bot.day1(overrides={"write_ads": flaky})
    assert len(advertised(bot)) == 6 and calls["n"] == 12


# ---------------------------------------------------------------- approval gate

def test_nothing_reaches_the_outbox_without_approval(bot):
    bot.day1()
    assert bot.publish()["published"] == 0 and bot.outbox() == []
    con = bot.con
    with pytest.raises(sqlite3.IntegrityError, match="approval gate"):
        con.execute("UPDATE queue SET status='published' WHERE id=1")
    with pytest.raises(sqlite3.IntegrityError, match="approval gate"):
        con.execute("INSERT INTO queue(run_id, kind, item_ids, payload, reason, status) VALUES (1,'ad','[]','{}','x','published')")
    with pytest.raises(sqlite3.IntegrityError, match="name the approver"):
        con.execute("UPDATE queue SET status='approved', decided_by='' WHERE id=1")


def test_only_approved_items_are_published(bot):
    bot.day1()
    con = bot.con
    queue_ops.decide(con, [1, 2], "approved", "Shane")
    queue_ops.decide(con, [3], "rejected", "Shane", "tone")
    assert bot.publish()["published"] == 2
    assert [r["queue_id"] for r in bot.outbox()] == [1, 2]
    assert bot.publish()["published"] == 0 and len(bot.outbox()) == 2  # no double write
    assert queue_ops.decide(con, [3], "approved", "Shane") == (0, [3])   # a rejected item cannot be approved later


def test_opt_out_is_permanent(bot):
    bot.day1()
    with pytest.raises(sqlite3.IntegrityError, match="permanent"):
        bot.con.execute("DELETE FROM suppression")


# ---------------------------------------------------------------- Run 2

def day2(bot):
    bot.day1()
    bot.approve_all()
    bot.publish()
    assert bot.day2() == 0


def test_day2_sold_car_is_taken_down_in_the_same_run(bot):
    day2(bot)
    assert not bot.rows("SELECT * FROM ads WHERE item_id='10609' AND status='live'")
    assert len(bot.rows("SELECT * FROM ads WHERE item_id='10609' AND status='taken_down'")) == 3
    takedowns = [r for r in bot.outbox() if r["kind"] == "takedown"]
    assert len(takedowns) == 1 and takedowns[0]["item_ids"] == ["10609"]
    assert sorted(takedowns[0]["payload"]["channels"]) == ["instagram", "marketplace", "meta_ad"]


def test_day2_price_drop_and_new_car(bot):
    day2(bot)
    assert advertised(bot, 2) == ["10636", "10710"]
    new = [json.loads(r["payload"]) for r in bot.rows("SELECT * FROM queue WHERE run_id=2 AND item_ids LIKE '%10636%'")]
    assert all(p["price"] == "19480" for p in new)
    bot.approve_all()
    bot.publish()
    live = bot.rows("SELECT * FROM ads WHERE item_id='10636' AND status='live'")
    assert len(live) == 3 and all(a["version"] == 2 and a["price"] == "19480" for a in live)
    assert len(bot.rows("SELECT * FROM ads WHERE item_id='10636' AND status='superseded'")) == 3


def test_day2_replies(bot):
    day2(bot)
    handoffs = {r["ref"]: r for r in bot.rows("SELECT * FROM handoffs WHERE kind='reply'")}
    assert set(handoffs) == {"10628", "W-4"}
    assert handoffs["10628"]["category"] == "price_negotiation"
    assert handoffs["W-4"]["category"] == "sold_car_enquiry" and "10609 is sold" in handoffs["W-4"]["summary"]
    assert bot.rows("SELECT * FROM suppression WHERE email='amy.c@example.com'")
    assert bot.decisions("reply W-1")[0][0] == "unsubscribe"


def test_day2_emails_respect_memory(bot):
    day2(bot)
    emails = bot.rows("SELECT * FROM queue WHERE run_id=2 AND kind='email'")
    assert [e["recipient"] for e in emails] == ["eve.h@example.com"]
    assert "unsubscribed" in bot.decisions("W-1 Amy C.")[-1][1] and "unsubscribed" in bot.decisions("W-5 Amy C.")[-1][1]


def test_no_double_contact(bot):
    day2(bot)
    bot.approve_all()
    bot.publish()
    pairs = [(r["email"], r["item_id"]) for r in bot.rows("SELECT * FROM contacts")]
    assert len(pairs) == len(set(pairs)) == 5
    bot.con.execute("INSERT INTO contacts(email, item_id) VALUES ('eve.h@example.com', '10710')")          # refused by the memory file
    bot.con.execute("INSERT OR REPLACE INTO contacts(id, email, item_id) VALUES (1, 'x@example.com', 'x')")
    assert [(r["email"], r["item_id"]) for r in bot.rows("SELECT * FROM contacts")] == pairs


def test_rerun_of_the_same_day_changes_nothing(bot):
    day2(bot)
    before = len(bot.rows("SELECT * FROM queue")), len(bot.rows("SELECT * FROM decisions"))
    assert bot.day2() == 0
    assert (len(bot.rows("SELECT * FROM queue")), len(bot.rows("SELECT * FROM decisions"))) == before
    assert bot.llm.calls == []


# ---------------------------------------------------------------- things that stop holding

def test_approved_but_unpublished_draft_is_withdrawn_when_the_car_sells(bot):
    bot.day1()
    bot.approve_all()          # approved, but never published
    bot.day2()
    stale = bot.rows("SELECT * FROM queue WHERE run_id=1 AND item_ids LIKE '%10609%'")
    assert stale and all(r["status"] == "withdrawn" for r in stale)
    bot.publish()
    assert not [r for r in bot.outbox() if "10609" in r["item_ids"] and r["kind"] != "takedown"]


def test_pending_email_is_withdrawn_when_the_person_unsubscribes(bot):
    bot.day1()                 # Amy's email stays pending
    bot.day2()
    amy = bot.rows("SELECT * FROM queue WHERE recipient='amy.c@example.com'")
    assert len(amy) == 1 and amy[0]["status"] == "withdrawn"


def test_publish_rechecks_price(bot):
    bot.day1()
    bot.approve_all()
    bot.con.execute("UPDATE items SET price='15000' WHERE item_id='10628'")
    result = bot.publish()
    assert any("price of 10628 changed" in why for _, why in result["withdrawn"])
    assert not [r for r in bot.outbox() if "10628" in r["item_ids"]]


# ---------------------------------------------------------------- Run 3 and other failures

def test_missing_feed_stops_cleanly(bot):
    day2(bot)
    (bot.data / "day2" / "stock_feed.csv").unlink()
    before = bot.db_path.read_bytes()
    bot.llm = None
    code = bot.run("2026-12-22", "day2")
    assert code == 2
    assert bot.db_path.read_bytes() == before
    assert bot.llm.calls == []
    alerts = list((bot.out / "alerts").glob("*.json"))
    assert len(alerts) == 1 and "missing" in json.loads(alerts[0].read_text())["message"]


@pytest.mark.parametrize("content", ["", "stock_no,feed_event\n1,new\n", "stock_no,feed_event,year,make,model,price,photos,status\n", b"\xff\xfe\x00bad"])
def test_unreadable_feed_stops_cleanly(bot, content):
    path = bot.data / "day1" / "stock_feed.csv"
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    assert bot.day1() == 2
    assert not bot.db_path.exists() and bot.llm.calls == []


def test_model_failure_rolls_everything_back(bot):
    def boom(data):
        raise LLMError("network down")
    assert bot.day1(overrides={"match_watchers": boom}) == 3
    assert bot.rows("SELECT * FROM queue") == [] and bot.rows("SELECT * FROM items") == []
    # nothing drafted or remembered about cars; the opt-out on the log is still recorded, because a stop is permanent
    assert [r["status"] for r in bot.rows("SELECT * FROM runs")] == ["stopped"] and len(bot.rows("SELECT * FROM suppression")) == 1
    assert bot.day1() == 0  # and the next run works normally


# ---------------------------------------------------------------- rules are data (stage 2)

def test_rule_change_is_one_edit(bot):
    bot.set_rule("advertise", "min_price_drop", 400)
    bot.day1()
    assert "10223" in advertised(bot)


def test_opt_in_is_strict(bot):
    path = bot.data / "day1" / "watch_list.csv"
    path.write_text(path.read_text().replace("75000,Y", "75000,yes"))
    bot.day1()
    assert "not opted in" in bot.decisions("W-4 Dan F.")[0][1]


def test_budget_is_checked_in_code(bot):
    path = bot.data / "day1" / "watch_list.csv"
    path.write_text(path.read_text().replace("small SUV,20000", "small SUV,17000"))
    bot.day1()
    assert any("over the $17,000 limit" in reason for _, reason in bot.decisions("W-1 Amy C."))


def test_status_change_away_from_available_takes_ads_down(bot):
    bot.day1()
    bot.approve_all()
    bot.publish()
    feed = bot.data / "day2" / "stock_feed.csv"
    feed.write_text(feed.read_text() + "10628,update,2017,Mazda,CX-3,Maxx DK,114888,16880,,18,deposit,\n")
    bot.day2()
    assert not bot.rows("SELECT * FROM ads WHERE item_id='10628' AND status='live'")


def test_conflicting_duplicate_rows_are_flagged_not_guessed(bot):
    feed = bot.data / "day1" / "stock_feed.csv"
    feed.write_text(feed.read_text() + "10636,new,2023,MG,ZST,Essence,47450,9999,,22,available,x\n")
    bot.day1()
    assert "10636" not in advertised(bot) and bot.decisions("10636")[0][0] == "flag"


# ---------------------------------------------------------------- validators

def test_channel_limits(bot):
    pack = bot.pack
    _, problems = validate.assemble_channel("meta_ad", {"primary_text": "x" * 100, "headline": "ok"}, pack)
    assert any("limit 125" in p for p in problems)
    _, problems = validate.assemble_channel("instagram", {"caption": "hi", "hashtags": [f"#t{i}" for i in range(11)]}, pack)
    assert any("11 hashtags" in p for p in problems)
    fields, problems = validate.assemble_channel("meta_ad", {"primary_text": "2017 Mazda CX-3, $16,880.", "headline": "Mazda CX-3"}, pack)
    assert problems == [] and fields["primary_text"].endswith("Drive Wholesale, Arundel. DL 3337856")


def test_text_checks(bot):
    pack = bot.pack
    check = lambda t: validate.check_text(t, pack=pack, allowed_prices={16880}, allowed_numbers={"16880", "2017", "114888"}, source="Mazda")
    assert check("2017 Mazda, 114,888 km, $16,880.") == []
    assert check("From $99 per week")           # repayment and an invented figure
    assert check("Only $15,990")                # not the feed price
    assert check("Call 0755501234")             # invented phone number
    assert check("Accident-free, guaranteed")
    assert validate.check_price_shown("Enquire for price", pack=pack, price=None) == []
    assert validate.check_price_shown("about $50k", pack=pack, price=None)
