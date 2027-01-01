"""Offline tests. Run:  .venv/bin/python -m unittest discover -s tests -v"""
import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace as NS

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

import research  # noqa: E402
import run  # noqa: E402
import gmail  # noqa: E402
import render  # noqa: E402


class GmailStub(BaseHTTPRequestHandler):
    """Minimal Gmail API messages.send: records calls, can inject a 429."""
    calls: list = []
    fail_next: list = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if GmailStub.fail_next:
            GmailStub.fail_next.pop(0)
            self.send_response(429)
            self.end_headers()
            return
        GmailStub.calls.append((self.path, self.headers.get("Authorization"), json.loads(body)))
        data = json.dumps({"id": f"msg{len(GmailStub.calls)}"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


def start_stub():
    GmailStub.calls, GmailStub.fail_next = [], []
    srv = HTTPServer(("127.0.0.1", 0), GmailStub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def decode_sent(call):
    import base64
    import email
    from email import policy
    raw = base64.urlsafe_b64decode(call[2]["raw"])
    return email.message_from_bytes(raw, policy=policy.default)


def write_token(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"token": "ACCESS", "refresh_token": "R", "client_id": "C",
                                "client_secret": "S", "scopes": gmail.SCOPES,
                                "expiry": "2099-01-01T00:00:00Z"}))


E2E_CFG = """
[agent]
name = "Correspondent"
dry_run = true
timezone = "Europe/London"
window_days = 7
reports_dir = "{d}/reports"
logs_dir = "{d}/logs"
state_db = "{d}/state.db"
shared_knowledge_dir = "{d}/nope"
env_file = "{d}/missing.env"
[model]
name = "test-model"
max_tokens = 1000
max_continuations = 3
tool_versions = "basic"
[brief]
name = "Test Brief"
[prompt]
role = "r"
about_title = "a"
about = "a"
scope = "s"
out_of_scope = "o"
escalation = "e"
source_example = "x"
why_it_matters = "w"
tone = "t"
reader = "me"
[tools]
search_max_uses = 2
fetch_max_uses = 1
fetch_max_content_tokens = 500
[continuity]
previous_brief_max_chars = 1000
covered_url_days = 28
covered_url_limit = 10
[email]
to = "me@example.com"
subject_prefix = ""
body = "full"
oauth_client_file = "{d}/client.json"
token_file = "{d}/tokens/gmail_send.json"
oauth_port = 8765
api_base = "{base}"
[sources]
start_urls = ["https://example.com/"]
"""


SAMPLE = """# The Test Brief — week ending 12 October 2026

Summary paragraph with **bold**, _italic_, A & B <x>, Zürich — and → arrows ⚡.

## Flag

- *Lead.* First bullet with [a link & more](<https://example.com/a?b=1&c=2>)
- Second bullet

## Sources
- [Source one](<https://example.com/1>)
"""


class ExtractTests(unittest.TestCase):
    def test_markers_and_citation_scoping(self):
        out_cite = NS(url="https://outside.example", title="Outside")
        in_cite = NS(url="https://inside.example", title="Inside")
        blocks = [
            NS(type="text", text="Thinking out loud ", citations=[out_cite]),
            NS(type="web_search_tool_result"),
            NS(type="text", text="<<<BRIEF>>>\n# Title\n\nBody ", citations=None),
            NS(type="text", text="cited fact", citations=[in_cite, in_cite]),
            NS(type="text", text="\n<<<END BRIEF>>>\ntrailing chatter", citations=None),
        ]
        brief, sources, used = research.extract_brief(blocks)
        self.assertTrue(used)
        self.assertEqual(brief, "# Title\n\nBody cited fact")
        self.assertEqual(sources, [("https://inside.example", "Inside")])

    def test_dict_blocks_work(self):
        blocks = [{"type": "text", "text": "<<<BRIEF>>>x", "citations": [{"url": "u", "title": "t"}]},
                  {"type": "text", "text": "<<<END BRIEF>>>"}]
        brief, sources, used = research.extract_brief(blocks)
        self.assertEqual((brief, sources, used), ("x", [("u", "t")], True))

    def test_fallback_without_markers(self):
        blocks = [NS(type="text", text="preamble", citations=None),
                  NS(type="web_fetch_tool_result"),
                  NS(type="text", text="the brief", citations=None)]
        brief, _, used = research.extract_brief(blocks)
        self.assertFalse(used)
        self.assertEqual(brief, "the brief")


class TurnTests(unittest.TestCase):
    def test_pause_turn_continuation(self):
        client = run.MockClient()
        tools = research.build_tools("basic", 5, 3, 1000)
        res = research.research(client, model="m", system=[{"type": "text", "text": "s"}],
                                user_message="go", tools=tools, max_tokens=100,
                                max_continuations=3, log=lambda *_: None)
        self.assertEqual(len(client.calls), 2)
        second = client.calls[1]
        self.assertEqual(second["tools"], tools)                        # same tools re-sent
        self.assertEqual([m["role"] for m in second["messages"]], ["user", "assistant"])
        self.assertEqual(len(second["messages"][1]["content"]), 3)      # paused content echoed
        self.assertTrue(res.used_markers)
        self.assertIn("A mock item with a citation.", res.brief)
        self.assertEqual(res.sources, [("https://example.com/mock-article", "Mock article")])
        self.assertEqual((res.usage.requests, res.usage.web_search_requests,
                          res.usage.web_fetch_requests), (2, 3, 1))

    def test_continuation_cap(self):
        class AlwaysPause(run.MockClient):
            def _stream(self, **kw):
                self.calls.append(kw)
                return run._MockStream(NS(stop_reason="pause_turn", usage=None,
                                          content=[NS(type="text", text="..", citations=None)]))
        with self.assertRaises(research.ResearchError):
            research.run_turn(AlwaysPause(), model="m", system=[], user_message="u", tools=[],
                              max_tokens=1, max_continuations=2, log=lambda *_: None)

    def test_tool_definitions(self):
        basic = research.build_tools("basic", 22, 10, 8000)
        self.assertEqual([t["type"] for t in basic], ["web_search_20250305", "web_fetch_20250910"])
        self.assertEqual(basic[1]["max_content_tokens"], 8000)
        filt = research.build_tools("filtered", 1, 1, 1)
        self.assertEqual([t["type"] for t in filt], ["web_search_20260209", "web_fetch_20260318"])


class ParamTests(unittest.TestCase):
    def test_parsed_output_stripped_from_sdk_blocks(self):
        try:
            from anthropic.types.parsed_message import ParsedTextBlock
        except ImportError:
            self.skipTest("anthropic SDK not installed")
        b = ParsedTextBlock(type="text", text="hi", citations=None, parsed_output=None)
        self.assertEqual(research.to_param(b), {"type": "text", "text": "hi"})


class RenderTests(unittest.TestCase):
    def test_numbered_lists(self):
        blocks = render.parse_blocks("Intro\n\n1. One\n2. Two\n- bullet")
        self.assertEqual([k for k, _ in blocks], ["p", "ol", "ul"])
        self.assertEqual(blocks[1][1], ["One", "Two"])
        self.assertIn("<ol", render.to_email_html("1. One\n2. Two"))

    def test_blocks_and_title(self):
        kinds = [k for k, _ in render.parse_blocks(SAMPLE)]
        self.assertEqual(kinds, ["h1", "p", "h2", "ul", "h2", "ul"])
        self.assertEqual(render.title_of(SAMPLE), "The Test Brief — week ending 12 October 2026")

    def test_email_html_escaping_and_links(self):
        h = render.to_email_html(SAMPLE, footer="run 1 & stats")
        self.assertIn("A &amp; B &lt;x&gt;", h)
        self.assertIn("<b>bold</b>", h)
        self.assertIn("<i>italic</i>", h)
        self.assertIn("<i>Lead.</i>", h)
        self.assertIn('href="https://example.com/a?b=1&amp;c=2"', h)
        self.assertIn("run 1 &amp; stats", h)

    def test_pdf_builds_with_any_font(self):
        with tempfile.TemporaryDirectory() as d:
            p = render.to_pdf(SAMPLE, Path(d) / "b.pdf")
            data = p.read_bytes()
            self.assertTrue(data.startswith(b"%PDF"))
            self.assertGreater(len(data), 1500)

    def test_helvetica_fallback_strips_unsupported(self):
        out = render._fit("Zürich — 2 → 3 ⚡ ok", _cp1252)
        self.assertEqual(out, "Zürich — 2 -> 3  ok")


def _cp1252(ch):
    try:
        ch.encode("cp1252")
        return True
    except UnicodeEncodeError:
        return False


class GmailTests(unittest.TestCase):
    def test_message_structure(self):
        msg = gmail.build_message("me@example.com", "Subj", "plain", "<p>html</p>",
                                  [("brief.pdf", b"%PDF-1.4 x", "application/pdf")])
        self.assertEqual(msg.get_content_type(), "multipart/mixed")
        parts = [p.get_content_type() for p in msg.walk()]
        self.assertIn("multipart/alternative", parts)
        self.assertIn("text/plain", parts)
        self.assertIn("text/html", parts)
        att = [p for p in msg.iter_attachments()]
        self.assertEqual([a.get_filename() for a in att], ["brief.pdf"])

    def test_send_retries_and_auth_header(self):
        srv, base = start_stub()
        try:
            with tempfile.TemporaryDirectory() as d:
                tok = Path(d) / "t.json"
                write_token(tok)
                creds = gmail.load(str(tok))            # valid access token -> no refresh
                GmailStub.fail_next = ["429"]
                mid = gmail.send(creds, gmail.build_message("me@example.com", "S", "t", "<p>t</p>"),
                                 api_base=base)
        finally:
            srv.shutdown()
        self.assertEqual(mid, "msg1")
        path, auth, _ = GmailStub.calls[0]
        self.assertEqual(path, "/gmail/v1/users/me/messages/send")
        self.assertEqual(auth, "Bearer ACCESS")
        self.assertEqual(decode_sent(GmailStub.calls[0])["Subject"], "S")

    def test_missing_token_is_clear(self):
        with self.assertRaises(gmail.GmailError) as cm:
            gmail.load("/nonexistent/token.json")
        self.assertIn("--authorize-gmail", str(cm.exception))

    def test_saved_token_is_private(self):
        class C:
            def to_json(self): return "{}"
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "sub" / "t.json"
            gmail._save(C(), str(p))
            self.assertEqual(oct(p.stat().st_mode & 0o777), "0o600")


class ConfigTests(unittest.TestCase):
    def test_path_from_env_var_else_default(self):
        old = os.environ.pop(run.CONFIG_ENV, None)
        try:
            self.assertEqual(run.default_config_path(),
                             Path("~/.config/weekly-brief/config.toml").expanduser())
            os.environ[run.CONFIG_ENV] = "/somewhere/mine.toml"
            self.assertEqual(run.default_config_path(), Path("/somewhere/mine.toml"))
        finally:
            os.environ.pop(run.CONFIG_ENV, None)
            if old is not None:
                os.environ[run.CONFIG_ENV] = old

    def test_missing_file_says_what_to_do(self):
        with self.assertRaises(SystemExit) as cm:
            run.load_config(Path("/nonexistent/config.toml"))
        self.assertIn("config.example.toml", str(cm.exception))

    def test_example_config_fills_the_whole_prompt(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.toml"
            p.write_text((HERE / "config.example.toml").read_text())
            cfg = run.load_config(p)
            self.assertEqual(cfg["agent"]["reports_dir"], str(Path(d).resolve() / "reports"))
            self.assertEqual(cfg["agent"]["env_file"], str(Path(d).resolve() / ".env"))
            text = run.build_system(cfg)[0]["text"]
            self.assertNotRegex(text, r"\$\{?[a-z_]+")
            self.assertIn(cfg["brief"]["name"], text)
            self.assertIn("# Standing watch list", text)

    def test_missing_prompt_setting_is_named(self):
        with self.assertRaises(RuntimeError) as cm:
            run.build_system({"agent": {}, "brief": {"name": "n"}, "prompt": {}})
        self.assertIn("[prompt]", str(cm.exception))


class EndToEndTests(unittest.TestCase):
    def test_mock_run_writes_report_db_and_posts(self):
        srv, base = start_stub()
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            cfg = E2E_CFG.format(d=d, base=base)
            (d / "config.toml").write_text(cfg)
            write_token(d / "tokens" / "gmail_send.json")
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = run.main(["--config", str(d / "config.toml"), "--mock"])
            finally:
                srv.shutdown()
            self.assertEqual(rc, 0)
            reports = list((d / "reports").glob("*-mock.md"))
            self.assertEqual(len(reports), 1)
            text = reports[0].read_text()
            self.assertIn("Dry run", text)
            self.assertIn("## Sources", text)
            self.assertIn("https://example.com/mock-article", text)
            import sqlite3
            row = sqlite3.connect(d / "state.db").execute(
                "SELECT status, requests, web_searches, web_fetches, mock FROM runs").fetchone()
            self.assertEqual(row, ("ok", 2, 3, 1, 1))
            self.assertTrue(reports[0].with_suffix(".pdf").exists())
            self.assertEqual(len(GmailStub.calls), 1)
            sent = decode_sent(GmailStub.calls[0])
            self.assertEqual(sent["To"], "me@example.com")
            self.assertEqual(sent["Subject"], "[DRY RUN] Weekly brief — mock run")
            atts = list(sent.iter_attachments())
            self.assertEqual(atts[0].get_content_type(), "application/pdf")
            self.assertTrue(atts[0].get_content().startswith(b"%PDF"))
            html_part = sent.get_body(preferencelist=("html",)).get_content()
            self.assertIn("A mock item with a citation.", html_part)
            self.assertIn("Correspondent run 1", html_part)        # run stats footer

    def test_failure_sends_alert_email(self):
        class Boom(run.MockClient):
            def _stream(self, **kw):
                raise RuntimeError("simulated API outage")
        srv, base = start_stub()
        orig = run.MockClient
        run.MockClient = Boom
        try:
            with tempfile.TemporaryDirectory() as d:
                d = Path(d)
                (d / "config.toml").write_text(E2E_CFG.format(d=d, base=base))
                write_token(d / "tokens" / "gmail_send.json")
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = run.main(["--config", str(d / "config.toml"), "--mock"])
        finally:
            run.MockClient = orig
            srv.shutdown()
        self.assertEqual(rc, 1)
        self.assertEqual(len(GmailStub.calls), 1)
        sent = decode_sent(GmailStub.calls[0])
        self.assertIn("run failed", sent["Subject"])
        self.assertIn("simulated API outage", sent.get_body(preferencelist=("plain",)).get_content())


if __name__ == "__main__":
    unittest.main()
