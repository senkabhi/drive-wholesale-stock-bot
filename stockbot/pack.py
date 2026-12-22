"""Loads runtime settings and the business pack (SKILL.md + rules.yaml)."""
from __future__ import annotations

import difflib
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


class ConfigError(Exception):
    pass


def load_env(path: Path = ROOT / ".env") -> None:
    """Minimal .env reader: KEY=VALUE lines, never overrides the real environment."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.removeprefix("export ").split("=", 1)
        value = value.strip().strip('"').strip("'")
        if value:
            os.environ.setdefault(key.strip(), value)


def load_config(path: Path | None = None) -> dict:
    path = path or ROOT / "config.yaml"
    try:
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot read config {path}: {exc}") from exc
    missing = [k for k in ("pack", "state_db", "out_dir") if not isinstance(config, dict) or not config.get(k)]
    if missing:
        raise ConfigError(f"config {path} is missing: {', '.join(missing)}")
    models = config.get("models")
    roles = ["analyst", "writer"] + (["reviewer"] if config.get("reviewer_enabled", True) else [])
    for role in roles:
        entry = models.get(role) if isinstance(models, dict) else None
        if not isinstance(entry, dict) or not isinstance(entry.get("model"), str) or not entry["model"].strip():
            raise ConfigError(f"config {path}: models.{role} needs a model, as in models: {{{role}: {{model: claude-opus-5-5, effort: low, max_tokens: 8000}}}}")
        if entry.get("effort", "low") not in ("low", "medium", "high", "xhigh", "max"):
            raise ConfigError(f"config {path}: models.{role}.effort must be low, medium, high, xhigh or max, not {entry.get('effort')!r}")
        tokens = entry.get("max_tokens", 1)
        if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 1:
            raise ConfigError(f"config {path}: models.{role}.max_tokens must be a whole number, not {tokens!r}")
    return config


@dataclass
class Pack:
    path: Path
    rules: dict
    skill: str  # SKILL.md body, without frontmatter

    def __getitem__(self, key: str):
        return self.rules[key]

    @property
    def footer(self) -> str:
        return self.rules["business"]["footer"]

    def drop_needed(self, old_price: int | None) -> int:
        """The price drop that re-advertises an item: dollars, or a share of the price it drops from ("5%")."""
        rule = self.rules["advertise"]["min_price_drop"]
        if isinstance(rule, str):
            return max(1, math.ceil((old_price or 0) * float(rule.strip(" %")) / 100))
        return rule

    @property
    def noun(self) -> str:
        """What one line of the feed is called in reasons and flags: car, caravan, property. Default: item."""
        return str(self.rules["business"].get("item_noun") or "item")

    @property
    def categories(self) -> list[str]:
        """Reply categories: a list of names, or a mapping of name to the one-line description the analyst is given."""
        return [str(c) for c in self.rules["replies"]["categories"]]

    @property
    def owner(self) -> str:
        return self.rules["business"]["handoff_owner"]

    def patterns(self, section: str, key: str) -> list[re.Pattern]:
        return [re.compile(p, re.IGNORECASE) for p in self.rules[section].get(key, [])]


# What each rule must be. A wrong type or a mistyped key is refused when the pack is loaded, naming the rule, instead of
# failing in the middle of a run or, worse, being ignored.
INT, STR, LIST, BOOL, MAP, NUM = "a whole number", "text", "a list", "true or false", "a mapping", "a number"
SHAPE = {
    "business": {"name": STR, "footer": STR, "handoff_owner": STR, "item_noun": STR, "previous_names": LIST},
    "files": {"feed": STR, "watch_list": STR, "unsubscribe_log": STR, "replies": STR},
    "feed": {"max_field_length": INT, "id": STR, "event": STR, "price": STR, "old_price": STR, "photos": STR, "status": STR, "description": STR,
             "title_fields": LIST, "detail_fields": LIST, "detail_labels": MAP, "required_columns": LIST, "numeric_fields": LIST, "formats": MAP,
             "name_words_allowed": LIST, "name_banned_words": LIST, "number_contexts": MAP, "fact_banned_words": LIST},
    "advertise": {"statuses": LIST, "sold_statuses": LIST, "known_statuses": LIST, "sold_events": LIST, "price_change_events": LIST, "new_events": LIST,
                  "known_events": LIST, "max_drafted_per_run": INT, "max_draft_attempts": INT, "min_photos": INT, "min_price_drop": None, "min_price": INT,
                  "max_price": INT, "max_price_drop_percent": NUM, "copy_attempts": INT, "price_suffix": STR, "price_on_application": STR, "poa_text": STR, "vet_items_per_call": INT},
    "email": {"require_unsubscribe_log": BOOL, "triggers": LIST, "opt_in_value": STR, "unsubscribe_line": STR, "subject_max": INT, "body_max": INT,
              "max_items": INT, "closing_line": STR, "banned_patterns": LIST, "poa_can_match": BOOL, "contact_policy": STR, "match_pairs_per_call": INT},
    "takedown": {"requires_approval": BOOL},
    "replies": {"unsubscribe_patterns": LIST, "max_per_run": INT, "optout_channels": LIST, "categories": None, "sold_category": STR, "items": None},
    "copy": {"allowed_phrases": LIST, "vocabulary_mode": STR, "vocabulary": STR, "vocabulary_phrases": LIST, "vocabulary_email": STR,
             "vocabulary_price_drop": STR, "banned_patterns": LIST, "injection_markers": LIST},
}
CHANNEL_SHAPE = {"label": STR, "fields": MAP, "footer_field": STR, "max_hashtags": INT, "max_emojis": INT}
PATTERN_LISTS = [("copy", "banned_patterns"), ("copy", "injection_markers"), ("replies", "unsubscribe_patterns"), ("email", "banned_patterns")]


def _is(value, kind: str) -> bool:
    if kind == INT:
        return isinstance(value, int) and not isinstance(value, bool) and value >= 0
    if kind == NUM:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, {STR: str, LIST: list, BOOL: bool, MAP: dict}[kind])


def check_shape(rules: dict) -> None:
    for section, shape in SHAPE.items():
        body = rules.get(section)
        if not isinstance(body, dict):
            raise ConfigError(f"rules.yaml: '{section}' must be a section with rules under it")
        for key, value in body.items():
            if key not in shape:
                close = difflib.get_close_matches(str(key), list(shape), n=1)
                if (section, key) == ("feed", "disclosure_words"):
                    raise ConfigError("rules.yaml: feed.disclosure_words is no longer used: the analyst reads each description for defects. Delete the key")
                raise ConfigError(f"rules.yaml: {section}.{key} is not a rule this bot knows" + (f"; did you mean {section}.{close[0]}?" if close else f" (known: {', '.join(sorted(shape))})"))
            if value is None and (section, key) != ("feed", "photos"):
                raise ConfigError(f"rules.yaml: {section}.{key} is empty; give it a value or remove the line")
            if shape[key] and value is not None and not _is(value, shape[key]):
                shown = repr(value) if len(repr(value)) < 40 else type(value).__name__
                raise ConfigError(f"rules.yaml: {section}.{key} must be {shape[key]}, not {shown}"
                                  + (" (write it without quotes)" if shape[key] == INT and isinstance(value, str) else "")
                                  + (" (write it as [a, b])" if shape[key] == LIST and isinstance(value, str) else ""))
    for name, spec in (rules.get("channels") or {}).items():
        for key, value in (spec if isinstance(spec, dict) else {}).items():
            if key not in CHANNEL_SHAPE:
                close = difflib.get_close_matches(str(key), list(CHANNEL_SHAPE), n=1)
                raise ConfigError(f"rules.yaml: channels.{name}.{key} is not a rule this bot knows" + (f"; did you mean {close[0]}?" if close else ""))
            if value is not None and not _is(value, CHANNEL_SHAPE[key]):
                raise ConfigError(f"rules.yaml: channels.{name}.{key} must be {CHANNEL_SHAPE[key]}, not {value!r}")
        for field, limit in (spec.get("fields") or {}).items() if isinstance(spec, dict) and isinstance(spec.get("fields"), dict) else []:
            if not _is(limit, INT) or limit < 1:
                raise ConfigError(f"rules.yaml: channels.{name}.fields.{field} must be a character limit (a whole number), not {limit!r}")
    adv, email = rules["advertise"], rules["email"]
    drop = adv.get("min_price_drop")
    if not (_is(drop, INT) or (isinstance(drop, str) and re.fullmatch(r"\s*\d+(\.\d+)?\s*%\s*", drop) and 0 < float(drop.strip(" %")) <= 100)):
        raise ConfigError(f"rules.yaml: advertise.min_price_drop must be a whole number of dollars (500) or a percentage of the old price (\"5%\"), not {drop!r}")
    policy = email.get("contact_policy", "per_item")
    if policy not in ("per_item", "once_ever"):
        raise ConfigError(f"rules.yaml: email.contact_policy must be per_item or once_ever, not {policy!r}")
    for key in ("statuses", "sold_statuses", "sold_events", "price_change_events", "new_events", "known_statuses", "known_events"):
        if key in adv and adv[key] is not None:
            adv[key] = [str(v).strip().lower() for v in adv[key]]
    if not adv["statuses"]:
        raise ConfigError("rules.yaml: advertise.statuses lists no status, so nothing could ever be advertised")
    for a, b in (("statuses", "sold_statuses"), ("sold_events", "new_events"), ("sold_events", "price_change_events"), ("new_events", "price_change_events")):
        both = sorted(set(adv.get(a) or []) & set(adv.get(b) or ["new"] if b == "new_events" and b not in adv else adv.get(b) or []))
        if both:
            raise ConfigError(f"rules.yaml: {', '.join(both)} is listed under both advertise.{a} and advertise.{b}; it can only mean one thing")
    suffix = str(adv.get("price_suffix") or "")
    if suffix:
        if not re.fullmatch(r"[A-Za-z]+( [A-Za-z]+){0,3}", suffix):
            raise ConfigError(f"rules.yaml: advertise.price_suffix must be one to four plain words such as 'per week', not {suffix!r}")
        for pattern in rules["copy"].get("banned_patterns") or []:
            try:
                hit = re.search(str(pattern), f"$100 {suffix}", re.IGNORECASE)
            except re.error:
                hit = None
            if hit:
                raise ConfigError(f"rules.yaml: advertise.price_suffix '{suffix}' is banned by copy.banned_patterns ({str(pattern)[:50]}); every draft would fail. Remove that pattern or the suffix")
    low, high = adv.get("min_price"), adv.get("max_price")
    if low is not None and high is not None and low > high:
        raise ConfigError("rules.yaml: advertise.min_price is above advertise.max_price")
    for section, key in PATTERN_LISTS:
        for index, pattern in enumerate(rules[section].get(key) or [], 1):
            try:
                re.compile(str(pattern))
            except re.error as exc:
                raise ConfigError(f"rules.yaml: {section}.{key}, entry {index} is not a valid pattern ({exc}): {str(pattern)[:60]}") from exc
    for name, pattern in (rules["feed"].get("formats") or {}).items():
        try:
            re.compile(str(pattern))
        except re.error as exc:
            raise ConfigError(f"rules.yaml: feed.formats.{name} is not a valid pattern ({exc})") from exc


class _OneKey(yaml.SafeLoader):
    """YAML keeps the last of two equal keys without a word. Here that is an error: one of the two rules would be lost."""


def _mapping(loader, node, deep=False):
    seen = set()
    for key_node, _ in node.value:  # the section's own keys; what a merge key (<<: *anchor) brings in may be overridden
        if key_node.tag == "tag:yaml.org,2002:merge":
            continue
        key = loader.construct_object(key_node, deep=deep)
        if key in seen:
            raise ConfigError(f"rules.yaml: the key '{key}' appears twice in one section (line {key_node.start_mark.line + 1}); keep one")
        seen.add(key)
    loader.flatten_mapping(node)
    return yaml.SafeLoader.construct_mapping(loader, node, deep)


_OneKey.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)


def load_pack(path: Path) -> Pack:
    path = path if path.is_absolute() else ROOT / path
    try:
        rules = yaml.load((path / "rules.yaml").read_text(encoding="utf-8"), Loader=_OneKey)
        skill = (path / "SKILL.md").read_text(encoding="utf-8")
    except (OSError, yaml.YAMLError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot read business pack {path}: {exc}") from exc
    if not isinstance(rules, dict):
        raise ConfigError(f"rules.yaml in {path} is empty or not a mapping")
    if skill.startswith("---"):
        parts = skill.split("---", 2)
        if len(parts) < 3:
            raise ConfigError(f"SKILL.md in {path} opens its front matter with '---' and never closes it")
        skill = parts[2].strip()
    if len(skill.strip()) < 40:
        raise ConfigError(f"SKILL.md in {path} is empty: the writer would have no business rules or tone to follow")
    for section in ("business", "files", "feed", "advertise", "channels", "email", "takedown", "replies", "copy"):
        if section not in rules:
            raise ConfigError(f"rules.yaml is missing the '{section}' section")
    needed = {"files": ["feed", "watch_list", "unsubscribe_log", "replies"], "business": ["name", "footer", "handoff_owner"],
              "feed": ["id", "event", "price", "old_price", "photos", "status", "description", "title_fields", "detail_fields", "required_columns"],
              "advertise": ["statuses", "sold_statuses", "sold_events", "price_change_events", "min_photos", "min_price_drop", "price_on_application", "poa_text"],
              "email": ["triggers", "opt_in_value", "unsubscribe_line", "subject_max", "body_max", "closing_line"], "replies": ["categories"],
              "copy": ["banned_patterns", "injection_markers"]}
    if "photos" in needed["feed"] and isinstance(rules["feed"], dict) and "photos" not in rules["feed"] and isinstance(rules["advertise"], dict) and rules["advertise"].get("min_photos") == 0:
        needed["feed"].remove("photos")  # a business whose feed counts no photos: leave feed.photos out and set min_photos to 0
        rules["feed"]["photos"] = None
    for section, keys in needed.items():
        missing = [k for k in keys if not isinstance(rules[section], dict) or k not in rules[section]]
        if missing:
            raise ConfigError(f"rules.yaml: section '{section}' is missing {', '.join(missing)}")
    if not isinstance(rules["channels"], dict) or not rules["channels"]:
        raise ConfigError("rules.yaml: 'channels' must list at least one channel")
    check_shape(rules)
    name = str(rules["business"]["name"]).strip()
    trading = re.sub(r"(?:[\s,]+(?:pty|ltd|limited|inc|llc|plc|p/l)\.?)+\s*$", "", name, flags=re.IGNORECASE)  # "A1 Car Co Pty Ltd" trades as "A1 Car Co"
    if name and name.lower() not in skill.lower() and not (trading and trading.lower() in skill.lower()):
        raise ConfigError(f"SKILL.md in {path} never mentions '{name}': it looks like another business's skill. Rewrite it for this business (rules.yaml wins where the two disagree)")
    footer = str(rules["business"]["footer"])
    for name, spec in rules["channels"].items():
        if not isinstance(spec, dict) or not isinstance(spec.get("fields"), dict) or spec.get("footer_field") not in spec["fields"]:
            raise ConfigError(f"rules.yaml: channel '{name}' needs 'fields' and a 'footer_field' that is one of them")
        if not all(_is(v, INT) for v in spec["fields"].values()):
            raise ConfigError(f"rules.yaml: channel '{name}': every field needs a character limit (a whole number)")
        room = spec["fields"][spec["footer_field"]] - len(footer) - 2 - (2 + spec["max_hashtags"] * 31 if _is(spec.get("max_hashtags"), INT) and spec.get("max_hashtags") else 0)
        if room < 20:
            raise ConfigError(f"rules.yaml: channel '{name}': the business line ({len(footer)} characters) leaves {max(room, 0)} "
                              f"characters for copy in '{spec['footer_field']}'; raise that limit or shorten the line")
    cats = rules["replies"]["categories"]
    if not isinstance(cats, (list, dict)) or not {"unsubscribe", "other"} <= {str(c) for c in cats}:
        raise ConfigError("rules.yaml: replies.categories must be a list or a mapping that includes 'unsubscribe' and 'other'")
    limit = rules["advertise"].get("max_price_drop_percent", 100)
    if isinstance(limit, bool) or not isinstance(limit, (int, float)) or not 0 <= limit <= 100:
        raise ConfigError("rules.yaml: advertise.max_price_drop_percent must be a number from 0 to 100 (leave it out to switch the check off)")
    return Pack(path=path, rules=rules, skill=skill)
