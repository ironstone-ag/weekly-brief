# Weekly Brief

A weekly industry newsletter, researched and written for you and emailed to you, on
whatever you follow. Once a week it searches the web with Claude, writes a brief to
your instructions, and emails it: the brief in the body, readable on a phone, plus an
A4 PDF. The program calls itself **Correspondent**.

Your interests, your details and your prompt live in one settings file **outside this
repo**, so you can pull updates or share the code without sharing any of them.

## What you need

- Python 3.11 or later, on Linux (the scheduling below uses systemd).
- An [Anthropic API key](https://console.anthropic.com/), with web search enabled for
  your organisation in the Console. Each run is billed to you; a run with about 30
  searches on `claude-opus-5-5` has cost around US$2.
- A Gmail or Google Workspace account to send from.

## Set up

**1. Get the code and its libraries.**

```bash
git clone <this repo> weekly-brief && cd weekly-brief
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

**2. Create your settings file.**

```bash
mkdir -p ~/.config/weekly-brief && chmod 700 ~/.config/weekly-brief
cp config.example.toml ~/.config/weekly-brief/config.toml
```

Edit the copy. The people and interests in the example are made up. At least change:

| Setting | What it is |
|---|---|
| `[brief]` | The brief's name, and the author written into the PDF |
| `[email] to` | Where it is sent |
| `[agent] timezone` | Used for dates and the reporting week |
| `[sources] start_urls` | Sites it may open directly |
| `[prompt]` | Who you are, what to cover and leave out, your watch list, the tone |

The program reads `$WEEKLY_BRIEF_CONFIG` if set, otherwise
`~/.config/weekly-brief/config.toml`. `--config <path>` overrides both.

**3. Add your API key.**

```bash
echo 'ANTHROPIC_API_KEY=your-key-here' > ~/.config/weekly-brief/.env
chmod 600 ~/.config/weekly-brief/.env
```

**4. Let it send mail.** In [Google Cloud Console](https://console.cloud.google.com/):
create a project, enable the Gmail API, set up the OAuth consent screen with the
`gmail.send` scope, and create an OAuth client of type "Desktop app". Save its JSON as
`~/.config/weekly-brief/oauth_client.json`. Then:

```bash
.venv/bin/python run.py --authorize-gmail
```

Open the printed address in a browser and approve. The permission is send-only: it
cannot read or delete your mail. On a machine with no browser, first connect with
`ssh -L 8765:localhost:8765 you@that-machine`, run the command there, and open the
address on your own computer.

If your consent screen is "External" and still in "Testing", Google ends the sign-in
after 7 days. Publish the app (or use an "Internal" one on Workspace) to avoid that.

**5. Try it.**

```bash
.venv/bin/python run.py --mock     # no API cost: emails you a short sample
.venv/bin/python run.py            # a real run; takes a few minutes
```

With `dry_run = true` the email is labelled `[DRY RUN]`. Set it to `false` once the
briefs read well.

## Run it every week

Copy the two files in `deploy/systemd/` to `/etc/systemd/system/`, change `CHANGE_ME`
and the folders to yours, set the day and time in the timer, then:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now agent-correspondent.timer
sudo systemctl start agent-correspondent.service   # run one now
journalctl -u agent-correspondent -n 100           # see how it went
```

A failed run emails you the error. No email is sent if sending mail is what failed, or if
the run stops before it starts, for example because the settings file is missing or has a
mistake in it, so check `journalctl` when a brief doesn't arrive.

## Files

| File | What it is |
|---|---|
| `config.example.toml` | Example settings, with made-up interests |
| `prompt.md` | The general instructions: method and output format. `${...}` gaps are filled from `[prompt]` |
| `run.py` | Entry point: builds the prompt, keeps state, sends the email |
| `research.py` | The API loop: web search and fetch, `pause_turn` continuations |
| `render.py` | Markdown to PDF and to email HTML |
| `gmail.py` | Sends through the Gmail API with a send-only token |
| `tests/` | Offline tests: `.venv/bin/python -m unittest discover -s tests -v` |

Your settings folder also collects `reports/` (every brief as `.md` and `.pdf`),
`logs/` and `state.db` (what has already been covered, so it is not repeated).

## Tuning

- **Content:** edit `[prompt]`, especially `watch_list`. No restart needed.
- **Cost:** `fetch_max_uses` and `fetch_max_content_tokens` are the big levers, then
  `tool_versions = "filtered"` or a cheaper `[model] name`. The cost printed in the
  email footer knows the price of the default model only; add a `[pricing]` section
  (`input`, `output`, `cache_read`, `cache_write` in USD per million tokens, and
  `per_search` in USD) for another.
- **Coverage:** raise `search_max_uses` if it feels thin. "brief markers missing" in the
  footer means it ran out of room: raise `max_tokens`.

## Licence

MIT. See `LICENSE`.
