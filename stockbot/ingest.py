"""Reads the data files. Every value is treated as plain text data."""
from __future__ import annotations

import csv
import hashlib
from pathlib import Path


class FeedError(Exception):
    """The key data file is missing or unreadable: the run must stop before drafting."""


def read_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames is None:
            return []
        rows = []
        for raw in reader:
            row = {(k or "").strip(): (v or "").strip() for k, v in raw.items() if k is not None}
            if any(row.values()):
                rows.append(row)
        return rows


def read_feed(path: Path, required: list[str]) -> list[dict]:
    if not path.exists():
        raise FeedError(f"stock feed file is missing: {path}")
    if not path.is_file():
        raise FeedError(f"stock feed path is not a file: {path}")
    try:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            header = next(csv.reader(handle), None)
        rows = read_csv(path)
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise FeedError(f"stock feed file is unreadable: {path} ({exc})") from exc
    if not header:
        raise FeedError(f"stock feed file is empty: {path}")
    missing = [c for c in required if c not in [h.strip() for h in header]]
    if missing:
        raise FeedError(f"stock feed file is missing columns {missing}: {path}")
    if not rows:
        raise FeedError(f"stock feed file has a header but no rows: {path}")
    return rows


def read_optional(path: Path) -> list[dict] | None:
    """None when the file is absent; raises FeedError when present but unreadable."""
    if not path.exists():
        return None
    try:
        return read_csv(path)
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise FeedError(f"data file is unreadable: {path} ({exc})") from exc


def parse_price(raw: str, poa_token: str) -> tuple[str, int | None]:
    """Returns (kind, value): kind is 'ok', 'poa', 'missing' or 'invalid'."""
    text = (raw or "").strip()
    if not text:
        return "missing", None
    if text.upper() == poa_token.upper():
        return "poa", None
    cleaned = text.replace("$", "").replace(",", "")
    if cleaned.isdigit() and int(cleaned) > 0:
        return "ok", int(cleaned)
    return "invalid", None


def parse_int(raw: str) -> int | None:
    text = (raw or "").replace(",", "").strip()
    return int(text) if text.isdigit() else None


def hash_inputs(paths: list[Path]) -> str:
    digest = hashlib.sha256()
    for path in sorted(paths):
        if path.is_file():
            digest.update(path.name.encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()
