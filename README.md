# Drive Wholesale: live stock advertising bot

A small command-line pipeline for a used-car dealer. Each time the stock feed changes it:

1. **checks** the feed against the business rules,
2. **decides** which cars to advertise, which ads to take down and who on the watch list to email,
3. **drafts** a Facebook Marketplace listing, an Instagram post and a Meta ad per car, plus watch-list emails,
4. puts every draft in an **approval queue**.

A person approves. Approved items are written to an outbox file. **Nothing is ever sent or published**: there is no mail client, no platform API and no credentials for either in this code.

All data in `data/` is fictional and comes from the test brief.

**Where to look first.** The path the brief asks for is short: read the feed, apply the rules, call Claude in three roles, queue, approve, outbox.

| Read | For |
|---|---|
| `skills/drive-wholesale/SKILL.md` and `rules.yaml` | The business rules: prose for the writer, values for the code |
| `stockbot/roles.py` | The three Claude roles: prompts and output schemas |
| `stockbot/pipeline.py`: `execute`, then `process_feed`, `process_replies`, `draft_ads`, `match_and_email` | The daily cycle, in the order it runs |
| `stockbot/queue_ops.py` and the triggers in `stockbot/db.py` | The approval gate |
| `runs/run2/report.md` | Every Day 2 decision with its one-line reason |

Most of the remaining code is guards around that path, each with a test. They are listed in [docs/HARDENING.md](docs/HARDENING.md) so this page can stay short.

## Run it

Needs Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
cp .env.example .env        # put your own ANTHROPIC_API_KEY in it
uv run pytest               # 536 tests, no key or network needed
scripts/three_runs.sh demo  # the three hand-back runs into a new folder (runs/ holds the saved outputs)
```

Step by step:

```bash
uv run bot run --date 2026-12-21 --data data/day1   # Day 1: check, decide, draft, queue
uv run bot queue                                    # what waits for approval, with the reason for each
uv run bot approve --all --up-to 21 --by Shane      # or: --run 1   or: --id 3 7   or: --file approvals.csv
uv run bot reject --id 12 --by Shane --note "tone"
uv run bot publish                                  # approved items -> out/outbox.jsonl
uv run bot run --date 2026-12-22 --data data/day2   # Day 2: new stock, new watchers, replies
uv run bot handoffs                                 # Shane's list: reply hand-offs and flags
uv run bot resolve --id 4 --by Shane                # close a hand-off (--unsubscribe confirms an opt-out)
uv run bot report --run 2                           # every decision of a run, one line each
uv run bot status
```

Exit codes: `0` done, `2` a data file is missing or unreadable (nothing drafted), `3` a model call failed (run rolled back; readable opt-outs and take-downs for sold cars are still recorded).

`approve --all` needs `--up-to <last id you read>` or `--run <n>`, so a draft queued after you looked is never approved unseen; `bot queue` prints the exact command. Drafts that carry a flag are left out unless you add `--include-flagged` or approve them by id. `STOCKBOT_FAKE_LLM=1` swaps Claude for a deterministic stand-in, for tests and dry runs without a key.

## The three runs

`scripts/three_runs.sh <folder>` starts from an empty memory and saves each run's console output, report, queue, hand-offs and outbox in that folder. It refuses a folder that already exists, so old results are never mixed with new ones; `runs/` in this repo holds the outputs handed back.

| Run | What | Expected |
|---|---|---|
| 1 | Day 1, 2026-12-21. Then every draft is approved and published, as the brief says. | 6 cars advertised (18 ads), 3 emails, 3 flags for Shane |
| 2 | Day 2, 2026-12-22, with the changes, the new watcher and the replies | 10609 taken down, 10636 re-advertised at $19,480, 10710 advertised, 1 email, 1 opt-out, 2 hand-offs |
| 3 | Day 2 again with `stock_feed.csv` removed | exit code 2, an alert file, no model call, memory byte-identical |

The saved outputs in `runs/` are from real Claude API calls: 20 calls and US$0.39 for Run 1, 12 calls and US$0.12 for Run 2, none for Run 3. Each run folder holds `console.txt`, `report.md` with every decision and its reason, `queue.txt`, `handoffs.txt` and `outbox.jsonl`; Run 3 holds the console output, the alert and the data folder without the feed. `runs/run_log.jsonl` has counts, tokens and cost per run.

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
| analyst | vets which facts in a description an ad may state, and reports a defect a buyer must be told about; matches watch-list wants ("small SUV") to cars; classifies replies and summarises them for Shane | structured rows | JSON in a fixed schema |
| writer | writes the three ads per car, and the subject and opening of each watch-list email, using the Skill. The list of cars and prices in an email is built by code | only vetted facts and feed fields, never the raw description or raw replies | JSON in a fixed schema |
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
| R2 approval queue in code | Drafts are inserted as `pending`. Only `bot approve` moves them to `approved`, and it records who. `bot publish` writes only `approved` rows. SQLite triggers refuse any other path to `published`, any change to a draft's content, any rewrite of who decided, and any delete, even from a direct SQL statement (`tests/test_pipeline.py::test_nothing_reaches_the_outbox_without_approval`, `tests/test_edge_cases.py::test_insert_or_replace_cannot_slip_past_the_gate`) |
| R3 memory | SQLite: cars, ads, queue, contacts, suppression, watchers, hand-offs, decisions, runs. `contacts` is unique on (email, car). Contact records and opt-outs cannot be deleted or changed. An outbox log records what was written to the file, so moving or rotating the file never replays anything |
| R4 Day 2 | Sold cars: live ads taken down in the same run, open drafts withdrawn. Price drops: new drafts, old versions superseded on publish. Replies: opt-outs recorded, everything else becomes a hand-off to Shane with a one-line summary |
| R5 fail safe | The feed is read and validated before memory is opened and before any model call. Missing, empty, header-only, wrong or repeated columns, broken quoting or undecodable: alert file, exit code 2, nothing else happens. The same goes for a watch list, unsubscribe log or replies file that is present but lacks a column the rules rely on. Publishing is then blocked until a run completes |
| R6 one-line reasons | Every skip, match, flag, hand-off, take-down and withdrawal writes a row to `decisions`; `bot report` prints them |
| R7 Skill | `skills/drive-wholesale/SKILL.md` |
| B2 run log | `out/run_log.jsonl` and the report: counts, tokens and cost per role and per run |
| B3 schedule | A cron line, under "Bonus and optional parts" |
| B1 MCP server | `stockbot/mcp_server.py`: the pipeline reads its data files through it. Details in [docs/EXTRAS.md](docs/EXTRAS.md#mcp-server) |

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

## Security in short

Any text field in the data can be hostile, and a model can be talked into returning anything its schema allows. So the model is never the control.

- **Text in the data is data.** Instruction-like text is cut out in code before any model call, and the draft is flagged for the approver.
- **Prices and claims come from the feed only.** Every dollar figure in a draft must equal a feed price; a fact must be the feed's own words; banned topics are refused whatever the model wrote.
- **Code writes the fixed parts.** The dealer line, the unsubscribe line and the list of cars and prices in an email.
- **Approval is a separate command**, names the approver, and the database refuses any other path to the outbox. Publishing re-checks each item.
- **One run is one transaction.** A failure rolls it back, writes an alert and blocks publishing until a run completes.
- **No way out.** The only network call is to the Claude API. "Publish" appends a line to a local file.

The full list, with known limits, is in [docs/HARDENING.md](docs/HARDENING.md#security).

## Assumptions

The brief leaves these open; each is one setting in `rules.yaml`.

1. **Take-downs do not wait for approval** (`takedown.requires_approval: false`). The rule says a sold car's ads come down "in the same run", and a take-down can only remove ads. It is still written to the outbox and listed in the report.
2. **"Never contact twice" means never twice about the same car**, plus one email per person per run (`email.contact_policy: per_item`). `once_ever` gives the stricter reading.
3. **A POA car can match a watcher on type** (`email.poa_can_match: true`). The email says "Enquire for price" and never claims the car fits the budget.
4. **Watch-list emails are triggered only by cars new to the feed**, not by price drops (`email.triggers: [new]`). A watcher who joins later is told about cars that arrive after that, not about stock already advertised.
5. **An unsubscribe gets no confirmation email.** The stop is immediate.
6. **On Day 1 a `price_change` row is judged by the feed's own old price**, since memory is empty.
7. **Tone.** The brief mentions a tone section but includes none, so the Skill uses a plain, factual dealer voice with Australian spelling.
8. **Models.** All three roles run on `claude-opus-5-5` (analyst and reviewer at low effort). Each is one line in `config.yaml`.

## Bonus and optional parts

| Part | Where |
|---|---|
| B1 MCP server | `stockbot/mcp_server.py`. Every run reads its four data files through it. Tools and setup: [docs/EXTRAS.md](docs/EXTRAS.md#mcp-server) |
| B2 cost log | `out/run_log.jsonl` and each report: counts, tokens and cost per role and per run |
| B3 schedule | One command, so any scheduler works; a cron line is below |
| Stage 2: a new business or a changed rule | One folder (`SKILL.md` and `rules.yaml`), no code. `examples/tidewater-caravans/` is a second business on the same code. Steps: [docs/NEW-BUSINESS.md](docs/NEW-BUSINESS.md) |
| Approval desk | `uv run bot ui --by Shane --open`: a local page over the same approval functions. [docs/EXTRAS.md](docs/EXTRAS.md) |
| Hosted demo | https://drive-wholesale-stock-bot.vercel.app, the same page with memory kept in the browser. It asks for a password; runs use an offline stand-in, and Use real Claude switches to the real model |

```cron
CRON_TZ=Australia/Brisbane
30 6 * * 1-6 cd /path/to/repo && uv run bot run --date "$(date +\%F)" --data "data/$(date +\%F)" >> out/cron.log 2>&1 || echo "stock bot failed, see out/alerts" | mail -s "Stock bot alert" owner@example.com
```

A non-zero exit code is the signal to alert on. Approval and publishing stay manual on purpose.

## Going live

What changes between this test and the bot running at Drive Wholesale. Nothing here is built; it is the plan.

- **Publishing.** The outbox stays the hand-over point: a small publisher reads approved lines and posts them, so the approval gate does not move. Meta ads and Instagram posts can go through Meta's own APIs with the dealership's business account. Facebook Marketplace has, as far as I know, no public API for posting a listing, so that channel stays a paste from the outbox by Shane until Meta's current options for dealers are checked. I would rather say that now than promise it.
- **Email.** Through a transactional provider with the unsubscribe line and a one-click unsubscribe header; replies and unsubscribes come back into `replies.csv` and the unsubscribe log, which the bot already reads.
- **Where the feed comes from.** The dealer system's export, dropped in a dated folder before the scheduled run. The bot never scrapes.
- **Cost.** Measured on the brief's data with real Claude calls: US$0.39 for the first day (12 rows, every car new) and US$0.12 for a day with three changes. At that size a month is roughly US$5 to US$12. The cost log shows it per run and per role.
- **Shane's time.** About 20 drafts on the first day and under 10 on a normal one. Clean drafts are approved in one step; flagged ones are read first.
- **What to measure first.** How many drafts Shane approves without editing, how many he rejects and why, and how long a new car takes from feed to live ad. Those numbers decide what to tune: the Skill's tone, the allowed wording, or the rules.
- **First two weeks.** Run it beside the current process with nothing published automatically, compare, then switch on one channel at a time.

## Not finished

- The pipeline uses the MCP server for reading data only. `log_contact` and `create_handoff` are there for a person's own Claude session; the pipeline writes its own contacts and hand-offs inside the run's single transaction, so a run is still all or nothing.
- A stopped run records opt-outs and sold-car take-downs only. A car that went to deposit, a new car or a reply that needs a person waits until that day's run is repeated; publishing is blocked in the meantime, and the next run flags a stopped day that was skipped.
- A reply cannot be authenticated beyond the `reply_to` value the data gives.
- Whether a description mentions a defect is the analyst's judgement, so it can miss one or flag a harmless line; a flag only holds drafts for a person. Feed-stated history claims ("one owner") are advertised as the feed gives them; the bot cannot verify them.
- The watch list is read as additions and changes: a person missing from today's file stays on it. Removing someone needs the unsubscribe log or an opt-in of N.
- Year and odometer values are checked for shape, not for plausibility (a 1900 model year passes).
- A feed with thousands of broken rows raises one flag per row.
- Not expressible in `rules.yaml` yet: a price range per item, more than one email per person per run, taking back an approval.
- A draft rewritten because the rules changed is written as a plain listing: a price-drop draft loses its "was $X" line. Live ads are not rewritten after a rule change.
- The writer's first drafts are requested a few cars ahead, side by side (`parallel_calls` in `config.yaml`; near the token cap the look-ahead shrinks to one at a time, and it stops when the run stops); review calls and emails still run one after another. The three runs take about 80 seconds.
- After a partial approval (two of three channels approved), a later correction or small price change withdraws the third draft and does not write it again; the withdrawal has a reason line, and the channel comes back when the car is next re-advertised.
