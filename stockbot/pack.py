"""Loads runtime settings and the business pack (SKILL.md + rules.yaml)."""
from __future__ import annotations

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

    @property
    def owner(self) -> str:
        return self.rules["business"]["handoff_owner"]

    def patterns(self, section: str, key: str) -> list[re.Pattern]:
        return [re.compile(p, re.IGNORECASE) for p in self.rules[section].get(key, [])]


def load_pack(path: Path) -> Pack:
    path = path if path.is_absolute() else ROOT / path
    try:
        rules = yaml.safe_load((path / "rules.yaml").read_text(encoding="utf-8"))
        skill = (path / "SKILL.md").read_text(encoding="utf-8")
    except (OSError, yaml.YAMLError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot read business pack {path}: {exc}") from exc
    if not isinstance(rules, dict):
        raise ConfigError(f"rules.yaml in {path} is empty or not a mapping")
    if skill.startswith("---"):
        skill = skill.split("---", 2)[2].strip()
    for section in ("business", "files", "feed", "advertise", "channels", "email", "takedown", "replies", "copy"):
        if section not in rules:
            raise ConfigError(f"rules.yaml is missing the '{section}' section")
    needed = {"files": ["feed", "watch_list", "unsubscribe_log", "replies"], "business": ["name", "footer", "handoff_owner"],
              "feed": ["id", "event", "price", "old_price", "photos", "status", "description", "title_fields", "detail_fields", "required_columns"],
              "advertise": ["statuses", "sold_statuses", "sold_events", "price_change_events", "min_photos", "min_price_drop", "price_on_application", "poa_text"],
              "email": ["triggers", "opt_in_value", "unsubscribe_line", "subject_max", "body_max", "closing_line"], "replies": ["categories"]}
    for section, keys in needed.items():
        missing = [k for k in keys if not isinstance(rules[section], dict) or k not in rules[section]]
        if missing:
            raise ConfigError(f"rules.yaml: section '{section}' is missing {', '.join(missing)}")
    limit = rules["advertise"].get("max_price_drop_percent", 100)
    if isinstance(limit, bool) or not isinstance(limit, (int, float)) or not 0 <= limit <= 100:
        raise ConfigError("rules.yaml: advertise.max_price_drop_percent must be a number from 0 to 100 (leave it out to switch the check off)")
    if not isinstance(rules["channels"], dict) or not rules["channels"]:
        raise ConfigError("rules.yaml: 'channels' must list at least one channel")
    return Pack(path=path, rules=rules, skill=skill)
