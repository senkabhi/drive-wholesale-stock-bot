"""Command line. `bot run` drafts; only `bot approve` + `bot publish` can reach the outbox."""
from __future__ import annotations

import argparse
import getpass
import os
import re
import sys
from pathlib import Path

from . import db, queue_ops, report
from .pack import ROOT, ConfigError, load_config, load_env, load_pack
from .pipeline import EXIT_DATA, EXIT_OK, EXIT_RUNTIME, execute, write_alert


def _path(value: str) -> Path:
    """Relative paths are relative to the project folder (main() changes into it), so output never shows a local absolute path."""
    return Path(value)


def make_llm(config: dict):
    if os.environ.get("STOCKBOT_FAKE_LLM") == "1":
        from .fake_llm import FakeLLM
        print("NOTE: STOCKBOT_FAKE_LLM=1, using the offline stand-in instead of Claude (tests and dry runs only).")
        return FakeLLM()
    from .llm import ClaudeLLM
    return ClaudeLLM(config)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="bot", description="Stock advertising pipeline with an approval queue. Nothing is ever sent.")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--pack", help="business pack folder (overrides config)")
    parser.add_argument("--state", help="SQLite memory file (overrides config)")
    parser.add_argument("--out", help="output folder (overrides config)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("run", help="run the daily cycle for one date")
    p.add_argument("--date", required=True, help="run date, YYYY-MM-DD")
    p.add_argument("--data", required=True, help="folder with that day's data files")

    p = sub.add_parser("queue", help="show the approval queue")
    p.add_argument("--status", default="pending", choices=["pending", "approved", "rejected", "withdrawn", "published", "all"])

    for name in ("approve", "reject"):
        p = sub.add_parser(name, help=f"{name} pending items")
        p.add_argument("--id", type=int, nargs="+", default=[])
        if name == "approve":
            p.add_argument("--all", action="store_true", help="approve every pending item")
            p.add_argument("--file", help="CSV with columns id, decision (approve or reject), note")
        p.add_argument("--by", default=getpass.getuser(), help="who is deciding")
        p.add_argument("--note", default="")

    sub.add_parser("publish", help="write approved items to the outbox file")
    p = sub.add_parser("handoffs", help="show open hand-offs and flags")
    p.add_argument("--all", action="store_true", help="include closed ones")
    p = sub.add_parser("report", help="show the report of one run")
    p.add_argument("--run", type=int)
    sub.add_parser("status", help="summary of memory")

    args = parser.parse_args(argv)
    os.chdir(ROOT)
    load_env()
    try:
        config = load_config(_path(args.config))
        pack = load_pack(_path(args.pack or config["pack"]))
    except ConfigError as exc:
        print(f"ALERT [config] {exc}", file=sys.stderr)
        return EXIT_DATA
    db_path = _path(args.state or config["state_db"])
    out_dir = _path(args.out or config["out_dir"])

    if args.command == "run":
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.date):
            print("ALERT [arguments] --date must be YYYY-MM-DD", file=sys.stderr)
            return EXIT_DATA
        data_dir = _path(args.data)
        if not data_dir.is_dir():
            write_alert(out_dir, args.date, "data_file", f"data folder is missing: {data_dir}", EXIT_DATA)
            return EXIT_DATA
        return execute(run_date=args.date, data_dir=data_dir, pack=pack, config=config,
                       llm_factory=lambda: make_llm(config), db_path=db_path, out_dir=out_dir)

    con = db.connect(db_path)
    if args.command == "queue":
        print(report.render_queue(con, None if args.status == "all" else args.status))
    elif args.command in ("approve", "reject"):
        status = "approved" if args.command == "approve" else "rejected"
        if args.command == "approve" and args.file:
            total = 0
            for queue_id, verdict, note in queue_ops.read_approvals_file(_path(args.file)):
                changed, _ = queue_ops.decide(con, [queue_id], verdict, args.by, note)
                total += changed
            print(f"{total} item(s) decided from {args.file} by {args.by}.")
            return EXIT_OK
        ids = queue_ops.pending_ids(con) if getattr(args, "all", False) else args.id
        if not ids:
            print("Nothing to decide: give --id" + (", --all or --file." if args.command == "approve" else "."))
            return EXIT_OK
        changed, skipped = queue_ops.decide(con, ids, status, args.by, args.note)
        print(f"{changed} item(s) {status} by {args.by}.")
        if skipped:
            print(f"Not pending, left as they are: {skipped}")
    elif args.command == "publish":
        result = queue_ops.publish(con, pack, out_dir)
        print(f"{result['published']} approved item(s) written to {out_dir / 'outbox.jsonl'}. Nothing was sent anywhere.")
        for queue_id, why in result["withdrawn"]:
            print(f"  #{queue_id} withdrawn instead of published: {why}")
    elif args.command == "handoffs":
        print(report.render_handoffs(con, only_open=not args.all))
    elif args.command == "report":
        run_id = args.run or (con.execute("SELECT MAX(id) m FROM runs").fetchone()["m"] or 0)
        print(report.render_report(con, run_id))
    elif args.command == "status":
        for label, sql in [
            ("runs completed", "SELECT COUNT(*) FROM runs WHERE status='completed'"),
            ("cars in memory", "SELECT COUNT(*) FROM items"),
            ("live ads", "SELECT COUNT(*) FROM ads WHERE status='live'"),
            ("queue pending", "SELECT COUNT(*) FROM queue WHERE status='pending'"),
            ("queue approved, not yet published", "SELECT COUNT(*) FROM queue WHERE status='approved'"),
            ("contacts recorded", "SELECT COUNT(*) FROM contacts"),
            ("suppressed emails", "SELECT COUNT(*) FROM suppression"),
            ("open hand-offs and flags", "SELECT COUNT(*) FROM handoffs WHERE status='open'"),
        ]:
            print(f"{label}: {con.execute(sql).fetchone()[0]}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
