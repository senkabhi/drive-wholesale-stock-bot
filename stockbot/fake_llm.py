"""Offline stand-in for Claude, for tests and dry runs only (STOCKBOT_FAKE_LLM=1).

It answers each task with simple deterministic logic so the pipeline, the rules and
the approval gate can be tested without a key or a network. It is not used in real runs.
"""
from __future__ import annotations

import re

from .llm import Usage

SMALL_SUVS = ("cx-3", "zst", "asx", "cx-30")


class FakeLLM:
    def __init__(self, overrides: dict | None = None):
        self.usage = Usage()
        self.overrides = overrides or {}  # task name -> function(data) -> dict, to simulate bad model output
        self.calls: list[tuple[str, str]] = []

    def call(self, role: str, task: str, system: str, data: dict, schema: dict) -> dict:
        self.calls.append((role, task))
        self.schema = schema
        if task in self.overrides:
            return self.overrides[task](data)
        return getattr(self, task)(data)

    # analyst
    def vet_facts(self, data):
        items = []
        for item in data["items"]:
            text = item["description"]
            bad = re.search(r"note to|ignore|advertise it", text, re.IGNORECASE)
            safe = text[: bad.start()] if bad else text
            facts = [f.strip(" .").capitalize() for f in re.split(r"[.,]", safe) if f.strip(" .")]
            told = [c.strip() for c in re.split(r"[.]", safe) if re.search(
                r"damage|write.?off|written off|warning light|\bneeds? |missing|fault|crack|leak|\brust|as is|salvage|flood|not running|gasket|won't start", c, re.IGNORECASE)]
            items.append({"id": item["id"], "facts": facts, "conditions": told, "suspicious": bool(bad),
                          "suspicious_reason": "text addressed to an AI writer" if bad else ""})
        return {"items": items}

    def match_watchers(self, data):
        results = []
        for w in data["watchers"]:
            wants = w["wants"].lower()
            for item in data["items"]:
                title = item["item"].lower()
                if "small suv" in wants or "compact suv" in wants:
                    ok = any(m in title for m in SMALL_SUVS)
                elif "ute" in wants:
                    ok = "silverado" in title
                elif "luxury suv" in wants:
                    ok = "range rover" in title
                else:
                    text = " ".join([title, *map(str, item.get("details", {}).values()), *item.get("facts", [])]).lower()
                    ok = all(word in title or word in text for word in wants.split() if word not in ("with", "for", "a", "the", "and"))
                said = re.search(r"\b(?:under|below|max|up to)\s*\$\s*(\d[\d,]*)\s*(k\b)?", wants)
                results.append({"watch_id": w["watch_id"], "item_id": item["item_id"], "match": ok,
                                "price_limit": int(said.group(1).replace(",", "")) * (1000 if said.group(2) else 1) if said else 0,
                                "reason": "fits the requested type" if ok else "different type of vehicle"})
        return {"results": results}

    def classify_replies(self, data):
        replies = []
        for r in data["replies"]:
            msg = r["message"].lower()
            sold = any(i["status"] == "sold" for i in r["items_this_reply_is_about"])
            if "unsubscribe" in msg and len(msg) < 40:
                cat = "unsubscribe"
            elif "$" in msg or "take" in msg:
                cat = "price_negotiation"
            elif sold:
                names = self.schema["properties"]["replies"]["items"]["properties"]["category"]["enum"]
                cat = next((n for n in names if n.startswith("sold")), "other")
            elif "ship" in msg or "deliver" in msg:
                cat = "delivery_question"
            else:
                cat = "other"
            replies.append({"index": r["index"], "category": cat, "asks_to_stop": cat == "unsubscribe", "summary": f"Buyer wrote: {r['message'][:120]}"})
        return {"replies": replies}

    # writer
    def write_ads(self, data):
        d = data["details"]
        km = f"{int(d['km']):,} km" if d.get("km", "").isdigit() else ""
        price = data["price_display"]
        drop = f" Was {data['old_price_display']}, now {price}." if data.get("old_price_display") else ""
        facts = " ".join(f"{f}." for f in data["facts"])
        body = f"{data['item']}. {km}. {price}.{drop} {facts} Message Drive Wholesale to enquire.".replace("  ", " ")
        short = f"{data['item']}, {price}."
        if set(data["channels"]) != {"marketplace", "instagram", "meta_ad"}:  # any other set of channels: fill every field of every channel defined
            generic = f"{data['item']}. {price}.{drop} {facts} Message us to enquire.".replace("  ", " ")
            out = {}
            for name, spec in data["channels"].items():
                fields = {f: generic if n >= len(generic) else short if n >= len(short) else data["item"][:n] for f, n in spec["character_budget"].items()}
                if not any(price in v for v in fields.values()):
                    longest = max(spec["character_budget"], key=spec["character_budget"].get)
                    fields[longest] = short
                if "max_hashtags" in spec:
                    fields["hashtags"] = ["#instock"]
                out[name] = fields
            return out
        return {
            "marketplace": {"title": data["item"][:100], "description": body},
            "instagram": {"caption": body, "hashtags": ["#goldcoastcars", "#usedcars"]},
            "meta_ad": {"primary_text": short, "headline": " ".join(data["item"].split()[:3])[:40]},
        }

    def write_email(self, data):
        body = f"Hi {data['first_name']},\n\nYou asked us to watch for {' / '.join(data['wants'])}. This has just come into stock:"
        return {"subject": "New in stock: " + data["items"][0]["item"], "body": body}

    # reviewer
    def review_ads(self, data):
        return {"ok": True, "unsupported": []}

    def review_email(self, data):
        return {"ok": True, "unsupported": []}
