"""Command line. `bot run` drafts; only `bot approve` + `bot publish` can reach the outbox."""
from __future__ import annotations

import argparse
import csv
import datetime
import getpass
import os
import re
import sqlite3
import sys
from pathlib import Path

from . import db, queue_ops, report
from .pack import ROOT, ConfigError, load_config, load_env, load_pack
from .pipeline import EXIT_DATA, EXIT_OK, EXIT_RUNTIME, OutboxError, execute, write_alert


START = Path.cwd()  # where the command was typed, before main() changes into the project folder


def _path(value: str) -> Path:
    """Relative paths are relative to the project folder (main() changes into it), so output never shows a local absolute path.
    A relative path that exists only where the command was typed (a pack or data folder elsewhere) is taken from there."""
    path = Path(value)
    if not path.is_absolute() and not (ROOT / path).exists() and (START / path).exists():
        return (START / path).resolve()
    return path


def _id(value: str) -> int:
    number = int(value)
    if not 0 < number < 2 ** 53:
        raise argparse.ArgumentTypeError("not a valid id")
    return number


_id.__name__ = "id"  # argparse names the type in its error: "invalid id value"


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
    anywhere = argparse.ArgumentParser(add_help=False)  # the same four options are accepted after the command too
    for flag in ("--config", "--pack", "--state", "--out"):
        anywhere.add_argument(flag, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    real_sub = parser.add_subparsers(dest="command", required=True)

    class sub:  # every command gets those options
        @staticmethod
        def add_parser(name, **kw):
            return real_sub.add_parser(name, parents=[anywhere], **kw)

    p = sub.add_parser("run", help="run the daily cycle for one date")
    p.add_argument("--date", required=True, help="run date, YYYY-MM-DD")
    p.add_argument("--data", required=True, help="folder with that day's data files")
    p.add_argument("--any-date", action="store_true", help="allow a date far in the future, or earlier than the last run")

    p = sub.add_parser("queue", help="show the approval queue")
    p.add_argument("--status", default="pending", choices=["pending", "approved", "rejected", "withdrawn", "published", "all"])

    for name in ("approve", "reject"):
        p = sub.add_parser(name, help=f"{name} pending items")
        p.add_argument("--id", type=_id, nargs="+", default=[])
        if name == "approve":
            p.add_argument("--all", action="store_true", help="approve every pending unflagged item; needs --run or --up-to")
            p.add_argument("--run", type=_id, help="with --all: only items queued by this run")
            p.add_argument("--up-to", type=_id, help="with --all: only items up to this queue id (the last one you read)")
            p.add_argument("--include-flagged", action="store_true", help="with --all: also approve drafts that carry a flag")
            p.add_argument("--file", help="CSV with columns id, decision (approve or reject), note")
        p.add_argument("--by", default=getpass.getuser(), help="who is deciding")
        p.add_argument("--note", default="")

    p = sub.add_parser("publish", help="write approved items to the outbox file")
    p.add_argument("--force", action="store_true", help="publish even though the last run stopped with an alert")

    p = sub.add_parser("resolve", help="close a hand-off or flag once a person has dealt with it")
    p.add_argument("--id", type=_id, nargs="+", required=True)
    p.add_argument("--by", default=getpass.getuser())
    p.add_argument("--unsubscribe", action="store_true", help="the sender did ask to stop: opt the address out for good")
    p = sub.add_parser("handoffs", help="show open hand-offs and flags")
    p.add_argument("--all", action="store_true", help="include closed ones")
    p = sub.add_parser("report", help="show the report of one run")
    p.add_argument("--run", type=_id)
    sub.add_parser("status", help="summary of memory")
    p = sub.add_parser("ui", help="open the local approval desk in a browser (this computer only)")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--by", default=getpass.getuser(), help="who is deciding")
    p.add_argument("--open", action="store_true", help="open the page in the default browser")

    args = parser.parse_args(argv)
    try:
        return _run(args)
    except KeyboardInterrupt:  # an interrupted run writes nothing to memory: its work is one transaction
        print("\nStopped by the keyboard. An unfinished run saves nothing to memory; run the command again when ready.", file=sys.stderr)
        return 130


def _run(args) -> int:
    os.umask(0o077)  # the outbox, reports and logs hold email addresses: readable by the owner only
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
        try:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.date):
                raise ValueError
            datetime.date.fromisoformat(args.date)
        except ValueError:
            print("ALERT [arguments] --date must be a real date written as YYYY-MM-DD", file=sys.stderr)
            return EXIT_DATA
        ahead = (datetime.date.fromisoformat(args.date) - datetime.date.today()).days
        if ahead > 7 and not args.any_date:  # a mistyped year would lock out every later run
            print(f"ALERT [arguments] --date {args.date} is {ahead} days ahead of today; if that is meant, add --any-date", file=sys.stderr)
            return EXIT_DATA
        data_dir = _path(args.data)
        if not data_dir.is_dir():
            write_alert(out_dir, args.date, "data_file", f"data folder is missing: {data_dir}", EXIT_DATA)
            return EXIT_DATA
        try:
            return execute(run_date=args.date, data_dir=data_dir, pack=pack, config=config,
                           llm_factory=lambda: make_llm(config), db_path=db_path, out_dir=out_dir, any_date=args.any_date)
        except OSError as exc:  # an output folder that is a file, or cannot be written
            print(f"ALERT [files] a file or folder could not be used: {exc}", file=sys.stderr)
            return EXIT_RUNTIME

    if args.command == "ui":
        if not args.by.strip():
            print("ALERT [arguments] --by must name the person deciding", file=sys.stderr)
            return EXIT_DATA
        from . import ui
        return ui.serve(_path(args.pack or config["pack"]), db_path, out_dir, args.by.strip(), args.port, args.open)

    try:
        con = db.connect(db_path)
        return commands(args, con, pack, out_dir)
    except db.GuardError as exc:
        print(f"ALERT [memory] {exc}", file=sys.stderr)
    except sqlite3.OperationalError as exc:
        busy = "locked" in str(exc) or "busy" in str(exc)
        print("ALERT [busy] a run or a publish is using the memory file; try again when it has finished" if busy
              else f"ALERT [memory] the memory file {db_path} cannot be used: {exc}", file=sys.stderr)
    except sqlite3.DatabaseError as exc:
        print(f"ALERT [memory] {db_path} is not a usable memory file: {exc}", file=sys.stderr)
    except OSError as exc:
        print(f"ALERT [files] a file or folder could not be used: {exc}", file=sys.stderr)
    return EXIT_RUNTIME


def commands(args, con, pack, out_dir: Path) -> int:
    if args.command == "queue":
        print(report.render_queue(con, None if args.status == "all" else args.status))
        last = con.execute("SELECT MAX(id) m FROM queue WHERE status='pending'").fetchone()["m"]
        if args.status == "pending" and last:
            print(f"\nTo approve everything listed above that carries no flag:  bot approve --all --up-to {last} --by YOUR_NAME")
    elif args.command in ("approve", "reject"):
        status = "approved" if args.command == "approve" else "rejected"
        if not args.by.strip():
            print("ALERT [arguments] --by must name the person deciding", file=sys.stderr)
            return EXIT_DATA
        use_all, use_file = getattr(args, "all", False), getattr(args, "file", None)
        if sum(bool(x) for x in (use_all, use_file, args.id)) > 1:
            print("ALERT [arguments] give one of --id, --all or --file, not several", file=sys.stderr)
            return EXIT_DATA
        if use_file:
            try:
                decisions, unread = queue_ops.read_approvals_file(_path(use_file))
            except (OSError, ValueError, UnicodeDecodeError, csv.Error) as exc:
                print(f"ALERT [arguments] cannot read the approvals file {use_file}: {exc}", file=sys.stderr)
                return EXIT_DATA
            total, not_pending = 0, []
            for queue_id, verdict, note in decisions:
                changed, skipped = queue_ops.decide(con, [queue_id], verdict, args.by, note)
                total += changed
                not_pending += skipped
            print(f"{total} item(s) decided from {use_file} by {args.by}.")
            if not_pending:
                print(f"Not pending, left as they are: {not_pending}")
            for line in unread:
                print(f"Not understood, nothing done: {line}")
            return EXIT_OK
        flagged_left = []
        if use_all:
            if args.run is None and args.up_to is None:
                print("ALERT [arguments] --all needs --run N or --up-to ID, so nothing queued after you read the queue is approved unseen "
                      "('bot queue' prints the exact command)", file=sys.stderr)
                return EXIT_DATA
            shown = [r["id"] for r in con.execute("SELECT id FROM queue WHERE status='pending' AND (? IS NULL OR run_id=?) AND (? IS NULL OR id<=?) ORDER BY id",
                                                  (args.run, args.run, args.up_to, args.up_to))]
            ids = [i for i in queue_ops.pending_ids(con, include_flagged=args.include_flagged) if i in shown]
            flagged_left = [i for i in shown if i not in ids]
        else:
            ids = args.id
        if not ids:
            if flagged_left:
                print(f"Only flagged drafts are pending: {flagged_left}. Read them, then approve by --id or add --include-flagged.")
            else:
                print("Nothing to decide: give --id" + (", --all or --file." if args.command == "approve" else "."))
            return EXIT_OK
        changed, skipped = queue_ops.decide(con, ids, status, args.by, args.note)
        print(f"{changed} item(s) {status} by {args.by}.")
        if skipped:
            print(f"Not pending, left as they are: {skipped}")
        if flagged_left:
            print(f"Left pending because they carry a flag: {flagged_left}. Read them, then approve by --id or add --include-flagged.")
    elif args.command == "publish":
        try:
            result = queue_ops.publish(con, pack, out_dir, force=args.force)
        except queue_ops.PublishBlocked as exc:
            print(f"ALERT [publish] not published: the last run stopped with an alert, so approvals may be out of date: {exc}\n"
                  "Fix the cause and run again, or use 'bot publish --force' if you are sure.", file=sys.stderr)
            return EXIT_RUNTIME
        except OutboxError as exc:
            print(f"ALERT [outbox] {exc}", file=sys.stderr)
            return EXIT_RUNTIME
        except sqlite3.OperationalError:
            print("ALERT [busy] a run or another publish is using the memory file; try again when it has finished", file=sys.stderr)
            return EXIT_RUNTIME
        except OSError as exc:
            print(f"ALERT [outbox] the outbox file could not be written ({exc}). Memory is up to date; run 'bot publish' again once the folder is writable", file=sys.stderr)
            return EXIT_RUNTIME
        for queue_id in result["waiting"]:
            print(f"  #{queue_id} email kept back: the ads for its {pack.noun} are still waiting for a decision")
        print(f"{result['published']} approved item(s) published; {result['written']} record(s) written to {out_dir / 'outbox.jsonl'}. Nothing was sent anywhere.")
        for queue_id, why in result["withdrawn"]:
            print(f"  #{queue_id} withdrawn instead of published: {why}")
    elif args.command == "resolve":
        if not args.by.strip():
            print("ALERT [arguments] --by must name the person deciding", file=sys.stderr)
            return EXIT_DATA
        for handoff_id in args.id:
            print(queue_ops.resolve(con, handoff_id, args.by, unsubscribe=args.unsubscribe))
    elif args.command == "handoffs":
        print(report.render_handoffs(con, only_open=not args.all))
    elif args.command == "report":
        run_id = args.run or (con.execute("SELECT MAX(id) m FROM runs").fetchone()["m"] or 0)
        print(report.render_report(con, run_id))
    elif args.command == "status":
        for label, sql in [
            ("runs completed", "SELECT COUNT(*) FROM runs WHERE status='completed'"),
            (f"{pack.noun}s in memory", "SELECT COUNT(*) FROM items"),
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
