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
        key, value = line.split("=", 1)
        value = value.strip().strip('"').strip("'")
        if value:
            os.environ.setdefault(key.strip(), value)


def load_config(path: Path | None = None) -> dict:
    path = path or ROOT / "config.yaml"
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read config {path}: {exc}") from exc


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
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"cannot read business pack {path}: {exc}") from exc
    if skill.startswith("---"):
        skill = skill.split("---", 2)[2].strip()
    for section in ("business", "files", "feed", "advertise", "channels", "email", "takedown", "replies", "copy"):
        if section not in rules:
            raise ConfigError(f"rules.yaml is missing the '{section}' section")
    return Pack(path=path, rules=rules, skill=skill)
