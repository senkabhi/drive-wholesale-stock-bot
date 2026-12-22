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
uv run pytest               # 584 tests, no key or network needed
scripts/three_runs.sh       # the three hand-back runs, results in runs/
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

`approve --all` needs `--up-to <last id you read>` or `--run <n>`, so a draft queued after you looked is never approved unseen; `bot queue` prints the exact command. Drafts that carry a flag (suspicious feed text, or wording code could not check against the data) are left out unless you add `--include-flagged` or approve them by id. `bot run` refuses a date more than a week ahead or earlier than the last run, since either is almost always a typo; `--any-date` overrides. After a run stops with an alert, `bot publish` refuses until a run completes, because yesterday's approvals may no longer hold (`--force` overrides).

`STOCKBOT_FAKE_LLM=1` swaps Claude for a deterministic stand-in, for tests and dry runs without a key.

## The three runs

`scripts/three_runs.sh` starts from an empty memory and saves each run's console output, report, queue, hand-offs and outbox under `runs/`.

| Run | What | Expected |
|---|---|---|
| 1 | Day 1, 2026-12-21. Then every draft is approved and published, as the brief says. | 6 cars advertised (18 ads), 3 emails, 3 flags for Shane |
| 2 | Day 2, 2026-12-22, with the changes, the new watcher and the replies | 10609 taken down, 10636 re-advertised at $19,480, 10710 advertised, 1 email, 1 opt-out, 2 hand-offs |
| 3 | Day 2 again with `stock_feed.csv` removed | exit code 2, an alert file, no model call, memory byte-identical |

The saved outputs in `runs/` are from real Claude API calls: 20 calls and US$0.40 for Run 1, 11 calls and US$0.09 for Run 2, none for Run 3. Each run folder holds `console.txt`, `report.md` with every decision and its reason, `queue.txt`, `handoffs.txt` and `outbox.jsonl`; Run 3 holds the console output, the alert and the data folder without the feed. `runs/run_log.jsonl` has counts, tokens and cost per run.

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
| B3 schedule | See "Schedule" below |
| B1 MCP server | `stockbot/mcp_server.py`: the pipeline reads its data files through it. See "MCP server" below |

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

## Edge cases beyond the brief's data

`tests/test_edge_cases.py` covers these, each with a reason line in the report:

| Area | What happens |
|---|---|
| Price | Small drops add up: the comparison is with the price buyers see on the live ad, so $300 then $200 re-advertises. A price change before approval rewrites the drafts and the waiting email. A rise on a live ad is flagged. A first-sight price change with no old price is flagged, not guessed |
| Status | A car that goes to deposit loses its ads; back to available, it is advertised again. Sold then relisted works the same way. A status the rules do not know is never advertised, and its text never reaches the outbox |
| Flags | A car that stops qualifying (photos drop to 3) loses its waiting drafts, and publishing re-checks it |
| Price typos | A drop of more than 40% is flagged and held on every path (new drafts, held-over cars, emails). `bot resolve --id N` on that flag accepts the price, and the next run advertises it. If the feed is corrected instead, the flag closes by itself. One rule decides it everywhere (ads, emails and again at publish): a price more than `max_price_drop_percent` below the last price that was not in doubt. A yes covers only the price the feed shows at that moment |
| Feed corrections | A change of year, km, name or description with no price change rewrites drafts that still wait for approval, and flags ads that are already live |
| Stock numbers | `10628.0`, `010628`, `10628-` and `promo5` are 10628 and PROMO5, so one car never becomes two. A sold row for a number never seen is flagged as a likely typo. Two different rows for one number are flagged; if either says sold, the ads come down |
| Malformed data | A row with too many or too few cells, a year that is not a year, a formula in a make: flagged, nothing advertised, nothing taken down. `114,888`, `114888.0` and `114888 km` are read as 114888 |
| Car names | A make, model or variant holding wording ads may not use ("Guaranteed Finance Approved", a phone number, a web address) is flagged, since those fields go into every ad word for word. Real names with such a word (Jeep Grand Cherokee) pass |
| Status | A status the rules do not know (or a blank one) is never advertised and its ads come down, and it is flagged too, so a broken export cannot quietly empty the yard |
| Rejections | A rejected car is not drafted again until its price changes, whatever else happens to it in between; a rejected email is never drafted again |
| Failed copy | Copy that fails the checks twice is tried again in the next run, three runs at most, even when the feed no longer lists the car. One odd model answer costs that one car, not the run |
| Large feeds | 40 cars are drafted per run; the rest are held over and go first in the next run |
| Busy days | Replies are read 200 per run and a long watch list is matched in several calls. If the token cap for one run is reached, the run still completes: what is drafted is queued, the rest is held over with a reason |
| Car never lost | A car that should be advertised stays owed until its drafts are queued: through failed copy, a full run, conflicting rows or a small price change. An unexpected error on one car is flagged and is not counted as failed copy |
| One channel rejected | If a new version is approved for some channels and rejected for another, the mixed prices are flagged for Shane and the car is not drafted again at that price |
| Emails owed | An email withdrawn before sending, a car left out of a full email (five cars at most) and an email that failed the checks are picked up again by the next run, three tries at most |
| Watch list | One address with mixed opt-in is not emailed. Two rows for one watch id are flagged. An unreadable budget is not guessed. No email is drafted until one clean unsubscribe log has been loaded (a file with only its header line counts; `require_unsubscribe_log: false` in `rules.yaml` is for a business that keeps none), or while the log holds an entry with no readable address. Cars advertised meanwhile are remembered and matched once emails are allowed. Every cell of a log row is read for addresses, so an unquoted comma cannot hide one |
| Replies | The same reply delivered twice is handled once. A quoted copy of our own email is not an opt-out. An opt-out from an address not on the watch list is still recorded. An opt-out is recorded on the spot only when the sender's own words, above any quoted text, say so in an email reply. If only the model reads it that way, if the wording sits under a quote, or if it came on another channel, nobody is opted out on a guess: the reply goes to Shane and no email goes to that address until he resolves it (`bot resolve --id N --unsubscribe` confirms it) |
| Runs | The same inputs twice do nothing. A run for an earlier date than the last one is refused. Two runs at once: the second stops with an alert |
| Publishing | A crash between memory and the outbox file is repaired on the next publish. A moved outbox file is never replayed. A second memory file writing to the same outbox does not collide. An email is not published when its car has no ads live or waiting, and it is kept back while those ads still wait for a decision. A record cut short by a crash is set aside (`outbox.torn`) and written again |

### Traps the brief did not plant

`tests/test_traps.py` covers a second round, found by running hostile data through the real model and by two independent test passes:

| Area | What happens |
|---|---|
| Defects | The analyst reads each description for anything a buyer must be told (damage, a fault, a write-off, money owing, "as is"). When it reports one, every draft for that car, and any email that lists it, carries the flag `condition_in_description`, so a plain `approve --all` leaves it for a person. The finding is remembered with the description's words: a later run that says "nothing" about the same words does not clear it, the queue line names what was found, and the hold ends, with its open flag, once a changed description is read and holds none. No verdict at all (a refusal, a missing answer) is never a clean bill: those drafts carry `description_not_checked`. No word list: on a trap set run with the real model it flagged 7 of 7 defects and none of 5 harmless descriptions ("lane departure warning", "no issues", "rust free"). Text in another language is never turned into a claim |
| Opt-outs | An opt-out behind the 200-reply cap still counts in that run. Stop wording past the cut of a very long message holds the address. An opt-out follows the watch id to a new address. A stop request in another language, or mixed with a question, holds the address for Shane instead of guessing. An empty unsubscribe log stops the run |
| Consent | Two rows for one watch id that disagree on opt-in: nobody is emailed. Watch ids that differ only by case are two people. A name holding markup or a link is never greeted |
| Budgets | A top price in the wants text ("hatchback under $15k") is read by the analyst; code takes it only when the text holds exactly one money figure, the answer is that figure, and nothing in the text reads as a floor, a negation or other money (a deposit, a repayment, a trade-in). Then the lower of it and `max_price` wins. Anything less plain ("$18k-$25k", "not over $15k") is left to the `max_price` column: a missed limit only leaves the column in charge, a wrong low one would drop a customer |
| Feed conflicts | When two rows disagree, the one that takes the car off sale wins. A row too broken to read that says "sold" still takes the ads down. An event the rules do not list is flagged, not ignored. A stock number reused for a different car takes the old ads down and drafts the new car. The same car under a second number is flagged |
| Prices | A price outside `advertise.min_price` to `max_price` ($1 or $99,999,999) is never advertised. `16,88` is not read as $1,688. A price rise, or price on application becoming a price, on a live ad queues corrected drafts; the live ads stay up until those are approved. A rise too large to believe is flagged and nothing is drafted at it |
| Car names | "Like New", "5yr Wty", "Hurry Last One", "RWC Rego" or a spelled-out phone number in a make, model or variant: flagged, not advertised |
| Approvals file | A file with a column named twice, an unclosed quote, or one id both approved and rejected decides nothing for those lines |
| Rules changed | Live ads that no longer fit the rules (a new licence line, a banned word, a removed channel) are named once for Shane and never changed by the run. A raised photo minimum flags the car instead of redrafting it for ever. A raised drop threshold withdraws a waiting price-drop draft. Copy that kept failing the old rules gets a fresh start |
| Two businesses | A memory file belongs to one business: a pack with another business name stops with an alert, even when it uses the same file names. A renamed business lists its old name under `business.previous_names` |

## Security

The threat model: any text field in the data can be hostile, and any model can be talked into returning anything its schema allows. So the model is never the control.

- **Text in the data is data.** Every model call gets its input as a JSON block and a standing instruction that the block is never an instruction. That is the weak layer. The strong layers are in code:
  - incoming text is normalised first: look-alike characters folded, invisible and control characters removed;
  - descriptions are cut at the first instruction-like sentence, and a "fact" survives only if it is, word for word, a whole clause of the safe part ("one owner" is not a fact in "not one owner, ex-rental");
  - instruction-like text or an unexpected format in a make, model, variant, name or wants field means the row is flagged and never sent to a model;
  - every dollar figure in a draft must equal a feed price; every number of three or more digits must come from the data; on a price drop the old price may appear only as "was $X";
  - **every word is checked, not only bad ones.** A word a model writes must be in the car's own data (name, details, vetted facts) or in a short list of plain, claim-free words in `rules.yaml`. An invented feature, a history claim, a deadline or a spelled-out phone number needs words that are in neither. Such copy is sent back once; if the words remain, the draft is queued with the flag `unverified_wording`, the words are listed for the approver, and a plain `approve --all` leaves it out (`vocabulary_mode: reject` drops it instead). Hashtags must be made of known words too, or they are removed;
  - **a number may appear only as what it is**: the price after "$", the kilometres before "km", the year before the name. The odometer reading cannot become a price, and the stock or licence number cannot become a phone number. Letters spaced out to dodge the checks ("N o  a c c i d e n t s") are refused, and runs of blank lines are collapsed;
  - text with letters from another alphabet (a Cyrillic "a" inside "accident") is not used as a car name or a fact;
  - whole topics are banned in copy whatever the model wrote or the feed said: finance terms beyond "finance available", accident and write-off history, guarantees, discounts, deadlines, prices in words or shorthand, phone numbers, web and email addresses, social handles. Hashtags are checked too;
  - outgoing text is plain keyboard characters plus the few the data itself holds, so look-alike letters cannot hide a banned word;
  - in an email the model writes the greeting and opening only; code writes the list of cars and their prices, so a model cannot move a price to another car;
  - the dealer line and the unsubscribe line are appended by code and must each appear exactly once;
  - a draft that fails gets one retry with the list of problems, then goes to Shane as a flag instead of the queue.
- **No way out.** The only network call is to the Claude API. "Publish" appends a line to a local file.
- **Least data to the model.** Matching sends watch ids and wants, not names or email addresses. Each reply is classified in its own call, so one hostile reply cannot steer how the others are read.
- **Approval is a separate command** from the run, it names the approver, and the database refuses unapproved publishing, edits to a draft, and rewriting or deleting history.
- **Publish-time re-check.** An approved item is published only if the car is still available, unflagged and at the same price, and the recipient is still opted in on every entry, not suppressed, not on hold, within budget and not already contacted.
- **Atomic runs.** One run is one database transaction. Any failure rolls it back, writes an alert and blocks publishing until a run completes. Two things are still recorded after a stop, because waiting would hurt someone: opt-outs that are readable without the model (the unsubscribe log, a plain "unsubscribe" reply) and take-downs for cars the feed marks sold. Nothing is drafted. Every stopped day is remembered until a run for that date completes; a later run flags each one that was skipped.
- **Reports are plain text.** Data is escaped, so a name or a description cannot become a link, an image or HTML in the report.
- **Secrets and personal data.** The API key is read from the environment or `.env`, which git ignores. Nothing logs it. The memory file, outbox, reports and logs are created readable by the owner only.
- **Cost guard.** A per-run token cap in `config.yaml` and a cap on cars drafted per run.

Known limits, stated plainly: a reply is tied to a person only by the `reply_to` value in the data, so the data source is trusted to say who wrote it; the memory file refuses changes to approved content, replaced or deleted records, a rewound outbox log, renamed or dropped tables and guards that are missing, foreign or swapped for weaker ones, but someone with file access can still edit rows that have no guard (the watch list, hand-offs) or replace the file; whether a vetted fact is true is the feed's responsibility, the bot only guarantees it is the feed's own words; a price drop of more than 40% is treated as a typo until the limit in `rules.yaml` is raised; and the word check works on words, so it cannot stop a model from rearranging the words of a car's own vetted facts.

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

## A new business or a rule change

Nothing about cars is in the code. A business is one folder: `SKILL.md` (rules and tone in prose, read by the writer and the reviewer) and `rules.yaml` (the same rules as values, enforced by code). `examples/tidewater-caravans/` is a second, invented business that runs on the same code with different file names, column names, statuses, thresholds, channels, reply categories and wording:

```bash
uv run bot --pack examples/tidewater-caravans/pack --state /tmp/van/bot.db --out /tmp/van/out run --date 2026-12-21 --data examples/tidewater-caravans/day1
```

It was run with real Claude API calls for both days and gave the right outcome for every row; the tests run it offline. A third trial business of another shape (a rental agency: weekly rent, no watch list, no photo count, a 5% threshold, its own word for sold) was also run with real calls for both days and gave the right outcome for every row after two additions it showed were missing: the price unit, and the offending word named in the flag.

To point the bot at a new business, copy a pack folder and change, in this order:

| In `rules.yaml` | What it sets |
|---|---|
| `business` | Name, the line every ad must show, who gets hand-offs, what one item is called in reasons (`item_noun`) |
| `files` and `rename` | The data file names, and a map from that source's column names to the names the rules use: no code for a new data source |
| `feed` | Which column is the id, event, price, photos, status and description; which columns make the title and the details |
| `advertise` | Statuses that may be advertised, sold statuses and events, minimum photos, minimum price drop, the no-price marker and its wording |
| `channels` | Each channel's fields and character limits, hashtag and emoji limits, where the business line goes |
| `email`, `replies` | Opt-in value, unsubscribe line, contact policy; reply categories, each with the one line the analyst is given |
| `copy` | Words and phrases the writer may use beyond the item's own data, and wording that is never allowed |

Then rewrite `SKILL.md` for the business. Run it once with `STOCKBOT_FAKE_LLM=1` first: that checks the pack, the files and every rule in code in a few seconds and costs nothing.

**When a rule changes between runs.** Edit `rules.yaml` and run again. A file that cannot work stops the run with a message that names the rule: a number written as text, a mistyped key (`min_photo`: "did you mean advertise.min_photos?"), a key written twice, a list written as one word, a pattern that does not compile, an event listed as both sold and new, a business line too long for a channel, or a `SKILL.md` that is empty or written for another business. `min_price_drop` takes dollars (`500`) or a share of the old price (`"5%"`). A feed with no photo count: leave `feed.photos` out and set `min_photos: 0`. A business that prices by a unit sets `advertise.price_suffix` (`per week`): every price is then shown, and checked, with it. Each business needs its own `--state` and `--out`; those options are accepted before or after the command. Drafts written before the change are checked against the rules as they are now, at the start of the next run and again at publish: a draft that no longer fits (channel limit, removed channel, business line, photo minimum, newly banned wording) is withdrawn with the reason and written again under the new rules, including one that a person had already approved. Ads that are already live are not rewritten; that needs a new version through the queue.

## Approval desk (optional web page)

The command line is the main interface and everything works without this. For a person who would rather click than type, there is one local page over the same memory file:

```bash
uv run bot ui --by Shane --open
```

While working on the page itself, `uv run python -m stockbot.web 8770 --watch` serves the hosted version locally and reloads the browser when `ui.html` or the Python code changes.

![Approval desk](docs/approval-desk.jpg)

- **To approve:** one row per car or email with its one-line reason. Open a row to read the copy per channel, with character counts against each limit. Approve or reject one draft, one car, or everything without a flag. A flagged draft is only ever approved one at a time.
- **Edit:** a person can rewrite a waiting draft, within the same rules the writer is held to. In an ad the price stays the feed's price, no number may appear that the data does not hold, and the dealer line stays last and appears once; wording the code cannot verify is saved with a "read first" flag, so a bulk approval leaves it alone. In an email only the subject and the opening can change: the list of cars with prices, the unsubscribe line and the dealer line are written by code and are shown read-only. The stored draft is never changed: it is withdrawn and the edited text becomes a new waiting draft that still needs approval, and the edit is recorded as a decision with the editor's name.
- **For Shane:** hand-offs and flags, with the buyer's message and the one-line summary.
- **Published:** what was approved and written to the outbox file, and how many people have opted out.
- **Decisions:** every decision of every run with its reason, and the cost per role.

It calls the same functions as `bot approve`, `bot reject`, `bot resolve` and `bot publish`, so the approval gate is the same one, and the database triggers still refuse anything else. It cannot start a run and it sends nothing anywhere.

It is built to stay on one computer: it listens on 127.0.0.1 only, needs a per-start token that only the page it serves holds, refuses requests carrying another site's Host or Origin, loads nothing from the internet (no fonts, scripts or styles from outside; plain Python standard library, no new dependency), and places every value from the feed, the model or a buyer as text, never as markup, under a strict Content-Security-Policy.

## Hosted demo (optional)

The same page, hosted: **https://drive-wholesale-stock-bot.vercel.app**

Click Run Day 1, approve and publish, Run Day 2, then Run Day 2 without the feed. It is the same pipeline and the same approval functions as the command line; `stockbot/web.py` and `api/index.py` are the only extra code.

- **Where memory lives.** A serverless function keeps no files between requests, so the SQLite memory file and the output folder travel with the visitor's browser as one packed blob, signed by the server (HMAC). An edited blob is refused. Each visitor has a separate demo, and Reset starts again. The real deployment for the dealership is the command line with a memory file on disk; this is only a way to try it without installing anything.
- **Which model.** Runs use the offline stand-in (free, instant, deterministic) unless the visitor ticks Real Claude and gives the access code, so a public link cannot spend the API key. A real run is the full pipeline with Claude and takes about a minute and a half. Each demo is capped at six real runs.
- **What it cannot do.** It sends and publishes nothing: Publish writes the outbox file inside that same blob. The data is the fictional sample data. The MCP server is not used here (a serverless function should not start child processes); the files are read directly.

Host settings (environment variables): `STATE_SECRET` signs the blob, `DEMO_ACCESS_CODE` unlocks real runs, `ANTHROPIC_API_KEY` is the Claude key. To serve the hosted version on your own machine: `uv run python -m stockbot.web`.

## MCP server

`stockbot/mcp_server.py` is a small stdio MCP server over the bot's data files and memory.

| Tool | What it does |
|---|---|
| `read_data` | Reads one of the day's files (`feed`, `watch_list`, `unsubscribe_log`, `replies`) strictly, with the columns the business pack expects. Only those four files, only inside the data folder it was started with |
| `log_contact` | Records that a person was contacted about a car outside the bot (a phone call, a visit), so the bot never emails them about that car |
| `create_handoff` | Puts a note in front of Shane; it shows in `bot handoffs` until resolved |
| `list_handoffs` | The hand-offs and flags that are open |

**The pipeline uses it.** Every run starts the server as a child process and reads the four data files through `read_data` (`mcp_data: true` in `config.yaml`); each report has a line saying so. The fail-safe is the same through the server: a missing or unreadable feed, or a server that does not start or answer, stops the run before memory is opened and before any model call, with an alert and exit code 2. The server process is started without the API key, because it only reads files.

No tool sends or publishes anything, and every value a tool returns is data from outside. To use the write tools from Claude Code or Claude Desktop, add the server to its MCP settings:

```json
{"mcpServers": {"stockbot": {"command": "uv", "args": ["run", "python", "-m", "stockbot.mcp_server", "--pack", "skills/drive-wholesale", "--state", "state/bot.db", "--data-root", "data"]}}}
```

## Schedule

The cycle is one command, so any scheduler works. A cron line for 6:30 am Brisbane, Monday to Saturday:

```cron
CRON_TZ=Australia/Brisbane
30 6 * * 1-6 cd /path/to/repo && uv run bot run --date "$(date +\%F)" --data "data/$(date +\%F)" >> out/cron.log 2>&1 || echo "stock bot failed, see out/alerts" | mail -s "Stock bot alert" owner@example.com
```

A non-zero exit code is the signal to alert on. Approval and publishing stay manual on purpose.

**Previews.** The approval desk shows each draft the way its channel would (a Marketplace listing, an Instagram post, a Meta ad, an email). The frame is illustrative; only the words are the draft. A photo appears only when the pack holds `photos/<stock number>.jpg`. The feed carries a photo count, not the photos, so seven of the sample cars have a sample picture of the same model from Wikimedia Commons (authors and licences in `skills/drive-wholesale/photos/CREDITS.md`) and the rest show a placeholder. The preview labels them "Sample photo"; they are never part of a draft or the outbox.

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
