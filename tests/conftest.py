import shutil
from pathlib import Path

import pytest
import yaml

from stockbot import db, queue_ops
from stockbot.fake_llm import FakeLLM
from stockbot.pack import ROOT, load_config, load_pack
from stockbot.pipeline import execute


class Bot:
    """A bot with its own memory, output folder and copy of the business pack."""

    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.db_path = tmp / "bot.db"
        self.out = tmp / "out"
        self.pack_dir = tmp / "pack"
        shutil.copytree(ROOT / "skills" / "drive-wholesale", self.pack_dir)
        self.data = tmp / "data"
        shutil.copytree(ROOT / "data", self.data)
        self.config = load_config()
        self.config["mcp_data"] = False  # read the files directly: fast. The MCP path has its own tests.
        self.config["parallel_calls"] = 1  # one call at a time, so stateful stand-ins stay deterministic; test_traps covers side by side
        self.llm = None

    def set_rule(self, section: str, key: str, value):
        path = self.pack_dir / "rules.yaml"
        rules = yaml.safe_load(path.read_text())
        rules[section][key] = value
        path.write_text(yaml.safe_dump(rules))

    @property
    def pack(self):
        return load_pack(self.pack_dir)

    @property
    def con(self):
        return db.connect(self.db_path)

    def run(self, date: str, day: str, overrides=None, llm=None) -> int:
        self.llm = llm or FakeLLM(overrides)
        return execute(run_date=date, data_dir=self.data / day, pack=self.pack, config=self.config,
                       llm_factory=lambda: self.llm, db_path=self.db_path, out_dir=self.out)

    def day1(self, **kw) -> int:
        return self.run("2026-12-21", "day1", **kw)

    def day2(self, **kw) -> int:
        return self.run("2026-12-22", "day2", **kw)

    def approve_all(self):
        con = self.con
        return queue_ops.decide(con, queue_ops.pending_ids(con), "approved", "tester")

    def publish(self):
        return queue_ops.publish(self.con, self.pack, self.out)

    def rows(self, sql: str, *args):
        return self.con.execute(sql, args).fetchall()

    def decisions(self, subject: str):
        return [(r["action"], r["reason"]) for r in self.rows("SELECT * FROM decisions WHERE subject=? ORDER BY id", subject)]

    def outbox(self):
        import json
        path = self.out / "outbox.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.fixture
def bot(tmp_path):
    return Bot(tmp_path)
