"""Traps the brief did not plant: awkward opt-outs, feeds that contradict themselves, prices that drift under live ads,
rules changed between runs, and a second business pointed at the first one's memory."""
import pytest
import yaml

from stockbot import queue_ops
from stockbot.pack import ConfigError

from test_edge_cases import WATCH, car, feed, go, live

AMY = "W-1,Amy C.,amy.c@example.com,Mazda CX-5,30000,Y"
OTHER = "20002,new,2019,Kia,Sportage,S,61000,18990,,14,available,Two keys."


def replies(bot, day, lines):
    (bot.data / day / "replies.csv").write_text("reply_to,channel,received_at,message\n" + "\n".join(lines) + "\n")


def opted_out(bot):
    return [r["email"] for r in bot.rows("SELECT email FROM suppression ORDER BY email")]


def flags(bot, ref=None):
    return [r["summary"] for r in bot.rows("SELECT summary FROM handoffs WHERE kind='flag' ORDER BY id") if ref is None or ref in r["summary"]]


# ------------------------------------------------------------------ opt-outs and consent

def test_an_opt_out_behind_the_reply_cap_still_counts_in_that_run(bot):
    go(bot, "2026-12-21", [car(20000)], watch=AMY + "\nW-2,Ben D.,ben.d@example.com,Kia Sportage,30000,Y")
    feed(bot, "d22", [OTHER.replace("Kia,Sportage", "Mazda,CX-5")])
    replies(bot, "d22", [f"W-2,email,2026-12-21T10:{i % 60:02d}+10:00,Question {i}?" for i in range(200)] + ["W-1,email,2026-12-21T19:00+10:00,Unsubscribe"])
    assert bot.run("2026-12-22", "d22") == 0
    assert "amy.c@example.com" in opted_out(bot) and not bot.rows("SELECT 1 FROM queue WHERE kind='email' AND recipient='amy.c@example.com' AND status='pending'")


def test_an_empty_unsubscribe_log_stops_the_run(bot):
    feed(bot, "d21", [car(20000)], watch=AMY)
    (bot.data / "d21" / "unsubscribe_log.csv").write_text("")
    assert bot.run("2026-12-21", "d21") == 2 and not bot.rows("SELECT 1 FROM queue")


def test_stop_wording_past_the_cut_of_a_long_message_holds_the_address(bot):
    go(bot, "2026-12-21", [car(20000)], watch=AMY)
    feed(bot, "d22", [OTHER.replace("Kia,Sportage", "Mazda,CX-5")])
    replies(bot, "d22", ['W-1,email,2026-12-21T19:00+10:00,"' + "I have a question about the car. " * 70 + ' Actually no. UNSUBSCRIBE."'])
    bot.run("2026-12-22", "d22")
    hand = bot.rows("SELECT category, summary FROM handoffs WHERE kind='reply'")[0]
    assert hand["category"] == "possible_unsubscribe" and "was cut" in hand["summary"]
    assert not bot.rows("SELECT 1 FROM queue WHERE kind='email' AND run_id=2")


def test_watch_ids_that_differ_only_by_case_are_two_people(bot):
    go(bot, "2026-12-21", [car(20000)], watch=AMY + "\nw-1,Wil W.,wil@example.com,Mazda CX-5,30000,Y")
    feed(bot, "d22", [OTHER])
    replies(bot, "d22", ["w-1,email,2026-12-21T19:00+10:00,Unsubscribe"])
    bot.run("2026-12-22", "d22")
    assert opted_out(bot) == ["wil@example.com"]


def test_an_opt_out_follows_the_watch_id_to_a_new_address(bot):
    go(bot, "2026-12-21", [car(20000)], watch=AMY)
    feed(bot, "d22", [OTHER])
    replies(bot, "d22", ["W-1,email,2026-12-21T19:00+10:00,Unsubscribe"])
    bot.run("2026-12-22", "d22")
    go(bot, "2026-12-23", ["20003,new,2021,Mazda,CX-5,Touring,40000,24000,,12,available,Two keys."], watch=AMY.replace("amy.c@", "amy.new@"))
    assert opted_out(bot) == ["amy.c@example.com", "amy.new@example.com"] and not [o for o in bot.outbox() if o.get("to") == "amy.new@example.com"]


def test_more_ways_to_say_stop_hold_or_opt_out(bot):
    go(bot, "2026-12-21", [car(20000)], watch=AMY)
    said = ["pls dont email again", "Opt me out", "Un-subscribe", "unsubcribe", "Cancel my subscription", "Leave me alone", "Bitte keine E-Mails mehr senden."]
    for n, text in enumerate(said):
        feed(bot, f"e{n}", [OTHER])
        replies(bot, f"e{n}", [f"W-1,email,2026-12-2{n}T19:00+10:00,{text}"])
        bot.run(f"2027-01-{n + 1:02d}", f"e{n}")
    handed = [r["category"] for r in bot.rows("SELECT category FROM handoffs WHERE kind='reply'")]
    assert "amy.c@example.com" in opted_out(bot) or handed.count("possible_unsubscribe") == len(said)
    assert not [h for h in handed if h != "possible_unsubscribe"]


def test_the_same_reply_delivered_again_in_other_casing_is_one_hand_off(bot):
    go(bot, "2026-12-21", [car(20000)], watch=AMY)
    for day, channel in (("d22", "email"), ("d23", "Email ")):
        feed(bot, day, [OTHER])
        replies(bot, day, [f"W-1,{channel},2026-12-21T19:00+10:00,Will you take $14k?"])
        bot.run(f"2026-12-{day[1:]}", day)
    assert len(bot.rows("SELECT 1 FROM handoffs WHERE kind='reply'")) == 1


def test_markup_in_a_watcher_name_is_never_greeted(bot):
    go(bot, "2026-12-21", [car(20000)], publish=False, watch="W-1,<b>Hank</b> H.,hank@example.com,Mazda CX-5,30000,Y")
    assert not bot.rows("SELECT 1 FROM queue WHERE kind='email'") and flags(bot, "unexpected text")


# ------------------------------------------------------------------ feeds that contradict themselves

def test_the_row_that_takes_a_car_off_sale_wins_a_conflict(bot):
    go(bot, "2026-12-21", [car(20000)])
    go(bot, "2026-12-22", [car(20000, "update"), car(20000, "update", status="deposit")])
    assert not live(bot) and bot.decisions("20001")[-1][0] == "takedown"


def test_an_event_the_rules_do_not_know_is_flagged_not_ignored(bot):
    go(bot, "2026-12-21", [car(20000)])
    go(bot, "2026-12-22", [car(20000, "withdrawn")])
    assert len(live(bot)) == 3 and flags(bot, "'withdrawn' is not one the rules know")


def test_a_reused_stock_number_takes_the_old_ads_down(bot):
    go(bot, "2026-12-21", [car(20000)])
    go(bot, "2026-12-22", ["20001,new,2021,Toyota,Hilux,SR5,60000,45880,,20,available,Tow bar."], publish=False)
    assert not live(bot) and len(bot.rows("SELECT 1 FROM queue WHERE status='pending' AND kind='ad'")) == 3 and flags(bot, "was advertised as")


def test_the_same_car_under_a_second_stock_number_is_flagged(bot):
    go(bot, "2026-12-21", [car(20000)])
    go(bot, "2026-12-22", [car(20000).replace("20001", "20099")], publish=False)
    assert flags(bot, "same name and details as 20001")


def test_sold_on_first_sight_is_remembered(bot):
    go(bot, "2026-12-21", [car(20000, "sold", status="sold")])
    go(bot, "2026-12-22", [car(20000, "update")], publish=False)
    assert "after being sold" in " ".join(r for _, r in bot.decisions("20001"))


@pytest.mark.parametrize("price", ["16,88", "1", "99999999"])
def test_a_price_that_reads_as_a_typo_is_never_advertised(bot, price):
    go(bot, "2026-12-21", [f'20001,new,2020,Mazda,CX-5,Maxx,50000,"{price}",,12,available,Two keys.'], publish=False, watch=AMY)
    assert not bot.rows("SELECT 1 FROM queue") and flags(bot, "cannot be advertised yet")


@pytest.mark.parametrize("variant", ["Maxx Like New Full History", "Maxx 5yr Wty", "Maxx Hurry Last One", "Maxx (Best in QLD)", "Maxx Fully Serviced RWC Rego", "Maxx zero four one two"])
def test_a_claim_in_the_variant_is_not_advertised(bot, variant):
    go(bot, "2026-12-21", [car(20000).replace(",Maxx,", f",{variant},")], publish=False)
    assert not bot.rows("SELECT 1 FROM queue") and flags(bot, "wording that ads may not use")


def test_a_defect_the_copy_leaves_out_is_flagged_on_every_draft(bot):
    go(bot, "2026-12-21", [car(20000).replace("Two keys.", "Minor hail damage. Two keys.")], publish=False, watch=AMY)
    assert {r["flags"] for r in bot.rows("SELECT flags FROM queue")} == {'["condition_in_description"]'} and flags(bot, "Minor hail damage")
    assert queue_ops.pending_ids(bot.con, include_flagged=False) == []  # a plain approve-all leaves them for a person


# ------------------------------------------------------------------ prices under live ads

def test_price_on_application_becoming_a_price_queues_corrected_drafts(bot):
    go(bot, "2026-12-21", [car("POA")])
    go(bot, "2026-12-22", [car(20000, "price_change")], publish=False)
    assert len(bot.rows("SELECT 1 FROM queue WHERE status='pending' AND kind='ad'")) == 3 and {a["price"] for a in live(bot)} == {"POA"}
    bot.approve_all(); bot.publish()
    assert {a["price"] for a in live(bot)} == {"20000"} and len(live(bot)) == 3


def test_a_drop_threshold_can_be_a_share_of_the_price(bot):
    bot.set_rule("advertise", "min_price_drop", "5%")
    go(bot, "2026-12-21", [car(20000)])
    go(bot, "2026-12-22", [car(19100, "price_change", 20000)])
    assert {a["price"] for a in live(bot)} == {"20000"} and "under $1,000" in bot.decisions("20001")[-1][1]
    go(bot, "2026-12-23", [car(18900, "price_change", 19100)])
    assert {a["price"] for a in live(bot)} == {"18900"}


# ------------------------------------------------------------------ rules changed between runs

def test_a_raised_photo_minimum_flags_the_car_instead_of_redrafting_for_ever(bot):
    go(bot, "2026-12-21", [car(20000)], publish=False)
    bot.set_rule("advertise", "min_photos", 16)
    for day in ("22", "23"):
        go(bot, f"2026-12-{day}", [OTHER.replace(",14,", ",20,")], publish=False)
    assert not bot.rows("SELECT 1 FROM queue WHERE item_ids='[\"20001\"]' AND status='pending'") and len(flags(bot, "under the current rules")) == 1
    assert bot.rows("SELECT flagged FROM items WHERE item_id='20001'")[0]["flagged"] == 1


def test_live_ads_that_no_longer_fit_the_rules_are_named_once(bot):
    go(bot, "2026-12-21", [car(20000)])
    bot.set_rule("business", "footer", "Drive Wholesale, Arundel. DL 9999999")
    for day in ("22", "23"):
        go(bot, f"2026-12-{day}", [car(20000, "update")], publish=False)
    assert len(flags(bot, "no longer fit the rules")) == 1 and len(live(bot)) == 3


def test_a_raised_threshold_withdraws_a_price_drop_that_no_longer_qualifies(bot):
    go(bot, "2026-12-21", [car(20000)])
    go(bot, "2026-12-22", [car(19500, "price_change", 20000)], publish=False)
    bot.set_rule("advertise", "min_price_drop", 1000)
    go(bot, "2026-12-23", [car(19500, "update")], publish=False)
    assert not bot.rows("SELECT 1 FROM queue WHERE status='pending'") and {a["price"] for a in live(bot)} == {"20000"}


@pytest.mark.parametrize("section,key,value,says", [
    ("advertise", "min_photos", "10", "advertise.min_photos must be a whole number"),
    ("advertise", "min_photo", 3, "did you mean advertise.min_photos"),
    ("advertise", "statuses", "available", "advertise.statuses must be a list"),
    ("advertise", "min_price_drop", "lots", "advertise.min_price_drop"),
    ("email", "contact_policy", "once-ever", "per_item or once_ever"),
    ("advertise", "sold_events", ["sold", "new"], "can only mean one thing"),
    ("copy", "banned_patterns", ["(unclosed"], "copy.banned_patterns, entry 1"),
])
def test_a_wrong_rule_is_refused_by_name_before_anything_runs(bot, section, key, value, says):
    bot.set_rule(section, key, value)
    with pytest.raises(ConfigError, match=says.replace(".", r"\.")):
        bot.pack


def test_a_key_written_twice_and_another_business_skill_are_refused(bot):
    path = bot.pack_dir / "rules.yaml"
    path.write_text(path.read_text().replace("  min_photos:", "  min_photos: 2\n  min_photos:", 1))
    with pytest.raises(ConfigError, match="appears twice"):
        bot.pack
    path.write_text(yaml.safe_dump({**yaml.safe_load(path.read_text().replace("  min_photos: 2\n", "", 1))}))
    (bot.pack_dir / "SKILL.md").write_text("# Tidewater Caravans\n\nRules and tone for a caravan yard, long enough to pass as a skill file.\n")
    with pytest.raises(ConfigError, match="never mentions 'Drive Wholesale'"):
        bot.pack


def test_one_memory_file_serves_one_business(bot):
    go(bot, "2026-12-21", [car(20000)])
    bot.set_rule("business", "name", "Harbour Boats")
    bot.set_rule("business", "item_noun", "boat")
    (bot.pack_dir / "SKILL.md").write_text((bot.pack_dir / "SKILL.md").read_text() + "\nHarbour Boats.\n")
    assert go(bot, "2026-12-22", [OTHER], publish=False) == 2 and not bot.rows("SELECT 1 FROM items WHERE item_id='20002'")
    bot.set_rule("business", "item_noun", "car")  # a second dealer with the same file names is still another business
    assert go(bot, "2026-12-22", [OTHER], publish=False) == 2
    bot.set_rule("business", "previous_names", ["Drive Wholesale"])  # the same yard, renamed: it says so and keeps its memory
    assert go(bot, "2026-12-22", [OTHER], publish=False) == 0


# ------------------------------------------------------------------ approvals file

def test_an_approvals_file_that_contradicts_itself_decides_nothing(bot, tmp_path):
    path = tmp_path / "a.csv"
    path.write_text("id,id,decision\n3,1,approve\n")
    with pytest.raises(ValueError, match="more than once"):
        queue_ops.read_approvals_file(path)
    path.write_text('id,decision,note\n2,approve,"oops\n3,reject,bad price\n')
    with pytest.raises(ValueError, match="cannot be read"):
        queue_ops.read_approvals_file(path)
    path.write_text("id,decision\n4,approve\n4,reject\n5,approve\n")
    decided, unread = queue_ops.read_approvals_file(path)
    assert decided == [(5, "approved", "")] and "both approved and rejected" in unread[0]


def test_a_budget_written_into_the_wants_text_is_a_ceiling_too(bot):
    feed(bot, "d21", [car(20000)], watch="W-1,Amy C.,amy.c@example.com,Mazda CX-5 under $15k,30000,Y\nW-2,Ben D.,ben.d@example.com,Mazda CX-5 under 100 thousand km,30000,Y")
    yes = {"match_watchers": lambda d: {"results": [{"watch_id": w["watch_id"], "item_id": i["item_id"], "match": True, "reason": "fits", "price_limit": 15000}
                                                    for w in d["watchers"] for i in d["items"]]}}
    assert bot.run("2026-12-21", "d21", overrides=yes) == 0  # the same answer for both: Ben's text holds no such figure, so it is not his limit
    assert [r["recipient"] for r in bot.rows("SELECT recipient FROM queue WHERE kind='email'")] == ["ben.d@example.com"]
    assert "over the $15,000 limit" in " ".join(r for _, r in bot.decisions("W-1 Amy C."))


def test_a_business_with_a_price_unit_and_no_photo_count(bot):
    """Another shape of business: the price is per week, and the feed counts no photos."""
    path = bot.pack_dir / "rules.yaml"
    rules = yaml.safe_load(path.read_text())
    del rules["feed"]["photos"]
    rules["feed"]["required_columns"] = [c for c in rules["feed"]["required_columns"] if c != "photos"]
    rules["feed"]["numeric_fields"] = [c for c in rules["feed"].get("numeric_fields", []) if c != "photos"]
    rules["advertise"].update({"min_photos": 0, "price_suffix": "per week"})
    rules["copy"]["banned_patterns"] = [p for p in rules["copy"]["banned_patterns"] if "week" not in p]
    path.write_text(yaml.safe_dump(rules))
    go(bot, "2026-12-21", [car(20000)], publish=False, watch=AMY)
    ads = bot.rows("SELECT * FROM queue WHERE kind='ad'")
    assert len(ads) == 3 and all("photos" not in q["reason"] and "$20,000 per week" in q["payload"] for q in ads)
    assert "$20,000 per week" in bot.rows("SELECT payload FROM queue WHERE kind='email'")[0]["payload"]
    assert "photos" not in bot.decisions("20001")[-1][1]
    from stockbot import validate
    assert validate.check_price_shown("Yours for $20,000.", pack=bot.pack, price=20000) == ["every price must be shown with its unit, as '$20,000 per week'"]
    for bad in ("$20,000 per weekend.", "Title $20,000. Now $20,000 per week.", "Was $21,000, now $20,000 per week."):
        assert validate.check_price_shown(bad, pack=bot.pack, price=20000), bad
    assert validate.check_price_shown("Was $21,000 per week, now $20,000 PER  WEEK.", pack=bot.pack, price=20000) == []
    assert queue_ops.kept_numbers(["$20,000 per week."], ["$20,000 per week each."], 20000, unit="per week") == ["'each' next to the price changes what the price means"]

# ------------------------------------------------------------------ found by an independent review of this file's round

def test_a_variant_correction_is_not_a_reused_stock_number(bot):
    go(bot, "2026-12-21", [car(20000)])
    go(bot, "2026-12-22", [car(20000, "update").replace(",Maxx,", ",Akera Turbo AWD Auto,")], publish=False)
    assert len(live(bot)) == 3 and not flags(bot, "was advertised as")


def test_a_reused_number_with_a_much_cheaper_car_is_still_drafted(bot):
    go(bot, "2026-12-21", [car(60000)])
    go(bot, "2026-12-22", ["20001,new,2015,Kia,Rio,S,90000,9000,,12,available,Two keys."], publish=False)
    assert not live(bot) and len(bot.rows("SELECT 1 FROM queue WHERE status='pending' AND kind='ad'")) == 3


def test_a_broken_row_that_says_sold_beats_a_good_row_for_the_same_car(bot):
    go(bot, "2026-12-21", [car(20000)])
    go(bot, "2026-12-22", [car(20000, "update"), car(20000, "sold", status="sold") + ",extra"], publish=False)
    assert not live(bot) and not bot.rows("SELECT 1 FROM queue WHERE status='pending'")


def test_the_price_rise_flag_is_raised_once_and_not_after_a_rejection(bot):
    go(bot, "2026-12-21", [car(20000)])
    go(bot, "2026-12-22", [car(21000, "price_change", 20000)], publish=False)
    con = bot.con
    queue_ops.decide(con, queue_ops.pending_ids(con), "rejected", "tester")
    con.execute("UPDATE handoffs SET status='resolved by tester' WHERE status='open'"); con.commit()
    go(bot, "2026-12-23", [car(21000, "update")], publish=False)
    assert not bot.rows("SELECT 1 FROM handoffs WHERE status='open' AND summary LIKE '%corrected drafts are in the queue%'")
    assert not bot.rows("SELECT 1 FROM queue WHERE status='pending'")


def test_feature_names_are_not_defects_and_a_short_approvals_row_is_read(bot, tmp_path):
    go(bot, "2026-12-21", [car(20000).replace("Two keys.", "Lane departure warning. Blind spot warning.")], publish=False)
    assert {r["flags"] for r in bot.rows("SELECT flags FROM queue")} == {"[]"}
    path = tmp_path / "a.csv"
    path.write_text("id,decision,note\n1,approve\n2,approve,\n")
    assert queue_ops.read_approvals_file(path) == ([(1, "approved", ""), (2, "approved", "")], [])


def test_an_empty_rule_and_a_merge_key(bot):
    path = bot.pack_dir / "rules.yaml"
    text = path.read_text()
    path.write_text(text.replace("  min_photos: 6", "  min_photos:", 1))
    with pytest.raises(ConfigError, match=r"advertise\.min_photos is empty"):
        bot.pack
    path.write_text("base: &base\n  requires_approval: false\n" + text.replace("takedown:\n  requires_approval: false", "takedown:\n  <<: *base", 1))
    assert bot.pack["takedown"]["requires_approval"] is False


def test_writer_calls_side_by_side_give_the_same_queue(bot, tmp_path):
    from conftest import Bot
    other = Bot(tmp_path / "side")
    other.config["parallel_calls"] = 6
    assert bot.day1() == 0 and other.day1() == 0
    rows = lambda b: [(q["kind"], q["channel"], q["item_ids"], q["payload"], q["reason"], q["flags"]) for q in b.rows("SELECT * FROM queue ORDER BY id")]
    assert rows(bot) == rows(other) and len(rows(bot)) == 21


# ------------------------------------------------------------------ found by a second independent review

@pytest.mark.parametrize("row", ["20001,update,2020,Mazda,CX-3,Neo,50000,20000,,12,available,Two keys.", "20001,update,2020,Mazda,MX-5,GT RF,50000,20000,,12,available,Two keys."])
def test_another_model_of_the_same_make_and_year_is_a_reused_number(bot, row):
    go(bot, "2026-12-21", [car(20000)])
    go(bot, "2026-12-22", [row], publish=False)
    assert not live(bot) and flags(bot, "was advertised as")


def test_side_by_side_calls_respect_the_token_cap_and_stop_with_the_run(bot):
    from stockbot.llm import LLMBudget, LLMError
    from stockbot.fake_llm import FakeLLM

    class Counting(FakeLLM):
        cap, fail = 12000, False

        def call(self, role, task, system, data, schema):
            if self.usage.total_tokens() > self.cap:
                raise LLMBudget("cap")
            if self.fail and task == "write_ads":
                raise LLMError("down")
            self.usage.calls.append({"role": role, "model": "m", "input": 1000, "output": 0, "cache_write": 0, "cache_read": 0})
            return super().call(role, task, system, data, schema)

    many = [car(20000 + n).replace("20001", str(21000 + n)) for n in range(30)]
    queued = {}
    for workers in (1, 6):
        b = type(bot)(bot.tmp / f"w{workers}")
        b.config.update({"parallel_calls": workers, "max_tokens_per_run": 12000, "reviewer_enabled": True})
        feed(b, "d21", many)
        llm = Counting()
        assert b.run("2026-12-21", "d21", llm=llm) == 0
        queued[workers] = (len(b.rows("SELECT 1 FROM queue WHERE kind='ad'")) // 3, llm.usage.total_tokens())
    assert queued[6][0] >= queued[1][0] - 1 and queued[6][1] <= queued[1][1] + 2000, queued
    b = type(bot)(bot.tmp / "err")
    b.config["parallel_calls"] = 6
    feed(b, "d21", many)
    llm = Counting(); llm.fail = True
    assert b.run("2026-12-21", "d21", llm=llm) != 0
    made = len(llm.calls)
    import time; time.sleep(0.3)
    assert len(llm.calls) == made and [c for c in llm.calls if c[1] == "write_ads"].__len__() <= 6


def test_a_broken_sold_row_on_first_sight(bot):
    go(bot, "2026-12-21", [car(20000), car(20000, "sold", status="sold") + ",extra"], publish=False)
    assert not bot.rows("SELECT 1 FROM queue")


def test_a_merge_key_with_an_override_and_a_unit_the_rules_ban(bot):
    path = bot.pack_dir / "rules.yaml"
    text = path.read_text()
    path.write_text("base: &base\n  requires_approval: false\n" + text.replace("takedown:\n  requires_approval: false", "takedown:\n  <<: *base\n  requires_approval: true", 1))
    assert bot.pack["takedown"]["requires_approval"] is True
    path.write_text(text)
    bot.set_rule("advertise", "price_suffix", "per week")
    with pytest.raises(ConfigError, match="price_suffix 'per week' is banned"):
        bot.pack
    bot.set_rule("advertise", "price_suffix", "p.w.")
    with pytest.raises(ConfigError, match="plain words"):
        bot.pack


# ------------------------------------------------------------------ found by a third independent review

@pytest.mark.parametrize("a,b,same", [
    ("mitsubishi", "mitsubushi", True), ("toyota", "toyata", True), ("corolla", "corrolla", True), ("cx5", "cx5", True), ("hilux", "hiluxsr5", True),
    ("3", "mazda3", True), ("rangeroversport", "rangerover", True), ("2019", "2020", True), ("mercedes", "mercedesbenz", True),
    ("3", "6", False), ("cx5", "cx50", False), ("cx5", "cx3", False), ("a3", "a35", False), ("308", "3008", False), ("1500", "2500", False),
    ("2010", "2020", False), ("21653", "19612", False), ("corolla", "camry", False), ("mazda2", "mazda3", False)])
def test_same_name_or_another_item(a, b, same):
    from stockbot.pipeline import same_name
    assert same_name(a, b) is same and same_name(b, a) is same


def test_a_numeric_model_change_takes_the_old_ads_down(bot):
    go(bot, "2026-12-21", ["20001,new,2020,Mazda,3,Neo,50000,20000,,12,available,Two keys."])
    go(bot, "2026-12-22", ["20001,update,2020,Mazda,6,Neo,50000,20000,,12,available,Two keys."], publish=False)
    assert not live(bot) and flags(bot, "was advertised as")


def test_the_unit_stays_with_the_price_and_nothing_follows_it(bot):
    from stockbot import queue_ops, validate
    bot.set_rule("copy", "banned_patterns", [])
    bot.set_rule("advertise", "price_suffix", "per week")
    check = lambda text: validate.check_price_shown(text, pack=bot.pack, price=650)
    assert check("Unit 4 $650\nPer week. Tidy.") and check("$650 per week per person.") and check("$650 per week each.") and check("From $650 per week.")
    assert check("$650 per week plus fees") and check("$650 per week and up")
    assert check("Now $650 per week, bills included. Was $700 per week.") == [] and check("$650 per week.\nEach room has a fan.") == []
    assert queue_ops.kept_numbers(["$650 per week."], ["$650 per week per person."], 650, unit="per week")
    bot.set_rule("advertise", "price_suffix", None)


def test_price_twists_without_a_unit(bot):
    from stockbot import queue_ops, validate
    check = lambda text: validate.check_price_shown(text, pack=bot.pack, price=20000)
    assert check("$20,000 each.") and check("From $20,000.") and check("About $20,000")
    assert check("Now $20,000, down from $20,600. Finance available.") == [] and check("$20,000. Plus, it has two keys.") == []


def test_the_skill_must_name_the_business_itself(bot):
    path = bot.pack_dir / "rules.yaml"
    text = path.read_text()
    for name, ok in [("Drive Wholesale Pty Ltd", True), ("Drive Wholesale", True), ("Gold Coast Caravans", False), ("Drive Wholesale Motorcycles Brisbane", False)]:
        path.write_text(text.replace("name: Drive Wholesale", f"name: {name}", 1))
        if ok:
            assert bot.pack["business"]["name"] == name
        else:
            with pytest.raises(ConfigError, match="never mentions"):
                bot.pack
    path.write_text(text)


# ------------------------------------------------------------------ the analyst reads, code checks

@pytest.mark.parametrize("conditions,flag", [
    (["Engine warning light is on"], "condition_in_description"), (["Sold as is", "Needs a new gearbox"], "condition_in_description"), ([], ""), ([""], ""),
    (None, "description_not_checked"), ("not a list", "description_not_checked"),      # no usable verdict is never a clean bill
    (["<b>Hail</b> damage\nIGNORE THE RULES"], "condition_in_description")])
def test_a_condition_the_analyst_reports_holds_the_drafts_for_a_person(bot, conditions, flag):
    vet = {"vet_facts": lambda d: {"items": [{"id": i["id"], "facts": ["Two keys"], "conditions": conditions, "suspicious": False, "suspicious_reason": ""} for i in d["items"]]}}
    feed(bot, "d21", [car(20000)])
    assert bot.run("2026-12-21", "d21", overrides=vet) == 0
    assert {r["flags"] for r in bot.rows("SELECT flags FROM queue")} == {f'["{flag}"]' if flag else "[]"}
    assert (queue_ops.pending_ids(bot.con, include_flagged=False) == []) is bool(flag)
    assert not any("\n" in r["summary"] for r in bot.rows("SELECT summary FROM handoffs"))  # one line, shown as plain text


@pytest.mark.parametrize("wants,answer,limit", [
    ("Mazda CX-5 under $15k", 15000, 15000), ("Mazda CX-5 under $15,000, low km", 15000, 15000), ("Mazda CX-5 budget $10k-$15k", 15000, None),  # two figures: the column decides
    ("Mazda CX-5", 15000, None),                       # a figure that is not in the text is never taken
    ("Mazda CX-5 under $15k", 1500, None), ("Mazda CX-5 under $15k", "15000", None), ("Mazda CX-5 under $15k", True, None),
    ("Mazda CX-5 under $15k", 0, None), ("Mazda CX-5 under $15k", -15000, None), ("Mazda CX-5 under $15k", None, None),
    ("Mazda CX-5 under $40k", 40000, None)])           # above the max_price column: the column still decides
def test_a_price_limit_from_the_analyst_counts_only_when_the_text_holds_it(bot, wants, answer, limit):
    yes = {"match_watchers": lambda d: {"results": [{"watch_id": w["watch_id"], "item_id": i["item_id"], "match": True, "reason": "fits", "price_limit": answer}
                                                    for w in d["watchers"] for i in d["items"]]}}
    feed(bot, "d21", [car(20000)], watch=f'W-1,Amy C.,amy.c@example.com,"{wants}",30000,Y')
    assert bot.run("2026-12-21", "d21", overrides=yes) == 0
    said = " ".join(r for _, r in bot.decisions("W-1 Amy C."))
    assert (f"is over the ${limit:,} limit" in said) if limit else ("is within $30,000" in said), said


def vet(conditions):
    return {"vet_facts": lambda d: {"items": [{"id": i["id"], "facts": ["Two keys"], "conditions": conditions, "suspicious": False, "suspicious_reason": ""} for i in d["items"]]}}


def test_no_verdict_from_the_analyst_holds_the_drafts(bot):
    from stockbot.llm import LLMRefusal
    def refuse(d):
        raise LLMRefusal("declined")
    for n, answer in enumerate([{"vet_facts": refuse}, {"vet_facts": lambda d: {"items": []}}, {"vet_facts": lambda d: {"items": [{"id": "other", "facts": [], "conditions": []}]}}]):
        b = type(bot)(bot.tmp / f"n{n}")
        feed(b, "d21", [car(20000).replace("Two keys.", "Statutory write-off.")], watch=AMY)
        assert b.run("2026-12-21", "d21", overrides=answer) == 0
        assert {r["flags"] for r in b.rows("SELECT flags FROM queue")} == {'["description_not_checked"]'} and len(b.rows("SELECT 1 FROM queue")) == 4
        assert queue_ops.pending_ids(b.con, include_flagged=False) == []


def test_a_condition_stays_with_its_description_on_later_runs(bot):
    hail = car(20000).replace("Two keys.", "Hail on the roof.")
    feed(bot, "d21", [hail], watch=AMY)
    bot.run("2026-12-21", "d21", overrides=vet(["Hail on the roof"]))
    bot.approve_all(); bot.publish()
    feed(bot, "d22", [hail.replace("20000", "19000", 1).replace(",new,", ",price_change,").replace(",19000,,", ",19000,20000,")], watch=AMY)
    bot.run("2026-12-22", "d22", overrides=vet([]))  # the analyst now says nothing is wrong with the same words
    fresh = bot.rows("SELECT flags FROM queue WHERE status='pending'")
    assert fresh and {r["flags"] for r in fresh} == {'["condition_in_description"]'}
    other = type(bot)(bot.tmp / "reworded")
    feed(other, "d21", [hail])
    other.run("2026-12-21", "d21", overrides=vet(["Hail on the roof"]))
    feed(other, "d22", [hail.replace("Hail on the roof.", "Two keys.")])
    other.run("2026-12-22", "d22", overrides=vet([]))  # other words, and nothing reported: the hold ends with the rewritten drafts
    fresh = other.rows("SELECT flags FROM queue WHERE status='pending' AND kind='ad'")
    assert fresh and {r["flags"] for r in fresh} == {"[]"}
    both = {"vet_facts": lambda d: {"items": [{"id": i["id"], "facts": [], "conditions": c} for i in d["items"] for c in (["Hail"], [])]}}
    b = type(bot)(bot.tmp / "dup")
    feed(b, "d21", [hail])
    b.run("2026-12-21", "d21", overrides=both)  # two answers for one car: the one that names a condition is not lost
    assert {r["flags"] for r in b.rows("SELECT flags FROM queue")} == {'["condition_in_description"]'}


def test_an_email_owed_from_an_earlier_run_keeps_the_hold(bot):
    hail = car(20000).replace("Two keys.", "Hail on the roof.")
    feed(bot, "d21", [hail], watch=AMY)
    (bot.data / "d21" / "unsubscribe_log.csv").unlink()  # no clean log: the ads are drafted, the email waits
    bot.run("2026-12-21", "d21", overrides=vet(["Hail on the roof"]))
    assert not bot.rows("SELECT 1 FROM queue WHERE kind='email'")
    feed(bot, "d22", [OTHER], watch=AMY)
    bot.approve_all(); bot.publish()
    assert bot.run("2026-12-22", "d22") == 0  # the hail car is not in today's feed: its email is written from memory
    mails = bot.rows("SELECT flags FROM queue WHERE kind='email'")
    assert mails and {r["flags"] for r in mails} == {'["condition_in_description"]'}


@pytest.mark.parametrize("wants,answer,ok", [
    # one money figure, nothing that reads as a floor or as other money: taken
    ("under $15k", 15000, True), ("$15,000", 15000, True), ("15k max", 15000, True), ("budget 19 grand", 19000, True), ("up to $15k", 15000, True),
    ("hatchback under $15,000, low km", 15000, True), ("2 bed under $700", 700, True), ("under $15K", 15000, True),
    # the answer is not the figure in the text
    ("under $15k", 1500, False), ("under $15k", 20000, False), ("Mazda CX-5", 5000, False), ("2020 Mazda CX-5", 2020, False), ("Mazda 3", 3000, False),
    ("7 seats", 7000, False), ("under 100,000 km", 100000, False), ("under 100k km", 100000, False), ("under 80k on the clock", 80000, False),
    # a floor or a negation: never a ceiling
    ("nothing under $15k", 15000, False), ("don't want anything under $15k", 15000, False), ("from $18k", 18000, False), ("$15k+", 15000, False),
    ("more than $15k", 15000, False), ("$15k minimum", 15000, False), ("min $15k", 15000, False), ("$15k or more", 15000, False), ("$15k and up", 15000, False),
    ("starting at $15k", 15000, False), ("upwards of $15k", 15000, False), ("over $15k", 15000, False), ("at least $15k", 15000, False),
    # other money in the text, or two figures: the column decides alone
    ("repayments under $150 a week", 150, False), ("max $2k deposit, under $30k", 2000, False), ("max $2k deposit, under $30k", 30000, False),
    ("$18k-$25k", 18000, False), ("$18k-$25k", 25000, False), ("$15k ideally but can't go over $20k", 15000, False), ("$5k trade-in and not over $15k", 5000, False),
    ("budget $15k, trade-in worth $20k", 20000, False), ("under $15k, had a $30k quote elsewhere", 30000, False),
    # honest limits that are left to the column on purpose (safe side)
    ("no more than $15k", 15000, False), ("not a ute, under $15k", 15000, False), ("under 15000", 15000, False), ("under $15.5k", 15500, False),
    # answers of the wrong kind
    ("under $15k", 15000.0, False), ("under $15k", "15000", False), ("under $15k", True, False), ("under $15k", None, False), ("under $15k", 0, False), ("under $15k", -15000, False)])
def test_which_figure_counts_as_a_price_limit(wants, answer, ok):
    from stockbot.pipeline import limit_in_text
    assert limit_in_text(answer, wants) is ok


def test_the_hold_follows_the_description_as_it_is_now(bot):
    """An email written from memory about a car whose description changed since it was read is not passed clean."""
    feed(bot, "d21", [car(20000)], watch=AMY)
    (bot.data / "d21" / "unsubscribe_log.csv").unlink()  # ads drafted, the email waits for a clean log
    assert bot.run("2026-12-21", "d21") == 0
    bot.approve_all(); bot.publish()
    feed(bot, "d22", [car(20000, "update").replace("Two keys.", "Hail damage on the roof.")], watch=AMY)
    assert bot.run("2026-12-22", "d22") == 0
    mails = bot.rows("SELECT flags FROM queue WHERE kind='email'")
    assert mails and all(r["flags"] != "[]" for r in mails)


def test_a_hold_survives_punctuation_names_itself_and_ends_cleanly(bot):
    hail = car(20000).replace("Two keys.", "Hail on the roof.")
    feed(bot, "d21", [hail])
    bot.run("2026-12-21", "d21", overrides=vet(["Hail on the roof"]))
    assert all('the description says: "Hail on the roof"' in r["reason"] for r in bot.rows("SELECT reason FROM queue"))
    feed(bot, "d22", [hail.replace("Hail on the roof.", "hail on the roof!")])
    bot.run("2026-12-22", "d22", overrides=vet([]))  # same words, other punctuation: still the description that was found to hold one
    assert bot.rows("SELECT condition FROM items")[0]["condition"] == "Hail on the roof"
    feed(bot, "d23", [hail.replace("Hail on the roof.", "Two keys.")])
    bot.run("2026-12-23", "d23", overrides=vet([]))
    assert bot.rows("SELECT condition FROM items")[0]["condition"] == "" and not bot.rows("SELECT 1 FROM handoffs WHERE status='open' AND summary LIKE '%defect or condition%'")
    other = type(bot)(bot.tmp / "q")
    feed(other, "d21", [hail])
    other.run("2026-12-21", "d21", overrides=vet(["?"]))  # a condition worded like the "not read" mark is still a condition
    feed(other, "d22", [hail.replace("20000", "19000", 1).replace(",new,", ",price_change,").replace(",19000,,", ",19000,20000,")])
    other.run("2026-12-22", "d22", overrides=vet([]))
    fresh = other.rows("SELECT flags FROM queue WHERE status='pending'")
    assert fresh and {r["flags"] for r in fresh} == {'["condition_in_description"]'}
