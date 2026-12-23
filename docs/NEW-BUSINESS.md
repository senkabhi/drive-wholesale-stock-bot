# A new business or a rule change

Nothing about cars is in the code. A business is one folder: `SKILL.md` (rules and tone in prose, read by the writer and the reviewer) and `rules.yaml` (the same rules as values, enforced by code). `examples/tidewater-caravans/` is a second, invented business that runs on the same code with different file names, column names, statuses, thresholds, channels, reply categories and wording:

```bash
uv run bot --pack examples/tidewater-caravans/pack --state /tmp/van/bot.db --out /tmp/van/out run --date 2026-12-21 --data examples/tidewater-caravans/day1
```

It was run with real Claude API calls for both days and gave the right outcome for every row; the tests run it offline. A third trial business of another shape (a rental agency: weekly rent, no watch list, no photo count, a 5% threshold, its own word for sold) was also run with real calls for both days and gave the right outcome for every row after two additions it showed were missing: the price unit, and the offending word named in the flag. A fourth (a training provider: price per person, dates and seats instead of photos, cancelled and full sessions) needed no code: the pack was copied and changed, checked offline in three tries, and both days with real calls gave the right outcome for every row (59 and 36 seconds).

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

Two things the trials showed: copy the newest pack (an older one can carry a setting that has since been retired, and the run says which), and keep a column that changes every day, such as seats left, out of `detail_fields`, because a change of details on a live ad raises a flag.

**When a rule changes between runs.** Edit `rules.yaml` and run again. A file that cannot work stops the run with a message that names the rule: a number written as text, a mistyped key (`min_photo`: "did you mean advertise.min_photos?"), a key written twice, a list written as one word, a pattern that does not compile, an event listed as both sold and new, a business line too long for a channel, or a `SKILL.md` that is empty or written for another business. `min_price_drop` takes dollars (`500`) or a share of the old price (`"5%"`). A feed with no photo count: leave `feed.photos` out and set `min_photos: 0`. A business that prices by a unit sets `advertise.price_suffix` (`per week`): every price is then shown, and checked, with it. Each business needs its own `--state` and `--out`; those options are accepted before or after the command. Drafts written before the change are checked against the rules as they are now, at the start of the next run and again at publish: a draft that no longer fits (channel limit, removed channel, business line, photo minimum, newly banned wording) is withdrawn with the reason and written again under the new rules, including one that a person had already approved. Ads that are already live are not rewritten; that needs a new version through the queue.
