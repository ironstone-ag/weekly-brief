#!/usr/bin/env python3
"""Correspondent — a weekly industry brief on whatever you follow, emailed to you.

Everything personal is in one settings file outside the repo: $WEEKLY_BRIEF_CONFIG,
or ~/.config/weekly-brief/config.toml. See README.md and config.example.toml.

Usage:
  run.py                 normal run (respects dry_run in the settings file)
  run.py --mock             no API call; canned brief to test PDF + email end to end
  run.py --no-post          write the report and PDF but send nothing
  run.py --live             no [DRY RUN] label even if dry_run = true
  run.py --dry-run          [DRY RUN] label even if dry_run = false
  run.py --authorize-gmail  one-time Gmail approval (send-only), via SSH tunnel
"""
from __future__ import annotations

import argparse
import logging
import os
import sqlite3
import sys
import time
import tomllib
from datetime import datetime, timedelta
from pathlib import Path
from string import Template
from types import SimpleNamespace
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from research import build_tools, research  # noqa: E402

log = logging.getLogger("correspondent")

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id            INTEGER PRIMARY KEY,
  started_at    TEXT NOT NULL,
  finished_at   TEXT,
  status        TEXT NOT NULL,            -- 'running' | 'ok' | 'failed'
  dry_run       INTEGER,
  mock          INTEGER,
  model         TEXT,
  window_start  TEXT,
  window_end    TEXT,
  requests      INTEGER,
  input_tokens  INTEGER,
  output_tokens INTEGER,
  cache_read_tokens INTEGER,
  web_searches  INTEGER,
  web_fetches   INTEGER,
  report_path   TEXT,
  error         TEXT
);
CREATE TABLE IF NOT EXISTS cited_sources (
  url           TEXT PRIMARY KEY,
  title         TEXT,
  first_run_id  INTEGER REFERENCES runs(id),
  first_seen    TEXT NOT NULL,
  times_cited   INTEGER DEFAULT 1,
  last_seen     TEXT NOT NULL
);
"""


# USD per million tokens (per_search in USD). Claude Opus 5.5 list prices, Oct 2026;
# override with a [pricing] section in the settings file if the model or prices change.
DEFAULT_PRICING = {"claude-opus-5-5": {"input": 4.0, "output": 20.0, "cache_read": 0.20,
                                       "cache_write": 5.0, "per_search": 0.01}}


def estimate_cost(u, prices: dict | None) -> float | None:
    if not prices:
        return None
    return ((u.input_tokens * prices["input"] + u.output_tokens * prices["output"]
             + u.cache_read_input_tokens * prices["cache_read"]
             + u.cache_creation_input_tokens * prices["cache_write"]) / 1e6
            + u.web_search_requests * prices["per_search"])


# ── config & environment ──────────────────────────────────────────────────────

def load_env_file(path: str) -> None:
    """Minimal KEY=VALUE loader. Never overrides variables already set."""
    p = Path(path)
    try:
        lines = p.read_text().splitlines()
    except (FileNotFoundError, PermissionError):
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:]
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        os.environ.setdefault(key, val)


CONFIG_ENV = "WEEKLY_BRIEF_CONFIG"
DEFAULT_CONFIG = "~/.config/weekly-brief/config.toml"

# Settings that name a file or folder. "~" is expanded; a relative path is taken from
# the folder the settings file is in.
PATH_KEYS = {"agent": ("reports_dir", "logs_dir", "state_db", "shared_knowledge_dir", "env_file"),
             "email": ("oauth_client_file", "token_file")}


def default_config_path() -> Path:
    return Path(os.environ.get(CONFIG_ENV) or DEFAULT_CONFIG).expanduser()


def load_config(path: Path) -> dict:
    path = path.expanduser().resolve()
    try:
        with path.open("rb") as f:
            cfg = tomllib.load(f)
    except FileNotFoundError:
        raise SystemExit(f"no settings file at {path}; copy config.example.toml there "
                         f"(or point {CONFIG_ENV} at yours) and edit it") from None
    cfg["agent"].setdefault("env_file", ".env")
    for section, keys in PATH_KEYS.items():
        for key in keys:
            if cfg[section].get(key):
                cfg[section][key] = str(path.parent / Path(cfg[section][key]).expanduser())
    return cfg


def setup_logging(logs_dir: Path, stamp: str) -> None:
    logs_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    log.setLevel(logging.INFO)
    for h in (logging.StreamHandler(sys.stdout), logging.FileHandler(logs_dir / f"{stamp}.log")):
        h.setFormatter(fmt)
        log.addHandler(h)


# ── state ────────────────────────────────────────────────────────────────────

def open_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    cols = {r[1] for r in db.execute("PRAGMA table_info(runs)")}
    for col, typ in (("cache_write_tokens", "INTEGER"), ("cost_usd", "REAL")):
        if col not in cols:
            db.execute(f"ALTER TABLE runs ADD COLUMN {col} {typ}")
    db.commit()
    return db


def covered_urls(db: sqlite3.Connection, since: datetime, limit: int) -> list[tuple[str, str]]:
    rows = db.execute(
        "SELECT url, title FROM cited_sources WHERE last_seen >= ? "
        "ORDER BY last_seen DESC LIMIT ?", (since.isoformat(), limit)).fetchall()
    return [(u, t or "") for u, t in rows]


def record_sources(db: sqlite3.Connection, run_id: int, sources, now: datetime) -> None:
    ts = now.isoformat()
    for url, title in sources:
        db.execute(
            "INSERT INTO cited_sources (url, title, first_run_id, first_seen, last_seen) "
            "VALUES (?, ?, ?, ?, ?) ON CONFLICT(url) DO UPDATE SET "
            "times_cited = times_cited + 1, last_seen = excluded.last_seen",
            (url, title, run_id, ts, ts))


# ── prompt assembly ──────────────────────────────────────────────────────────

def build_system(cfg: dict) -> list[dict]:
    p = {k: v.strip("\n") for k, v in cfg["prompt"].items()}
    p["brief_name"] = cfg["brief"]["name"]
    try:
        parts = [Template((HERE / "prompt.md").read_text()).substitute(p)]
    except KeyError as e:
        raise RuntimeError(f"the settings file has no [prompt] {e.args[0]}") from None
    if p.get("watch_list"):
        parts.append(p["watch_list"] + "\n")
    kdir = cfg["agent"].get("shared_knowledge_dir")
    if kdir and Path(kdir).is_dir():
        kdir = Path(kdir)
        for f in sorted(kdir.glob("*.md")):
            parts.append(f"# Shared knowledge: {f.name}\n\n{f.read_text()}")
    text = "\n\n---\n\n".join(parts)
    # Cache the stable system prompt across pause_turn continuations.
    return [{"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}]


def previous_brief(reports_dir: Path, before: str, max_chars: int) -> tuple[str, str] | None:
    files = sorted(p for p in reports_dir.glob("*.md")
                   if p.stem[:10] < before and "mock" not in p.stem)
    if not files:
        return None
    f = files[-1]
    text = f.read_text()
    if len(text) > max_chars:
        text = text[:max_chars] + "\n\n[truncated]"
    return f.stem, text


def build_user_message(cfg: dict, now: datetime, window_start: datetime,
                       prev: tuple[str, str] | None, covered: list[tuple[str, str]]) -> str:
    fmt = "%A %d %B %Y"
    lines = [
        f"Today is {now.strftime(fmt)} ({cfg['agent']['timezone']}).",
        f"Reporting window: {window_start.strftime(fmt)} to {now.strftime(fmt)}.",
        f"Week ending date for the title: {now.strftime('%d %B %Y').lstrip('0')}.",
        "",
        f"Research and write this week's {cfg['brief']['name']} per your charter and watch list.",
        "",
        "Starting points you may open directly (search remains your primary method):",
        *[f"- {u}" for u in cfg["sources"].get("start_urls", [])],
    ]
    if covered:
        lines += ["", "Already covered in recent briefs. Do not repeat these unless there is "
                      "a material new development:",
                  *[f"- {t} <{u}>" if t else f"- <{u}>" for u, t in covered]]
    if prev:
        lines += ["", f"Previous brief ({prev[0]}), for continuity and errata only. "
                      "Do not repeat its items:", "<previous_brief>", prev[1], "</previous_brief>"]
    lines += ["", "Finish with the brief between the marker lines <<<BRIEF>>> and "
                  "<<<END BRIEF>>>, exactly as the output contract specifies."]
    return "\n".join(lines)


def finalise(brief: str, sources: list[tuple[str, str]], cfg: dict, dry: bool) -> str:
    out = brief.rstrip()
    if sources:
        out += "\n\n## Sources\n" + "\n".join(f"- [{t}](<{u}>)" for u, t in sources[:40])
    if dry:
        out = ("_Dry run. Set dry_run = false in the settings file once these read well._\n\n"
               + out)
    return out + "\n"


# ── delivery ─────────────────────────────────────────────────────────────────

def api_headers() -> dict:
    """Keys linked to an account rather than one workspace must name the workspace."""
    ws = os.environ.get("ANTHROPIC_WORKSPACE_ID", "").strip()
    return {"anthropic-workspace-id": ws} if ws else {}


def render_pdf(cfg: dict, report_path: Path, text: str) -> Path:
    import render
    b = cfg["brief"]
    return render.to_pdf(text, report_path.with_suffix(".pdf"), author=b.get("author", ""),
                         subject=b.get("pdf_subject", ""), default_title=f"The {b['name']}")


def deliver(cfg: dict, report_path: Path, text: str, dry: bool, run_line: str) -> str:
    """Render the PDF, then email it to yourself with the brief in the body."""
    import gmail
    import render
    e = cfg["email"]
    pdf_path = render_pdf(cfg, report_path, text)
    subject = (e.get("subject_prefix", "") + ("[DRY RUN] " if dry else "")
               + render.title_of(text, default=f"The {cfg['brief']['name']}"))
    if e.get("body", "full") == "summary":
        opening = [b for b in text.split("\n\n") if b.strip() and not b.startswith("#")][:2]
        body_md = "\n\n".join(opening) + "\n\nThe full brief is attached as a PDF."
    else:
        body_md = text
    msg = gmail.build_message(
        e["to"], subject, f"{body_md}\n\n-- \n{run_line}",
        render.to_email_html(body_md, footer=run_line),
        [(pdf_path.name, pdf_path.read_bytes(), "application/pdf")])
    gmail.send(gmail.load(e["token_file"]), msg, e.get("api_base", "https://gmail.googleapis.com"))
    return f"emailed to {e['to']} with {pdf_path.name} ({pdf_path.stat().st_size // 1024} KB)"


def notify_failure(cfg: dict, stamp: str, run_id: int, err: Exception) -> None:
    try:
        import gmail
        e = cfg["email"]
        body = (f"Correspondent run {run_id} failed on {stamp}.\n\n"
                f"{type(err).__name__}: {str(err)[:3000]}\n\n"
                "Details: journalctl -u agent-correspondent -n 200\n")
        msg = gmail.build_message(e["to"], f"{e.get('subject_prefix', '')}Correspondent run failed ({stamp})",
                                  body, f"<pre>{__import__('html').escape(body)}</pre>")
        gmail.send(gmail.load(e["token_file"]), msg, e.get("api_base", "https://gmail.googleapis.com"))
    except Exception as e:  # never let alerting failures mask the real outcome
        log.error("could not send failure email: %s", e)


# ── mock client (for --mock) ─────────────────────────────────────────────────

class _MockStream:
    def __init__(self, msg): self.msg = msg
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def get_final_message(self): return self.msg


class MockClient:
    """Two-request turn: first pauses mid-research, second finishes the brief."""

    def __init__(self):
        self.calls = []
        self.messages = SimpleNamespace(stream=self._stream)

    def _stream(self, **kw):
        self.calls.append(kw)
        u = lambda i, o, s, f: SimpleNamespace(
            input_tokens=i, output_tokens=o, cache_read_input_tokens=0,
            cache_creation_input_tokens=0,
            server_tool_use=SimpleNamespace(web_search_requests=s, web_fetch_requests=f))
        T = lambda **k: SimpleNamespace(**k)
        if len(self.calls) == 1:
            return _MockStream(T(stop_reason="pause_turn", usage=u(9000, 300, 2, 0), content=[
                T(type="text", text="Searching this week's news.", citations=None),
                T(type="server_tool_use", id="srvtoolu_1", name="web_search",
                  input={"query": "industry news"}),
                T(type="web_search_tool_result", tool_use_id="srvtoolu_1", content=[]),
            ]))
        cite = T(type="web_search_result_location", url="https://example.com/mock-article",
                 title="Mock article", cited_text="x")
        return _MockStream(T(stop_reason="end_turn", usage=u(12000, 900, 1, 1), content=[
            T(type="server_tool_use", id="srvtoolu_2", name="web_fetch",
              input={"url": "https://example.com/mock-article"}),
            T(type="web_fetch_tool_result", tool_use_id="srvtoolu_2", content={}),
            T(type="text", text="<<<BRIEF>>>\n# Weekly brief — mock run\n\n"
                                "This is a wiring test. No API call was made.\n\n## Test item\n\n",
              citations=None),
            T(type="text", text="A mock item with a citation.", citations=[cite]),
            T(type="text", text="\n\n**Why it matters:** proves the pipeline end to end.\n"
                                "<<<END BRIEF>>>", citations=None),
        ]))


# ── main ─────────────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(default_config_path()),
                    help=f"settings file (default: ${CONFIG_ENV}, else {DEFAULT_CONFIG})")
    ap.add_argument("--mock", action="store_true")
    ap.add_argument("--no-post", action="store_true")
    ap.add_argument("--authorize-gmail", action="store_true")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--live", action="store_true")
    g.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    cfg = load_config(Path(args.config))
    a = cfg["agent"]
    load_env_file(a["env_file"])

    if args.authorize_gmail:
        import gmail
        e = cfg["email"]
        gmail.authorize(e["oauth_client_file"], e["token_file"], int(e.get("oauth_port", 8765)))
        print(f"Saved send-only Gmail token to {e['token_file']}")
        return 0

    tz = ZoneInfo(a["timezone"])
    now = datetime.now(tz)
    stamp = now.strftime("%Y-%m-%d")
    dry = (a.get("dry_run", True) or args.dry_run) and not args.live

    setup_logging(Path(a["logs_dir"]), stamp)
    reports_dir = Path(a["reports_dir"])
    reports_dir.mkdir(parents=True, exist_ok=True)
    db = open_db(Path(a["state_db"]))
    window_start = now - timedelta(days=int(a.get("window_days", 7)))
    m, t, c = cfg["model"], cfg["tools"], cfg["continuity"]

    cur = db.execute(
        "INSERT INTO runs (started_at, status, dry_run, mock, model, window_start, window_end) "
        "VALUES (?, 'running', ?, ?, ?, ?, ?)",
        (now.isoformat(), int(dry), int(args.mock), m["name"],
         window_start.isoformat(), now.isoformat()))
    run_id = cur.lastrowid
    db.commit()
    t0 = time.monotonic()
    log.info("run %s start · model=%s dry_run=%s mock=%s", run_id, m["name"], dry, args.mock)

    try:
        system = build_system(cfg)
        prev = previous_brief(reports_dir, stamp, int(c["previous_brief_max_chars"]))
        covered = covered_urls(db, now - timedelta(days=int(c["covered_url_days"])),
                               int(c["covered_url_limit"]))
        user_msg = build_user_message(cfg, now, window_start, prev, covered)
        tools = build_tools(m.get("tool_versions", "basic"), int(t["search_max_uses"]),
                            int(t["fetch_max_uses"]), int(t["fetch_max_content_tokens"]))

        if args.mock:
            client = MockClient()
        else:
            if not os.environ.get("ANTHROPIC_API_KEY"):
                raise RuntimeError("ANTHROPIC_API_KEY is not set")
            import anthropic
            client = anthropic.Anthropic(max_retries=4, timeout=900.0,
                                         default_headers=api_headers() or None)

        res = research(client, model=m["name"], system=system, user_message=user_msg,
                       tools=tools, max_tokens=int(m["max_tokens"]),
                       max_continuations=int(m["max_continuations"]), log=log.info)

        text = finalise(res.brief, res.sources, cfg, dry)
        report_path = reports_dir / f"{stamp}{'-mock' if args.mock else ''}.md"
        n = 2
        while report_path.exists():
            report_path = reports_dir / f"{stamp}{'-mock' if args.mock else ''}-{n}.md"
            n += 1
        report_path.write_text(text)
        log.info("report written: %s (%d chars, %d sources)", report_path, len(text), len(res.sources))

        if not args.mock:
            record_sources(db, run_id, res.sources, now)

        u = res.usage
        mins = (time.monotonic() - t0) / 60
        cost = estimate_cost(u, cfg.get("pricing") or DEFAULT_PRICING.get(m["name"]))
        run_line = (f"Correspondent run {run_id} · {stamp} · {mins:.1f} min · {u.requests} requests · "
                    f"tokens in {u.input_tokens:,} / out {u.output_tokens:,} / "
                    f"cache read {u.cache_read_input_tokens:,} / cache write "
                    f"{u.cache_creation_input_tokens:,} · {u.web_search_requests} searches · "
                    f"{u.web_fetch_requests} fetches · "
                    f"{f'≈ US${cost:.2f}' if cost is not None else 'cost n/a'} · "
                    f"{'DRY RUN' if dry else 'live'}{' · MOCK' if args.mock else ''}")
        if not res.used_markers:
            run_line += " · warning: brief markers missing, check output"

        if args.no_post:
            render_pdf(cfg, report_path, text)
            posted = "not sent (--no-post)"
        else:
            posted = deliver(cfg, report_path, text, dry, run_line)
        log.info("%s", posted)

        db.execute(
            "UPDATE runs SET finished_at=?, status='ok', requests=?, input_tokens=?, "
            "output_tokens=?, cache_read_tokens=?, cache_write_tokens=?, web_searches=?, "
            "web_fetches=?, cost_usd=?, report_path=? WHERE id=?",
            (datetime.now(tz).isoformat(), u.requests, u.input_tokens, u.output_tokens,
             u.cache_read_input_tokens, u.cache_creation_input_tokens, u.web_search_requests,
             u.web_fetch_requests, cost, str(report_path), run_id))
        db.commit()
        log.info("run %s OK · %s", run_id, run_line)
        return 0

    except Exception as e:
        log.exception("run %s failed", run_id)
        db.execute("UPDATE runs SET finished_at=?, status='failed', error=? WHERE id=?",
                   (datetime.now(tz).isoformat(), f"{type(e).__name__}: {e}"[:2000], run_id))
        db.commit()
        if not args.no_post:
            notify_failure(cfg, stamp, run_id, e)
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
