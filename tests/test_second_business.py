"""The same code on a second, invented business with other files, columns, statuses, channels and thresholds,
and what happens when the rules change between runs."""
import shutil

import pytest
import yaml

from stockbot.pack import ROOT, ConfigError, load_pack

from test_edge_cases import car, go

EXAMPLE = ROOT / "examples" / "tidewater-caravans"


@pytest.fixture
def van(bot):
    shutil.rmtree(bot.pack_dir)
    shutil.copytree(EXAMPLE / "pack", bot.pack_dir)
    shutil.rmtree(bot.data)
    bot.data.mkdir()
    for day in ("day1", "day2"):
        shutil.copytree(EXAMPLE / day, bot.data / day)
    return bot


def reasons(bot, subject):
    return " | ".join(f"{a}: {r}" for a, r in bot.decisions(subject))


def test_second_business_day1_follows_its_own_rules(van):
    assert van.day1() == 0
    ads = van.rows("SELECT * FROM queue WHERE kind='ad'")
    assert len(ads) == 15 and {a["channel"] for a in ads} == {"gumtree", "facebook", "google_ad"}
    assert all("Tidewater Caravans, Ballina. LMD 20045" in a["payload"] for a in ads)
    assert "$1,000 meets the $1,000 threshold" in reasons(van, "T-188")       # exactly on its own threshold
    assert "is under $1,000" in reasons(van, "T-190")                          # $950: not re-advertised
    assert "2 photos, needs at least 4" in reasons(van, "T-203")
    assert "not marked TBA" in reasons(van, "T-208")
    assert "'on_hold' is never advertised" in reasons(van, "T-205")
    assert "Price on request" in reasons(van, "T-204")
    assert "duplicate row" in reasons(van, "T-201")
    assert "needs 'yes'" in reasons(van, "L-3 Olive R.")
    assert "caravan" in reasons(van, "L-1 Mia K.") and " car " not in reasons(van, "L-1 Mia K.")
    assert "69,990" not in " ".join(a["payload"] for a in ads) and "water damage" not in " ".join(a["payload"] for a in ads)


def test_second_business_day2_and_missing_feed(van):
    van.day1()
    van.approve_all()
    van.publish()
    assert van.day2() == 0
    handoffs = {h["ref"]: h for h in van.rows("SELECT * FROM handoffs WHERE kind='reply'")}
    assert handoffs["T-201"]["owner"] == "Priya"
    assert van.rows("SELECT 1 FROM suppression WHERE email='noah.p@example.com'")
    email = van.rows("SELECT * FROM queue WHERE kind='email' AND status='pending'")
    assert [e["recipient"] for e in email] == ["ruby.v@example.com"]          # matched on a fact ("bunks"), not only the name
    assert "(25 ft, 5 berths): $71,990." in email[0]["payload"]                 # detail labels from the pack, not column names
    assert not van.rows("SELECT 1 FROM ads WHERE item_id='T-207' AND status='live'")
    (van.data / "day2" / "inventory.csv").unlink()
    before = van.db_path.read_bytes()
    assert van.run("2026-12-23", "day2") == 2 and van.db_path.read_bytes() == before


def test_reply_categories_and_sold_category_come_from_the_pack(van):
    pack = load_pack(van.pack_dir)
    assert "sold_item_enquiry" in pack.categories and pack.noun == "caravan"
    from stockbot import roles
    prompt = roles.classify_system(pack)
    assert "- delivery_question: asks about delivery or towing." in prompt and "sold_car_enquiry" not in prompt
    assert roles.classify_schema(pack)["properties"]["replies"]["items"]["properties"]["category"]["enum"] == pack.categories


def test_columns_can_be_renamed_per_file(bot):
    folder = bot.data / "odd"
    folder.mkdir()
    (folder / "stock_feed.csv").write_text(
        "ref,feed_event,year,make,model,variant,km,price,old_price,pics,status,description\n20001,new,2020,Mazda,CX-5,Maxx,50000,20000,,12,available,Two keys.\n")
    (folder / "unsubscribe_log.csv").write_text("address\nzed@example.com\n")
    path = bot.pack_dir / "rules.yaml"
    rules = yaml.safe_load(path.read_text())
    rules["rename"] = {"feed": {"ref": "stock_no", "pics": "photos"}, "unsubscribe_log": {"address": "email"}}
    path.write_text(yaml.safe_dump(rules))
    assert bot.run("2026-12-21", "odd") == 0
    assert len(bot.rows("SELECT 1 FROM queue WHERE kind='ad'")) == 3 and bot.rows("SELECT 1 FROM suppression WHERE email='zed@example.com'")


def change(bot, fn):
    path = bot.pack_dir / "rules.yaml"
    rules = yaml.safe_load(path.read_text())
    fn(rules)
    path.write_text(yaml.safe_dump(rules))


def test_rule_change_after_approval_is_caught_at_publish_and_rewritten(bot):
    go(bot, "2026-12-21", [car(20000)], publish=False)
    bot.approve_all()
    change(bot, lambda r: r["business"].update(footer="Drive Wholesale, Arundel QLD. Dealer licence 3337856"))
    result = bot.publish()
    assert result["published"] == 0 and len(result["withdrawn"]) == 3 and "the rules changed" in result["withdrawn"][0][1]
    assert bot.outbox() == []
    go(bot, "2026-12-22", ["20002,new,2019,Kia,Rio,S,60000,15000,,12,available,Tidy."], publish=False)
    again = bot.rows("SELECT * FROM queue WHERE status='pending' AND payload LIKE '%20001%'")
    assert len(again) == 3 and all("Dealer licence 3337856" in a["payload"] for a in again)


@pytest.mark.parametrize("edit, word", [
    (lambda r: r["channels"]["meta_ad"]["fields"].update(headline=8), "limit is 8"),
    (lambda r: r["channels"].pop("instagram"), "no longer list the channel"),
    (lambda r: r["advertise"].update(min_photos=20), "at least 20"),
    (lambda r: r["copy"]["banned_patterns"].append(r"\bkeys\b"), "do not allow"),
])
def test_pending_drafts_from_before_a_rule_change_are_withdrawn_by_the_next_run(bot, edit, word):
    go(bot, "2026-12-21", [car(20000)], publish=False)
    change(bot, edit)
    go(bot, "2026-12-22", ["20002,new,2019,Kia,Rio,S,60000,15000,,12,available,Tidy."], publish=False)
    notes = [r["note"] for r in bot.rows("SELECT note FROM queue WHERE status='withdrawn'")]
    assert notes and any(word in n for n in notes)
    for row in bot.rows("SELECT * FROM queue WHERE status='pending' AND kind='ad'"):
        assert row["channel"] in bot.pack["channels"]


def test_unchanged_rules_withdraw_nothing(bot):
    bot.day1()
    bot.day2()
    assert not bot.rows("SELECT 1 FROM queue WHERE note LIKE '%the rules changed%'")


@pytest.mark.parametrize("edit", [
    lambda r: r["business"].update(footer="Drive Wholesale, " + "x" * 120),
    lambda r: r["channels"]["meta_ad"].update(footer_field="nope"),
    lambda r: r["replies"].update(categories=["price_negotiation"]),
])
def test_a_rules_file_that_cannot_work_is_refused_at_load(bot, edit):
    change(bot, edit)
    with pytest.raises(ConfigError):
        load_pack(bot.pack_dir)
