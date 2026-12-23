# Optional parts

The command line is the whole product. These are extras around it.

## Approval desk (optional web page)

The command line is the main interface and everything works without this. For a person who would rather click than type, there is one local page over the same memory file:

```bash
uv run bot ui --by Shane --open
```

While working on the page itself, `uv run python -m stockbot.web 8770 --watch` serves the hosted version locally and reloads the browser when `ui.html` or the Python code changes.

![Approval desk](approval-desk.jpg)

- **To approve:** one row per car or email with its one-line reason. Open a row to read the copy per channel, with character counts against each limit. Approve or reject one draft, one car, or everything without a flag. A flagged draft is only ever approved one at a time.
- **Edit:** a person can rewrite a waiting draft, within the same rules the writer is held to. In an ad the price stays the feed's price, no number may appear that the data does not hold, and the dealer line stays last and appears once; wording the code cannot verify is saved with a "read first" flag, so a bulk approval leaves it alone. In an email only the subject and the opening can change: the list of cars with prices, the unsubscribe line and the dealer line are written by code and are shown read-only. The stored draft is never changed: it is withdrawn and the edited text becomes a new waiting draft that still needs approval, and the edit is recorded as a decision with the editor's name.
- **For Shane:** hand-offs and flags, with the buyer's message and the one-line summary.
- **Published:** what was approved and written to the outbox file, and how many people have opted out.
- **Decisions:** every decision of every run with its reason, and the cost per role.

It calls the same functions as `bot approve`, `bot reject`, `bot resolve` and `bot publish`, so the approval gate is the same one, and the database triggers still refuse anything else. It cannot start a run and it sends nothing anywhere.

It is built to stay on one computer: it listens on 127.0.0.1 only, needs a per-start token that only the page it serves holds, refuses requests carrying another site's Host or Origin, loads nothing from the internet (no fonts, scripts or styles from outside; plain Python standard library, no new dependency), and places every value from the feed, the model or a buyer as text, never as markup, under a strict Content-Security-Policy.

## Hosted demo (optional)

The same page, hosted: **https://drive-wholesale-stock-bot.vercel.app**

Click Run Day 1, approve and publish, Run Day 2, then Run with no feed; "How to use this demo" in the sidebar explains each step. It is the same pipeline and the same approval functions as the command line; `stockbot/web.py` and `api/index.py` are the only extra code.

- **Where memory lives.** A serverless function keeps no files between requests, so the SQLite memory file and the output folder travel with the visitor's browser as one packed blob, signed by the server (HMAC). An edited blob is refused. Each visitor has a separate demo, and Start over begins again. The real deployment for the dealership is the command line with a memory file on disk; this is only a way to try it without installing anything.
- **Which model.** Runs use the offline stand-in (free, instant, deterministic) unless the visitor chooses Use real Claude. When the host sets a password the page asks for it on opening and every request must carry it, so a public link cannot spend the API key. A real run is the full pipeline with Claude and takes about a minute. Each demo is capped at six real runs.
- **What it cannot do.** It sends and publishes nothing: Publish writes the outbox file inside that same blob. The data is the fictional sample data. The MCP server is not used here (a serverless function should not start child processes); the files are read directly.

Host settings (environment variables): `STATE_SECRET` signs the blob, `DEMO_ACCESS_CODE` is the password the page asks for (real runs are only on when it is set), `ANTHROPIC_API_KEY` is the Claude key. To serve the hosted version on your own machine: `uv run python -m stockbot.web`.

## Previews

The approval desk shows each draft the way its channel would (a Marketplace listing, an Instagram post, a Meta ad, an email). The frame is illustrative; only the words are the draft. A photo appears only when the pack holds `photos/<stock number>.jpg`. The feed carries a photo count, not the photos, so seven of the sample cars have a sample picture of the same model from Wikimedia Commons (authors and licences in `skills/drive-wholesale/photos/CREDITS.md`) and the rest show a placeholder. The preview labels them "Sample photo"; they are never part of a draft or the outbox.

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
