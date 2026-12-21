"""Checks on text, all in plain code. The model's output never bypasses these."""
from __future__ import annotations

import re

from .pack import Pack

MONEY = re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)\s?(k\b)?", re.IGNORECASE)
NUMBER = re.compile(r"\d[\d,]*\d|\d")
WORD = re.compile(r"[a-z0-9]+")
HASHTAG = re.compile(r"^#[A-Za-z0-9_]+$")


def money(value: int) -> str:
    return f"${value:,}"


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


def grounded(fact: str, source: str) -> bool:
    """A fact is grounded when every word of it appears in the safe source text."""
    source_words = set(WORD.findall(source.lower()))
    words = [w for w in WORD.findall(fact.lower()) if len(w) > 2]
    return bool(words) and all(w in source_words for w in words)


def numbers_in(text: str) -> set[str]:
    return {n.replace(",", "") for n in NUMBER.findall(text or "")}


def money_in(text: str) -> list[int]:
    found = []
    for digits, k in MONEY.findall(text or ""):
        value = float(digits.replace(",", ""))
        found.append(int(value * 1000) if k else int(value))
    return found


def check_text(text: str, *, pack: Pack, allowed_prices: set[int], allowed_numbers: set[str]) -> list[str]:
    """Rule checks that apply to any piece of outgoing text."""
    problems = []
    for pattern in pack.patterns("copy", "banned_patterns"):
        hit = pattern.search(text)
        if hit:
            problems.append(f"banned wording: '{hit.group(0)}'")
    for value in money_in(text):
        if value not in allowed_prices:
            problems.append(f"dollar figure {money(value)} is not a price from the feed")
    for number in numbers_in(text):
        if len(number) >= 3 and number not in allowed_numbers:
            problems.append(f"number {number} does not come from the data")
    if looks_like_instruction(text, pack):
        problems.append("text repeats instruction-like wording from the data")
    return problems


def check_price_shown(text: str, *, pack: Pack, price: int | None) -> list[str]:
    poa_text = pack["advertise"]["poa_text"]
    if price is None:
        problems = []
        if poa_text.lower() not in text.lower():
            problems.append(f"a car without a price must say '{poa_text}'")
        if money_in(text):
            problems.append("a car without a price must show no dollar figure")
        return problems
    if money(price) not in text:
        return [f"the price {money(price)} must be shown exactly"]
    return []


def join_footer(text: str, footer: str, limit: int) -> str:
    separator = " " if limit <= 200 else "\n\n"
    return f"{text.strip()}{separator}{footer}"


def footer_budget(limit: int, footer: str, max_hashtags: int | None) -> int:
    budget = limit - len(footer) - (1 if limit <= 200 else 2)
    if max_hashtags:
        budget -= 2 + max_hashtags * 31  # room for the hashtag line
    return budget


def assemble_channel(channel: str, draft: dict, pack: Pack) -> tuple[dict, list[str]]:
    """Adds the dealer line in code and checks the channel's hard limits on the final text."""
    spec = pack["channels"][channel]
    footer = pack.footer
    problems: list[str] = []
    fields: dict[str, str] = {}
    hashtags: list[str] = []
    max_tags = spec.get("max_hashtags")
    if max_tags is not None:
        for tag in draft.get("hashtags", []):
            tag = "#" + str(tag).strip().lstrip("#").replace(" ", "")
            if not HASHTAG.match(tag):
                problems.append(f"{channel}: invalid hashtag '{tag}'")
            elif tag.lower() not in [t.lower() for t in hashtags]:
                hashtags.append(tag)
    for name, limit in spec["fields"].items():
        text = str(draft.get(name, "")).strip()
        if not text:
            problems.append(f"{channel}.{name} is empty")
            continue
        if footer.lower() in text.lower():
            text = re.sub(re.escape(footer), "", text, flags=re.IGNORECASE).strip()
        if max_tags is not None and "#" in text:
            problems.append(f"{channel}.{name}: put hashtags in the hashtags list, not in the text")
        if name == spec["footer_field"]:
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
    if footer not in " ".join(fields.values()):
        problems.append(f"{channel}: dealer line is missing")
    return fields, problems
