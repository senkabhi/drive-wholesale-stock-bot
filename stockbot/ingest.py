"""Reads the data files. Every value is treated as plain text data."""
from __future__ import annotations

import csv
import hashlib
import re
import unicodedata
from pathlib import Path

MAX_FIELD = 2000  # characters kept per CSV value; anything longer is cut
csv.field_size_limit(50_000_000)  # one oversized cell is cut to MAX_FIELD, it does not stop the run
BLANK_LOOKALIKES = "\u2800\u3164\u115f\u1160\uffa0\u034f"  # render as nothing or as a space, used to hide words


ROW_CUT = "_row_cut"          # what was cut off a 'message' cell longer than MAX_FIELD: read for opt-out wording, never shown


def clean_value(value: str, keep_newlines: bool = False, limit: int = MAX_FIELD) -> str:
    """Normalises text from outside: look-alike characters folded, invisible and control characters removed."""
    text = unicodedata.normalize("NFKC", value or "")
    out = []
    for ch in text:
        cat = unicodedata.category(ch)
        if ch == "\n" and keep_newlines:
            out.append(ch)
        elif cat in ("Cc", "Zl", "Zp"):
            out.append(" ")          # control characters, including terminal escapes
        elif cat in ("Cf", "Co", "Cs", "Cn", "Mn", "Me") or ch in BLANK_LOOKALIKES:
            continue                 # zero-width, direction overrides, private use, stray combining marks, invisible fillers
        else:
            out.append(ch)
    text = "".join(out)
    text = re.sub(r"[ \t]+", " ", text) if keep_newlines else re.sub(r"\s+", " ", text)
    return text.strip()[:limit]


class FeedError(Exception):
    """The key data file is missing or unreadable: the run must stop before drafting."""


ROW_EXTRA = "_row_extra"      # the cells beyond the header, re-joined
ROW_PROBLEM = "_row_problem"  # set on a row whose cell count does not match the header


def read_csv(path: Path, required: list[str] | None = None, rename: dict | None = None) -> list[dict]:
    """Reads a CSV strictly: a broken quote, a repeated column or a missing required column is an error, never a guess.
    `rename` maps this file's own column names to the names the rules use, so a new data source needs no code."""
    rename = {clean_value(str(k)): str(v) for k, v in (rename or {}).items()}
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, strict=True)
        if reader.fieldnames is None:  # zero bytes: a truncated export, not "no rows"
            raise csv.Error("the file is empty: it has no header line")
        names = [rename.get(n, n) for n in (clean_value(n or "") for n in reader.fieldnames)]
        repeated = sorted({n for n in names if n and names.count(n) > 1})
        if repeated:
            raise csv.Error(f"column name used more than once: {repeated}")
        missing = [c for c in required or [] if c not in names]
        if missing:
            raise csv.Error(f"missing columns {missing}")
        rows = []
        for raw in reader:
            row = {rename.get(clean_value(k), clean_value(k)): clean_value(v if isinstance(v, str) else "") for k, v in raw.items() if k is not None}
            if not any(row.values()):
                continue
            if isinstance(raw.get("message"), str) and len(raw["message"]) > MAX_FIELD:
                row[ROW_CUT] = clean_value(raw["message"], limit=200_000)[MAX_FIELD:]
            if None in raw:
                row[ROW_EXTRA] = ",".join(clean_value(v if isinstance(v, str) else "") for v in raw[None])  # what an unquoted comma cut off
                row[ROW_PROBLEM] = "the row has more cells than the header, so its columns cannot be trusted"
            elif any(v is None for v in raw.values()):
                row[ROW_PROBLEM] = "the row has fewer cells than the header, so its columns cannot be trusted"
            rows.append(row)
        return rows


def read_feed(path: Path, required: list[str], rename: dict | None = None) -> list[dict]:
    if not path.exists():
        raise FeedError(f"stock feed file is missing: {path}")
    if not path.is_file():
        raise FeedError(f"stock feed path is not a file: {path}")
    try:
        if path.stat().st_size == 0 or not path.read_text(encoding="utf-8-sig").strip():
            raise FeedError(f"stock feed file is empty: {path}")
        rows = read_csv(path, required, rename)
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise FeedError(f"stock feed file is unreadable: {path} ({exc})") from exc
    if not rows:
        raise FeedError(f"stock feed file has a header but no rows: {path}")
    return rows


def read_optional(path: Path, required: list[str] | None = None, rename: dict | None = None) -> list[dict] | None:
    """None when the file is absent; raises FeedError when present but unreadable or missing a column the rules rely on."""
    if not path.exists():
        return None
    try:
        if not path.is_file():
            raise OSError("not a file")
        return read_csv(path, required, rename)
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise FeedError(f"data file is unreadable: {path} ({exc})") from exc


def parse_price(raw: str, poa_token: str) -> tuple[str, int | None]:
    """Returns (kind, value): kind is 'ok', 'poa', 'missing' or 'invalid'."""
    text = (raw or "").strip()
    if not text:
        return "missing", None
    if text.upper() == poa_token.upper():
        return "poa", None
    if "," in text and not re.fullmatch(r"\$?\s*\d{1,3}(,\d{3})+(\.\d{1,2})?", text):  # "16,88" is a slip, not $1,688
        return "invalid", None
    cleaned = text.replace("$", "").replace(",", "").replace(" ", "")
    cleaned = re.sub(r"\.0+$", "", cleaned)
    if cleaned.isascii() and cleaned.isdigit() and 0 < int(cleaned) < 100_000_000:
        return "ok", int(cleaned)
    return "invalid", None


def parse_int(raw: str) -> int | None:
    text = (raw or "").replace(",", "").strip()
    return int(text) if text.isascii() and text.isdigit() and len(text) < 10 else None


def hash_inputs(paths: list[Path]) -> str:
    digest = hashlib.sha256()
    for path in sorted(paths):
        if path.is_file():
            digest.update(path.name.encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()
