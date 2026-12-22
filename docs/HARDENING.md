# Hardening: what the bot does beyond the brief

The brief's own data and rules are covered in the [README](../README.md). This file lists everything else the code guards against. Each line has a test, and each guard came from a concrete failure found while testing: hostile data run through the real model, and several independent review passes.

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
| Budgets | Only the `max_price` column is a budget. A figure written into the free-text wants ("hatchback under $15k") is not read as a limit: every way of reading it either missed plain wordings or took a deposit, a repayment or a floor for a ceiling, and a limit that is too low drops a customer without a trace. |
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
