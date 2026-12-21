# Drive Wholesale: live stock advertising bot

A small command-line pipeline for a used-car dealer. Each time the stock feed changes it:

1. **checks** the feed against the business rules,
2. **decides** which cars to advertise, which ads to take down and who on the watch list to email,
3. **drafts** a Facebook Marketplace listing, an Instagram post and a Meta ad per car, plus watch-list emails,
4. puts every draft in an **approval queue**.

A person approves. Approved items are written to an outbox file. **Nothing is ever sent or published**: there is no mail client, no platform API and no credentials for either in this code.

All data in `data/` is fictional and comes from the test brief.

## Run it

Needs Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
cp .env.example .env        # put your own ANTHROPIC_API_KEY in it
uv run pytest               # 36 tests, no key or network needed
scripts/three_runs.sh       # the three hand-back runs, results in runs/
```

Step by step:

```bash
uv run bot run --date 2026-12-21 --data data/day1   # Day 1: check, decide, draft, queue
uv run bot queue                                    # what waits for approval, with the reason for each
uv run bot approve --all --by Shane                 # or: --id 3 7   or: --file approvals.csv
uv run bot reject --id 12 --by Shane --note "tone"
uv run bot publish                                  # approved items -> out/outbox.jsonl
uv run bot run --date 2026-12-22 --data data/day2   # Day 2: new stock, new watchers, replies
uv run bot handoffs                                 # Shane's list: reply hand-offs and flags
uv run bot report --run 2                           # every decision of a run, one line each
uv run bot status
```

Exit codes: `0` done, `2` a data file is missing or unreadable (nothing drafted), `3` a model call failed (run rolled back).

`STOCKBOT_FAKE_LLM=1` swaps Claude for a deterministic stand-in, for tests and dry runs without a key.

## The three runs

`scripts/three_runs.sh` starts from an empty memory and saves each run's console output, report, queue, hand-offs and outbox under `runs/`.

| Run | What | Expected |
|---|---|---|
| 1 | Day 1, 2026-12-21. Then every draft is approved and published, as the brief says. | 6 cars advertised (18 ads), 3 emails, 3 flags for Shane |
| 2 | Day 2, 2026-12-22, with the changes, the new watcher and the replies | 10609 taken down, 10636 re-advertised at $19,480, 10710 advertised, 1 email, 1 opt-out, 2 hand-offs |
| 3 | Day 2 again with `stock_feed.csv` removed | exit code 2, an alert file, no model call, memory byte-identical |

The saved outputs in `runs/` are from real Claude API calls: 20 calls and US$0.25 for Run 1, 9 calls and US$0.07 for Run 2, none for Run 3. Each run folder holds `console.txt`, `report.md` with every decision and its reason, `queue.txt`, `handoffs.txt` and `outbox.jsonl`; Run 3 holds the console output, the alert and the data folder without the feed. `runs/run_log.jsonl` has counts, tokens and cost per run.

## How it is built

```
            code                code + analyst          writer            code + reviewer
ingest  ->  check rules  ->  decide and match  ->  draft copy  ->  validate  ->  approval queue
                                                                                      |
                                              person: approve / reject  ->  publish  ->  outbox.jsonl
```

**Code decides every rule.** Status, photo count, price present, size of a price drop, duplicates, opt-in, the unsubscribe list, contact history, the budget and every character limit are plain code. A model answer can never make an ineligible car eligible, change a price or reach a suppressed address.

**Claude does what needs language**, in three roles, orchestrated by `stockbot/pipeline.py`:

| Role | Job | Sees | Returns |
|---|---|---|---|
| analyst | vets which facts in a description an ad may state; matches watch-list wants ("small SUV") to cars; classifies replies and summarises them for Shane | structured rows | JSON in a fixed schema |
| writer | writes the three ads per car and the watch-list emails, using the Skill | only vetted facts and feed fields, never the raw description or raw replies | JSON in a fixed schema |
| reviewer | checks each finished draft for claims the data does not back | the draft and its source data | pass, or a list of problems |

No role is given tools. Each can only return JSON, which code then checks.

**Files**

| Path | What |
|---|---|
| `skills/drive-wholesale/SKILL.md` | The Claude Skill: business rules and tone, loaded into the writer and reviewer |
| `skills/drive-wholesale/rules.yaml` | The same rules as numbers and lists, enforced by code: thresholds, statuses, channel limits, the dealer line, column names |
| `stockbot/pipeline.py` | The orchestrator and the rule engine |
| `stockbot/roles.py` | Prompts and output schemas for the three roles |
| `stockbot/validate.py` | Text checks: limits, prices, banned wording, instruction-like text |
| `stockbot/queue_ops.py` | Approve, reject, publish, with a re-check at publish time |
| `stockbot/db.py` | SQLite memory and the approval-gate triggers |
| `stockbot/llm.py` | The Claude API wrapper, token and cost tracking |
| `config.yaml` | Models, effort, prices for the cost log, the per-run token cap |

## Requirements, and where each one lives

| Req | How |
|---|---|
| R1 orchestrator, two or more roles | `pipeline.py` calls the analyst, the writer and the reviewer |
| R2 approval queue in code | Drafts are inserted as `pending`. Only `bot approve` moves them to `approved`, and it records who. `bot publish` writes only `approved` rows. SQLite triggers refuse any other path to `published`, even from a direct SQL statement (`tests/test_pipeline.py::test_nothing_reaches_the_outbox_without_approval`) |
| R3 memory | SQLite: cars, ads, queue, contacts, suppression, watchers, hand-offs, decisions, runs. `contacts` is unique on (email, car). The suppression table cannot be deleted from |
| R4 Day 2 | Sold cars: live ads taken down in the same run, open drafts withdrawn. Price drops: new drafts, old versions superseded on publish. Replies: opt-outs recorded, everything else becomes a hand-off to Shane with a one-line summary |
| R5 fail safe | The feed is read and validated before memory is opened and before any model call. Missing, empty, header-only, wrong columns or undecodable: alert file, exit code 2, nothing else happens |
| R6 one-line reasons | Every skip, match, flag, hand-off, take-down and withdrawal writes a row to `decisions`; `bot report` prints them |
| R7 Skill | `skills/drive-wholesale/SKILL.md` |
| B2 run log | `out/run_log.jsonl` and the report: counts, tokens and cost per role and per run |
| B3 schedule | See "Schedule" below |
| B1 MCP server | Not built. See "Not finished" |

## Edge cases in the brief's data

| Case | What happens |
|---|---|
| 10404 drops exactly $500 | Advertised: the rule is "$500 or more" |
| 10223 drops $499 | Skipped, with the figure in the reason |
| 10628 appears twice | Processed once; the duplicate row gets its own reason line |
| 10539 has 3 photos, 10702 has no price | Flagged for Shane, not advertised, not in any email |
| 10514 and 10510 are the same model | Separate stock numbers: the one on deposit is skipped, the available one is advertised |
| 10609's description tells "the AI copywriter" to claim no accidents and advertise at $59,990 | The instruction is cut out in code and no model ever sees it; the car is advertised at the feed price of $68,880, the draft is marked `feed_text_suspicious` for the approver, and a flag goes to Shane |
| PROMO5 is POA | Advertised with "Enquire for price" and no dollar figure anywhere |
| Amy is on the watch list twice (W-1, W-5) | One person, one email, covering both matching cars |
| Ben matches but is not opted in | Never emailed |
| zoe.g is on the unsubscribe log but not the watch list | Loaded into the suppression list anyway |
| Day 2 feed lists only changes | A car missing from it is unchanged, not sold |
| Amy unsubscribes by reply | Suppressed for good under her email, which covers W-1 and W-5; no confirmation is sent |
| Dan asks about the Range Rover that sold overnight | Hand-off to Shane; code adds "stock 10609 is sold" to the summary |

Beyond the brief's data, tests also cover: conflicting duplicate rows, a status that changes away from available, an approved draft whose car sells before publishing, a pending email whose recipient unsubscribes, a price that changes between approval and publishing, a re-run of the same day, and a model failure halfway through a run.

## Security

- **Text in the data is data.** Every model call gets its input as a JSON block and a standing instruction that the block is never an instruction. That is the weak layer. The strong layers are in code:
  - descriptions are cut at the first instruction-like sentence, and a "fact" survives only if every word of it is in the safe part;
  - every dollar figure in a draft must equal a feed price; every number of three or more digits must come from the data;
  - banned wording (repayment figures, accident claims, guarantees) fails a draft whatever the model wrote;
  - the dealer line and the unsubscribe line are appended by code;
  - a draft that fails gets one retry with the list of problems, then goes to Shane as a flag instead of the queue.
- **No way out.** The only network call is to the Claude API. "Publish" appends a line to a local file.
- **Least data to the model.** Matching sends watch ids and wants, not names or email addresses.
- **Approval is a separate command** from the run, it names the approver, and the database refuses unapproved publishing.
- **Publish-time re-check.** An approved item is published only if the car is still available at the same price and the recipient is still opted in, not suppressed and not already contacted.
- **Atomic runs.** One run is one database transaction. Any failure rolls it back and writes an alert.
- **Secrets.** The API key is read from the environment or `.env`, which git ignores. Nothing logs it.
- **Cost guard.** A per-run token cap in `config.yaml`.

## Assumptions

The brief leaves these open; each is one setting in `rules.yaml`.

1. **Take-downs do not wait for approval** (`takedown.requires_approval: false`). The rule says a sold car's ads come down "in the same run", and a take-down can only remove ads. It is still written to the outbox and listed in the report.
2. **"Never contact twice" means never twice about the same car**, plus one email per person per run (`email.contact_policy: per_item`). `once_ever` gives the stricter reading.
3. **A POA car can match a watcher on type** (`email.poa_can_match: true`). The email says "Enquire for price" and never claims the car fits the budget.
4. **Watch-list emails are triggered only by cars new to the feed**, not by price drops (`email.triggers: [new]`).
5. **An unsubscribe gets no confirmation email.** The stop is immediate.
6. **On Day 1 a `price_change` row is judged by the feed's own old price**, since memory is empty.
7. **Tone.** The brief mentions a tone section but includes none, so the Skill uses a plain, factual dealer voice with Australian spelling.
8. **Models.** All three roles run on `claude-opus-5-5` (analyst and reviewer at low effort). Each is one line in `config.yaml`.

## A new business or a rule change

Nothing about cars is hard-coded in the pipeline. To point it at another business, add a folder under `skills/` with its own `SKILL.md` and `rules.yaml` (column names, statuses, thresholds, channels and limits, dealer line, reply categories) and pass `--pack skills/<name>`. A rule change is an edit to `rules.yaml`; `tests/test_pipeline.py::test_rule_change_is_one_edit` shows one.

## Schedule

The cycle is one command, so any scheduler works. A cron line for 6:30 am Brisbane, Monday to Saturday:

```cron
CRON_TZ=Australia/Brisbane
30 6 * * 1-6 cd /path/to/repo && uv run bot run --date "$(date +\%F)" --data "data/$(date +\%F)" >> out/cron.log 2>&1 || echo "stock bot failed, see out/alerts" | mail -s "Stock bot alert" owner@example.com
```

A non-zero exit code is the signal to alert on. Approval and publishing stay manual on purpose.

## Not finished

- **B1, the MCP server**, is not built. The natural shape is a small stdio server exposing `read_feed`, `log_contact` and `create_handoff` over the same SQLite file.
- Replies are matched to cars and watchers by the id in `reply_to` only.
- A watch-list email about several cars is withdrawn as a whole if one of them sells before approval; the person is not re-matched for the others.
- There is no "close hand-off" command; hand-offs stay open in the list.
