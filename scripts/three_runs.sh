#!/usr/bin/env bash
# Runs the three hand-back runs from a clean memory and saves what each one produced.
#   Run 1 = Day 1 (2026-12-21), then every draft is approved and published to the outbox.
#   Run 2 = Day 2 (2026-12-22) with the new feed, watchers and replies.
#   Run 3 = Day 2 again with the stock feed file removed: must stop cleanly.
# Usage: scripts/three_runs.sh [output folder, default: runs]
set -u
cd "$(dirname "$0")/.."
OUT="${1:-runs}"
if [ -e "$OUT" ]; then
  echo "'$OUT' already exists. Move it away or pass another folder, so old results are never mixed with new ones." >&2
  exit 1
fi
WORK="$OUT/work"
STATE="$OUT/state/bot.db"
mkdir -p "$OUT"
bot() { uv run -q bot --state "$STATE" --out "$WORK" "$@"; }
save() {  # save <run folder> <run number>: snapshot the queue, hand-offs, outbox and that run's report
  mkdir -p "$OUT/$1"
  bot queue --status all > "$OUT/$1/queue.txt"
  bot handoffs --all     > "$OUT/$1/handoffs.txt"
  [ -f "$WORK/outbox.jsonl" ] && cp "$WORK/outbox.jsonl" "$OUT/$1/outbox.jsonl"
  cp "$WORK"/reports/run-00"$2"-*.md "$OUT/$1/report.md" 2>/dev/null
  return 0
}

echo "=== RUN 1: Day 1, 2026-12-21 ==="
mkdir -p "$OUT/run1"
bot run --date 2026-12-21 --data data/day1 2>&1 | tee "$OUT/run1/console.txt"
echo "exit code: ${PIPESTATUS[0]}" | tee -a "$OUT/run1/console.txt"
save run1 1

echo
echo "=== Between the runs: a person approves every Day 1 draft, then publishes to the outbox ==="
{ bot approve --all --run 1 --include-flagged --by "${APPROVER:-Senka}"; bot publish; } 2>&1 | tee "$OUT/run1/approval.txt"
save run1 1

echo
echo "=== RUN 2: Day 2, 2026-12-22 ==="
mkdir -p "$OUT/run2"
bot run --date 2026-12-22 --data data/day2 2>&1 | tee "$OUT/run2/console.txt"
echo "exit code: ${PIPESTATUS[0]}" | tee -a "$OUT/run2/console.txt"
save run2 2

echo
echo "=== RUN 3: Day 2 again, stock feed file removed ==="
mkdir -p "$OUT/run3/data_without_feed"
cp data/day2/*.csv "$OUT/run3/data_without_feed/"
rm "$OUT/run3/data_without_feed/stock_feed.csv"
BEFORE=$(shasum -a 256 "$STATE" | cut -d' ' -f1)
bot run --date 2026-12-22 --data "$OUT/run3/data_without_feed" 2>&1 | tee "$OUT/run3/console.txt"
CODE=${PIPESTATUS[0]}
AFTER=$(shasum -a 256 "$STATE" | cut -d' ' -f1)
{
  echo "exit code: $CODE"
  echo "memory checksum before: $BEFORE"
  echo "memory checksum after:  $AFTER"
  [ "$BEFORE" = "$AFTER" ] && echo "memory unchanged: yes" || echo "memory unchanged: NO"
} | tee -a "$OUT/run3/console.txt"
cp "$WORK"/alerts/*.json "$OUT/run3/alert.json" 2>/dev/null
cp "$WORK/run_log.jsonl" "$OUT/run_log.jsonl"
echo
echo "Outputs of the three runs are in $OUT/run1, $OUT/run2 and $OUT/run3. Counts, tokens and cost per run: $OUT/run_log.jsonl"
