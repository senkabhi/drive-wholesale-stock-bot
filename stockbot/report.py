"""Plain-text views of a run, the queue and the hand-offs."""
from __future__ import annotations

import re

from . import db


def _cell(text) -> str:
    text = str(text if text is not None else "").replace("\n", " ")
    return re.sub(r"([\\|\[\]<>`])", r"\\\1", text)  # data never becomes a link, an image, HTML or a table cell


FENCE = "`" * 3


def _fenced(text: str) -> str:
    """Text from data goes inside a code fence in the report, so it must not be able to close the fence."""
    return text.replace(FENCE, "'" * 3)


def render_item(row) -> str:
    payload = db.loads(row["payload"], {})
    flags = db.loads(row["flags"], [])
    head = f"#{row['id']} [{row['status']}] {row['kind']}"
    if row["kind"] == "ad":
        head += f" · {row['channel']} · {payload.get('item_id')} {payload.get('item', '')}"
    elif row["kind"] == "email":
        head += f" · to {payload.get('name')} <{row['recipient']}> · about {', '.join(payload.get('item_ids', []))}"
    else:
        head += f" · {', '.join(db.loads(row['item_ids'], []))}"
    lines = [head, f"  why: {row['reason']}"]
    if flags:
        lines.append(f"  flags: {', '.join(flags)}")
    if row["decided_by"]:
        verb = "rejected" if row["status"] == "rejected" else ("withdrawn" if row["status"] == "withdrawn" else "approved")
        lines.append(f"  {verb} by {row['decided_by']} at {row['decided_at']}" + (f" ({row['note']})" if row["note"] else ""))
    if row["kind"] == "ad":
        for name, text in payload.get("fields", {}).items():
            lines.append(f"  {name} ({len(text)} chars):")
            lines += [f"    {line}" for line in text.splitlines()]
    elif row["kind"] == "email":
        lines.append(f"  subject: {payload.get('subject')}")
        lines.append(f"  body ({len(payload.get('body', ''))} chars):")
        lines += [f"    {line}" for line in payload.get("body", "").splitlines()]
    else:
        lines.append(f"  take down: {', '.join(payload.get('channels', []))}")
    return "\n".join(lines)


def render_queue(con, status: str | None = "pending") -> str:
    sql = "SELECT * FROM queue" + (" WHERE status=?" if status else "") + " ORDER BY id"
    rows = con.execute(sql, (status,) if status else ()).fetchall()
    if not rows:
        return f"No {status or ''} items in the queue.".replace("  ", " ")
    return "\n\n".join(render_item(r) for r in rows)


def render_handoffs(con, run_id: int | None = None, only_open: bool = True) -> str:
    sql, args = "SELECT * FROM handoffs WHERE 1=1", []
    if run_id is not None:
        sql += " AND run_id=?"
        args.append(run_id)
    if only_open:
        sql += " AND status='open'"
    rows = con.execute(sql + " ORDER BY id", args).fetchall()
    if not rows:
        return "No hand-offs or flags."
    lines = []
    for r in rows:
        if r["kind"] == "reply":
            lines.append(f"#{r['id']} HAND-OFF to {r['owner']} · reply on {r['ref']} via {r['channel']} at {r['received_at']} · {r['category']}")
            lines.append(f"  summary: {r['summary']}")
            lines.append(f"  message: \"{r['message']}\"")
        else:
            lines.append(f"#{r['id']} FLAG for {r['owner']} · {r['ref']}")
            lines.append(f"  {r['summary']}")
    return "\n".join(lines)


def render_report(con, run_id: int) -> str:
    run = con.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if not run:
        return f"No run #{run_id}."
    usage = db.loads(run["usage"], {"total": {}, "by_role": {}})
    out = [f"# Run #{run_id}: {run['run_date']}", "",
           f"Status: {run['status']}. Data: `{run['data_dir']}`. Started {run['started_at']}, finished {run['finished_at']}.", "",
           "## Decisions, one line each", "", "| Subject | Action | Reason |", "|---|---|---|"]
    for d in con.execute("SELECT * FROM decisions WHERE run_id=? ORDER BY id", (run_id,)):
        out.append(f"| {_cell(d['subject'])} | {_cell(d['action'])} | {_cell(d['reason'])} |")
    out += ["", "## Hand-offs and flags raised in this run", "", FENCE, _fenced(render_handoffs(con, run_id, only_open=False)), FENCE, "",
            "## Queue items created in this run", ""]
    rows = con.execute("SELECT * FROM queue WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
    out += [FENCE, _fenced("\n\n".join(render_item(r) for r in rows)) if rows else "Nothing was queued.", FENCE, "",
            "## Claude usage and cost", "", "| Role | Calls | Input | Output | Cache write | Cache read | Cost US$ |", "|---|---|---|---|---|---|---|"]
    for role, u in usage.get("by_role", {}).items():
        out.append(f"| {role} | {u['calls']} | {u['input']} | {u['output']} | {u['cache_write']} | {u['cache_read']} | {u['cost_usd']:.4f} |")
    total = usage.get("total", {})
    out.append(f"| total | {total.get('calls', 0)} | {total.get('input', 0)} | {total.get('output', 0)} | | | {total.get('cost_usd', 0):.4f} |")
    return "\n".join(out) + "\n"
