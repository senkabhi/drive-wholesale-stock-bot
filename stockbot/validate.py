"""Checks on text, all in plain code. The model's output never bypasses these."""
from __future__ import annotations

import re

from .ingest import clean_value
from .pack import Pack

EMOJI = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\u2190-\u21FF\u2300-\u23FF]")

MONEY = re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)\s?(k\b)?", re.IGNORECASE)
NUMBER = re.compile(r"\d[\d,]*\d|\d")
WORD = re.compile(r"[a-z0-9]+")
ALLOWED_PUNCTUATION = set("\u2019\u2018\u201c\u201d\u2013\u2014\u2026\u2022\u00b7\u00b0")
HASHTAG = re.compile(r"^#[A-Za-z0-9_]+$")


def money(value: int) -> str:
    return f"${value:,}"


def price_in_doubt(pack, price, ok_price) -> bool:
    """A price far below the last one that was not in doubt is more often a typo than a sale. Nothing may quote it,
    in an ad or an email, until a person accepts it. One rule, used by the run and again at publish time."""
    limit = pack["advertise"].get("max_price_drop_percent")
    limit = limit if isinstance(limit, (int, float)) and not isinstance(limit, bool) else 100
    price = int(price) if str(price if price is not None else "").isdigit() else None
    return price is not None and ok_price is not None and (ok_price - price) * 100 > ok_price * limit


def model_text(value, keep_newlines: bool = True) -> str:
    """Text returned by a model is cleaned exactly like text from a CSV before any check sees it."""
    text = clean_value(value if isinstance(value, str) else "", keep_newlines=keep_newlines)
    return re.sub(r"\n[ \t]*\n([ \t]*\n)+", "\n\n", text)  # no padding that pushes the dealer line or the car list out of sight


def plain_script(text: str) -> bool:
    """Latin letters only. Cyrillic or Greek look-alikes (a Cyrillic 'a' in "accident") are not folded by NFKC, so text
    that mixes scripts is not trusted as a name or a fact."""
    return all(ord(ch) < 0x250 or ch in ALLOWED_PUNCTUATION for ch in text or "")


SPACED = re.compile(r"(?<![A-Za-z])(?:[A-Za-z][^A-Za-z0-9]{1,8}){3,}[A-Za-z](?![A-Za-z])")


def check_number_use(text: str, rules: dict[str, list[dict]]) -> list[str]:
    """A number from the data may appear only as what it is: the price after "$", the kilometres next to "km", the year
    not as a price or a distance. Otherwise a model could reuse the odometer reading as a price or the year as the
    kilometres. `rules` maps a number to the contexts it may stand in (before / after / not_before / not_after, each a
    pattern); one context must fit each time the number appears."""
    def fits(rule: dict, head: str, tail: str) -> bool:
        if rule.get("before") and not re.search(f"(?:{rule['before']})\\Z", head, re.IGNORECASE):
            return False
        if rule.get("after") and not re.match(rule["after"], tail, re.IGNORECASE):
            return False
        if rule.get("not_before") and re.search(f"(?:{rule['not_before']})\\Z", head, re.IGNORECASE):
            return False
        return not (rule.get("not_after") and re.match(rule["not_after"], tail, re.IGNORECASE))

    problems = []
    plain = re.sub(r"#\w+", " ", text)
    for hit in NUMBER.finditer(plain):
        options = rules.get(hit.group(0).replace(",", ""))
        if options and not any(fits(rule, plain[:hit.start()], plain[hit.end():]) for rule in options):
            problems.append(f"the number {hit.group(0)} is used as something other than what it is in the data")
    return problems[:3]


def number_rules(pack: Pack, row: dict, prices, facts=()) -> dict[str, list[dict]]:
    """Where each number from an item's data may stand in copy (see check_number_use): a price after "$", and whatever
    the rules file says for fields such as the year or the kilometres."""
    feed = pack["feed"]
    contexts = feed.get("number_contexts", {})
    rules: dict[str, list[dict]] = {}
    for value in prices:
        rules.setdefault(str(value), []).append({"before": r"\$\s?"})
    free = numbers_in(" ".join([*facts, *(str(row.get(f, "")) for f in feed["title_fields"] if f not in contexts)]))
    for field, options in contexts.items():
        value = str(row.get(field, ""))
        if value.isdigit() and len(value) >= 3 and value not in free:
            parts = feed["title_fields"]
            after = str(row.get(parts[parts.index(field) + 1], "")).split(" ")[0] if field in parts[:-1] else ""
            for option in as_list(options):
                if isinstance(option, dict) and (after or "{next}" not in str(option)):
                    rules.setdefault(value, []).append({k: str(v).replace("{next}", re.escape(after)) for k, v in option.items()})
    return rules


def as_dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def as_list(value) -> list:
    return value if isinstance(value, list) else []


BEFORE_OLD = r"(was|were|from|previously|down from|reduced from)\s+"


def check_price_drop_wording(text: str, old: int, new: int) -> list[str]:
    """On a price drop two figures are allowed. The old one may appear only as "was $OLD" (or from / previously)."""
    old_text, new_text = re.escape(money(old)), re.escape(money(new))
    problems = []
    if len(re.findall(old_text, text)) != len(re.findall(BEFORE_OLD + old_text, text, re.IGNORECASE)):
        problems.append(f"the old price {money(old)} may only appear as 'was {money(old)}'")
    if re.search(BEFORE_OLD + new_text, text, re.IGNORECASE) or re.search(rf"\bold price\W*{new_text}", text, re.IGNORECASE):
        problems.append(f"old and new price look swapped: the price is now {money(new)}, it was {money(old)}")
    return problems


def clean_description(text: str, pack: Pack) -> tuple[str, str | None]:
    """Cuts a description at the first sentence that reads like an instruction.

    Returns (safe text, the suspicious remainder or None).
    """
    markers = pack.patterns("copy", "injection_markers")
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    for index, sentence in enumerate(sentences):
        if any(m.search(sentence) for m in markers):
            return " ".join(sentences[:index]).strip(), " ".join(sentences[index:]).strip()
    return text.strip(), None


def looks_like_instruction(text: str, pack: Pack) -> bool:
    return any(m.search(text or "") for m in pack.patterns("copy", "injection_markers"))


def _norm(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", (text or "").lower()))


# A clause with one of these may still govern the clauses after it: "No rego, RWC or books", "Comes without spare key, service history".
NEGATIONS = {"no", "not", "never", "without", "missing", "needs", "need", "lacks", "lost", "minus", "zero", "nil",
             "doesnt", "isnt", "hasnt", "wasnt", "dont", "cant", "wont", "didnt", "arent", "couldnt",
             "excludes", "excluding", "excl", "expired", "requires", "require", "lacking", "neither", "nor", "none",
             "havent", "hadnt", "werent", "wouldnt", "shouldnt", "cannot", "unable", "nothing", "unavailable", "removed", "absent", "awaiting",
             "extra", "optional"}
# Only a negation that opens its clause ("No rego, …", "Comes without a spare key, …") leaves the clauses before it alone.
OPENERS = {"no", "never", "without", "needs", "need", "lacks", "missing", "cannot", "doesnt", "isnt", "hasnt", "wasnt", "dont", "cant", "wont",
           "didnt", "arent", "couldnt", "havent", "hadnt", "werent", "wouldnt", "shouldnt", "excludes", "excluding", "excl", "requires", "require"}
HELPERS = {"comes", "sold", "does", "is", "has", "was", "did", "it", "car", "vehicle", "currently", "been"}
# Complete in themselves: they say nothing about the clauses around them ("No accidents, one owner, two keys").
STANDALONE = {"no accidents", "never smoked in", "never missed a service", "nothing to spend", "no rust", "no leaks", "never been in an accident", "non smoker"}
ABBREVIATIONS = re.compile(r"\b(incl|excl|exp|approx|reg|inc|est|yrs?|mths?)\.", re.IGNORECASE)  # their full stop ends no sentence


def clauses(text: str) -> list[str]:
    """The sentences of a description, for naming what the copy leaves out."""
    text = ABBREVIATIONS.sub(r"\1", text or "")
    return [c.strip(" .!;") for c in re.split(r"(?<=[!;?])\s+|(?<=\.)\s+(?![a-z])|\n+", text) if _norm(c)]


def grounded(fact: str, source: str) -> bool:
    """A fact is grounded only when it is, word for word, a whole clause or sentence of the safe source text.

    "One owner" is not grounded in "Not one owner, ex-rental": the clause there is "not one owner".
    """
    wanted = _norm(fact)
    if not wanted:
        return False
    source = ABBREVIATIONS.sub(r"\1", source or "")
    for sentence in re.split(r"(?<=[!;])\s+|(?<=\.)\s+(?![a-z])|\n+", source):  # "2.0L turbo" stays one piece
        raw = [c for c in re.split(r",(?!\d{3}\b)", sentence) if _norm(c)]  # "88,500 km" is one number, not two clauses
        clauses = [_norm(c) for c in raw]
        # "No rego, RWC or service books": the later clauses are still under the "no", so only the whole start counts.
        words = [_norm(re.sub(r"['’`ʼ]", "", c)).split(" ") for c in raw]
        first = next((i for i, w in enumerate(words) if NEGATIONS & set(w) and " ".join(w) not in STANDALONE), None)
        # "Log books, spare key, tow bar not included": a negation late in its clause reaches back, so only the whole stretch counts.
        opens = first is not None and (words[first][0] in OPENERS or (words[first][0] in HELPERS and words[first][1:2] and words[first][1] in OPENERS))
        back = first is not None and not opens
        last = len(clauses) - 1 if first is None else first
        for start in range(1 if back else last + 1):  # a clause after a negated one is not a fact on its own
            for end in range(start + 1, len(clauses) + 1):
                if (not back or end > first) and " ".join(clauses[start:end]) == wanted:
                    return True
    return False


def unexpected_characters(text: str, source: str = "") -> list[str]:
    """Outgoing text is plain ASCII plus a little punctuation, emojis (counted elsewhere) and characters the data itself holds."""
    bad = sorted({ch for ch in text if not (ch == "\n" or " " <= ch <= "~" or ch in ALLOWED_PUNCTUATION or EMOJI.match(ch)
                                            or (ch in source and ord(ch) < 0x250))})
    return [f"unexpected character U+{ord(ch):04X}" for ch in bad[:3]]


def numbers_in(text: str) -> set[str]:
    return {n.replace(",", "") for n in NUMBER.findall(text or "")}


def money_in(text: str) -> list[int]:
    found = []
    for digits, k in MONEY.findall(text or ""):
        value = float(digits.replace(",", ""))
        found.append(int(value * 1000) if k else int(value))
    return found


SOFT = "unverified wording"


def words_in(text: str) -> list[str]:
    return re.findall(r"[a-z]+", (text or "").lower().replace("\u2019", "'").replace("'", ""))


def known_words(pack: Pack, source: str) -> set[str] | None:
    """The house vocabulary plus the words of the item's own data. None when the pack has no vocabulary (check off)."""
    raw = pack["copy"].get("vocabulary") or ""
    vocab = set(words_in(" ".join(raw) if isinstance(raw, list) else str(raw)))
    if not vocab:
        return None
    return vocab | set(words_in(source)) | set(words_in(pack["advertise"]["poa_text"])) | set(words_in(str(pack["advertise"].get("price_suffix") or "")))


def ungrounded(text: str, pack: Pack, source: str, allowed_numbers: set[str], phrases=()) -> list[str]:
    """Words and small numbers that are neither in the item's data nor in the house vocabulary.

    A feature, a history claim or a contact detail needs words the data does not hold, so this is what catches an
    invented one that no banned pattern foresaw.
    """
    known = known_words(pack, source)
    if known is None:
        return []
    plain = re.sub(r"#\w+", " ", text)
    # Whole phrases that are fine although one of their words alone is not ("new in stock", but not "like new"),
    # and the watcher's own request quoted exactly.
    for phrase in [pack.footer, *pack["copy"].get("vocabulary_phrases", []), *phrases]:
        if phrase.strip():
            plain = re.sub(rf"(?<![A-Za-z0-9]){re.escape(phrase.strip())}(?![A-Za-z0-9])", " ", plain, flags=re.IGNORECASE)
    unknown = [w for w in dict.fromkeys(words_in(plain))
               if len(w) > 1 and w not in known and not (w.endswith("s") and w[:-1] in known)]
    unknown += sorted(n for n in numbers_in(plain) if len(n) < 3 and n not in allowed_numbers)
    return unknown


def hashtag_ok(tag: str, known: set[str], numbers: set[str]) -> bool:
    """A hashtag must split into known words and numbers from the data: #mazdacx3 yes, #noaccidents no."""
    body = tag.lstrip("#").lower()
    reach = [True] + [False] * len(body)
    for start in range(len(body)):
        if reach[start]:
            for end in range(start + 1, len(body) + 1):
                piece = body[start:end]
                if piece == "_" or (piece.isdigit() and piece in numbers) or (len(piece) >= 2 and piece in known):
                    reach[end] = True
    return reach[-1]


def banned_hits(text: str, pack: Pack, names=()) -> list[str]:
    """Banned wording in a text. Hashtags and CamelCase are opened up first (#NoAccidents -> No Accidents), the few
    phrases the skill allows are taken out, and so is the item's own make, model or variant where it appears whole
    (Jeep Grand Cherokee). Those fields are checked on their own when the feed is read."""
    opened = text
    for name in sorted({n for n in names if len(n) >= 2}, key=len, reverse=True):
        opened = re.sub(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", " ", opened, flags=re.IGNORECASE)
    opened = re.sub(r"(?<=[a-z]{2})(?=[A-Z])|_", " ", opened)
    for phrase in pack["copy"].get("allowed_phrases", []):
        opened = re.sub(re.escape(phrase), " ", opened, flags=re.IGNORECASE)
    hits: list[str] = []
    # A word such as "grand" is banned as price slang but is also part of real model names: where the item's own
    # name holds it, the bare word passes ("Jeep Grand"), while "39 grand" is caught by its own pattern.
    in_name = {w.lower() for w in pack["feed"].get("name_words_allowed", [])} & set(words_in(" ".join(names)))
    for pattern in pack.patterns("copy", "banned_patterns"):
        for hit in pattern.finditer(opened):
            found = hit.group(0).strip()
            if found and found.lower() not in in_name and found.lower() not in [h.lower() for h in hits]:
                hits.append(found)
    return hits


def check_text(text: str, *, pack: Pack, allowed_prices: set[int], allowed_numbers: set[str], source: str = "", names=(), phrases=()) -> list[str]:
    """Rule checks that apply to any piece of outgoing text. `source` is the item's own data (title, facts, name);
    `names` are its make, model and variant."""
    problems = unexpected_characters(text, source)
    problems += [f"banned wording: '{hit}'" for hit in banned_hits(text, pack, names)[:4]]
    spaced = [m.group(0) for m in SPACED.finditer(text) if m.group(0).lower() not in source.lower()]
    if spaced:  # "N o  a c c i d e n t s" hides a word from every other check
        problems.append(f"letters are spaced out: '{spaced[0][:40]}'")
        joined = re.sub(r"[\s.\-_*]+", "", " ".join(spaced))
        problems += [f"banned wording (spaced out): '{hit}'" for hit in banned_hits(joined, pack)[:2]]
    for value in money_in(text):
        if value not in allowed_prices:
            problems.append(f"dollar figure {money(value)} is not a price from the feed")
    for number in numbers_in(text):
        if len(number) >= 3 and number not in allowed_numbers:
            problems.append(f"number {number} does not come from the data")
    if any(looks_like_instruction(sentence, pack) for sentence in re.split(r"(?<=[.!?])\s+|\n+", text)):
        problems.append("text repeats instruction-like wording from the data")
    unknown = ungrounded(text, pack, source, allowed_numbers, phrases)
    if unknown:
        problems.append(f"{SOFT} (not in the item's data or the allowed wording): {', '.join(unknown[:12])}")
    return problems


def breaks_rules(pack: Pack, kind: str, channel: str | None, payload: dict, item_data: dict | None = None) -> str | None:
    """Why a stored draft no longer fits the rules as they stand now, or None. Rules can change between the run that
    wrote a draft and the moment it is approved or published; what was right then is checked again against today's file."""
    footer = pack.footer
    if kind == "ad":
        spec = pack["channels"].get(channel or "")
        if not spec:
            return f"the rules no longer list the channel '{channel}'"
        fields = as_dict(payload.get("fields"))
        for name, limit in spec["fields"].items():
            text = str(fields.get(name) or "")
            if not text:
                return f"{channel}.{name} is required by the rules and this draft has none"
            if len(text) > limit:
                return f"{channel}.{name} is {len(text)} characters and the limit is {limit}"
        if str(fields.get(spec["footer_field"], "")).count(footer) != 1:
            return f"the draft does not carry the business line as the rules give it ('{footer}')"
        whole = " ".join(str(v) for v in fields.values())
        if spec.get("max_hashtags") is not None and len(re.findall(r"#\w", whole)) > spec["max_hashtags"]:
            return f"{channel} has more hashtags than the limit of {spec['max_hashtags']}"
        if spec.get("max_emojis") is not None and len(EMOJI.findall(whole)) > spec["max_emojis"]:
            return f"{channel} has more emojis than the limit of {spec['max_emojis']}"
        data = item_data or {}
        names = [str(data.get(f, "")) for f in pack["feed"]["title_fields"] if data.get(f)]
        hits = banned_hits(whole.replace(footer, " "), pack, names)
        if hits:
            return f"wording the rules do not allow: '{hits[0]}'"
        photos = str(data.get(pack["feed"]["photos"], "")) if pack["feed"]["photos"] else ""
        if photos.isdigit() and int(photos) < pack["advertise"]["min_photos"]:
            return f"{photos} photos, and the rules need at least {pack['advertise']['min_photos']}"
    elif kind == "email":
        rules, body = pack["email"], str(payload.get("body") or "")
        if body.count(footer) != 1:
            return f"the email does not carry the business line as the rules give it ('{footer}')"
        if body.count(rules["unsubscribe_line"]) != 1:
            return "the email does not carry the unsubscribe line as the rules give it"
        if len(str(payload.get("subject") or "")) > rules["subject_max"] or len(body) > rules["body_max"]:
            return "the email is longer than the rules allow"
    return None


def is_soft(problem: str) -> bool:
    return SOFT in problem


def shown(pack: Pack, price: int) -> str:
    """A price as copy shows it: the amount, and the unit the business sells by when it has one ('$650 per week')."""
    suffix = str(pack["advertise"].get("price_suffix") or "").strip()
    return f"{money(price)} {suffix}" if suffix else money(price)


def check_price_shown(text: str, *, pack: Pack, price: int | None) -> list[str]:
    poa_text = pack["advertise"]["poa_text"]
    if price is None:
        problems = []
        if poa_text.lower() not in text.lower():
            problems.append(f"no price is known, so the copy must say '{poa_text}'")
        if money_in(text):
            problems.append("no price is known, so the copy must show no dollar figure")
        return problems
    if money(price) not in text:
        return [f"the price {money(price)} must be shown exactly"]
    suffix = str(pack["advertise"].get("price_suffix") or "").split()
    if suffix:  # every dollar figure carries the unit, word for word: "$650 per weekend" or a bare "$650" beside a good one does not pass
        unit = r"[ \t\u00a0]+" + r"[ \t\u00a0]+".join(re.escape(word) for word in suffix) + r"(?![A-Za-z])"  # same line: a title may not leave it to the description
        for figure in re.finditer(r"\$\s?\d[\d,]*", text):
            if not re.match(unit, text[figure.end():], re.IGNORECASE):
                return [f"every price must be shown with its unit, as '{shown(pack, price)}'"]
    unit = r"(?:[ \t\u00a0]+" + r"[ \t\u00a0]+".join(re.escape(word) for word in suffix) + r"(?![A-Za-z]))?+" if suffix else ""
    twist = re.search(rf"\b(from|about|around|approx|approximately|starting(?: at)?|roughly)\s+{re.escape(money(price))}(?!,?\d)"
                      rf"|{re.escape(money(price))}(?!,?\d){unit}[^A-Za-z0-9$.!?\n]*(each|per|plus|upwards|onwards|and up)\b", text, re.IGNORECASE)
    if twist:
        return [f"'{(twist.group(1) or twist.group(2)).lower()}' next to the price changes what the price means: show {shown(pack, price)} as it is"]
    return []


def join_footer(text: str, footer: str, limit: int) -> str:
    separator = " " if limit <= 200 else "\n\n"
    return f"{text.strip()}{separator}{footer}"


def footer_budget(limit: int, footer: str, max_hashtags: int | None) -> int:
    budget = limit - len(footer) - (1 if limit <= 200 else 2)
    if max_hashtags:
        budget -= 2 + max_hashtags * 31  # room for the hashtag line
    return budget


def assemble_channel(channel: str, draft: dict, pack: Pack, known: set[str] | None = None, numbers=frozenset()) -> tuple[dict, list[str]]:
    """Adds the dealer line in code and checks the channel's hard limits on the final text."""
    spec = pack["channels"][channel]
    footer = pack.footer
    problems: list[str] = []
    fields: dict[str, str] = {}
    hashtags: list[str] = []
    max_tags = spec.get("max_hashtags")
    if max_tags is not None:
        for tag in as_list(as_dict(draft).get("hashtags")):
            tag = "#" + model_text(tag, keep_newlines=False).lstrip("#").replace(" ", "")
            if not HASHTAG.match(tag):
                problems.append(f"{channel}: invalid hashtag '{tag}'")
            elif known is not None and not hashtag_ok(tag, known, numbers):
                continue  # a hashtag made of words the data does not hold is dropped, never published
            elif tag.lower() not in [t.lower() for t in hashtags]:
                hashtags.append(tag)
    draft = as_dict(draft)
    for name, limit in spec["fields"].items():
        text = model_text(draft.get(name, ""), keep_newlines=limit > 200)
        if not text:
            problems.append(f"{channel}.{name} is empty")
            continue
        if footer.lower() in text.lower():
            text = re.sub(re.escape(footer), "", text, flags=re.IGNORECASE).strip()
            if not text:
                problems.append(f"{channel}.{name} is empty")
                continue
        if max_tags is not None and "#" in text:
            problems.append(f"{channel}.{name}: put hashtags in the hashtags list, not in the text")
        if name == spec["footer_field"]:
            if text[-1] not in ".!?":
                problems.append(f"{channel}.{name} must end with a full sentence, so the business line stands on its own")
            text = join_footer(text, footer, limit)
            if hashtags:
                text = f"{text}\n\n{' '.join(hashtags)}"
        if len(text) > limit:
            problems.append(f"{channel}.{name} is {len(text)} characters, limit {limit}")
        fields[name] = text
    if max_tags is not None:
        count = len(re.findall(r"#\w", " ".join(fields.values())))
        if count > max_tags:
            problems.append(f"{channel}: {count} hashtags, limit {max_tags}")
    max_emojis = spec.get("max_emojis")
    if max_emojis is not None:
        count = len(EMOJI.findall(" ".join(fields.values())))
        if count > max_emojis:
            problems.append(f"{channel}: {count} emojis, limit {max_emojis}")
    if fields.get(spec["footer_field"], "").count(footer) != 1:
        problems.append(f"{channel}: the business line must appear exactly once")
    return fields, problems
