"""One brief = one assistant turn with server-side web search and web fetch.

The API runs the search/fetch loop itself. Long turns come back with
stop_reason == "pause_turn"; we re-send the accumulated assistant content
(with the same tools) until the turn finishes.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

START_MARK = "<<<BRIEF>>>"
END_MARK = "<<<END BRIEF>>>"

TOOL_VERSIONS = {
    "basic": ("web_search_20250305", "web_fetch_20250910"),
    "filtered": ("web_search_20260209", "web_fetch_20260318"),
}


class ResearchError(RuntimeError):
    pass


@dataclass
class Usage:
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    web_search_requests: int = 0
    web_fetch_requests: int = 0

    def add(self, u: Any) -> None:
        self.requests += 1
        if u is None:
            return
        self.input_tokens += getattr(u, "input_tokens", 0) or 0
        self.output_tokens += getattr(u, "output_tokens", 0) or 0
        self.cache_read_input_tokens += getattr(u, "cache_read_input_tokens", 0) or 0
        self.cache_creation_input_tokens += getattr(u, "cache_creation_input_tokens", 0) or 0
        stu = getattr(u, "server_tool_use", None)
        if stu is not None:
            self.web_search_requests += getattr(stu, "web_search_requests", 0) or 0
            self.web_fetch_requests += getattr(stu, "web_fetch_requests", 0) or 0


@dataclass
class ResearchResult:
    brief: str
    sources: list[tuple[str, str]]          # (url, title), deduped, in citation order
    usage: Usage
    stop_reason: str
    used_markers: bool
    blocks: list[Any] = field(default_factory=list)


def build_tools(tool_versions: str, search_max_uses: int, fetch_max_uses: int,
                fetch_max_content_tokens: int) -> list[dict]:
    if tool_versions not in TOOL_VERSIONS:
        raise ValueError(f"tool_versions must be one of {sorted(TOOL_VERSIONS)}")
    search_type, fetch_type = TOOL_VERSIONS[tool_versions]
    return [
        {"type": search_type, "name": "web_search", "max_uses": search_max_uses},
        {
            "type": fetch_type,
            "name": "web_fetch",
            "max_uses": fetch_max_uses,
            "max_content_tokens": fetch_max_content_tokens,
        },
    ]


def run_turn(client: Any, *, model: str, system: list[dict], user_message: str,
             tools: list[dict], max_tokens: int, max_continuations: int,
             log: Callable[[str], None] = print) -> tuple[list[Any], Usage, str]:
    """Run one assistant turn to completion. Returns (all content blocks, usage, stop_reason)."""
    usage = Usage()
    assistant_content: list[Any] = []

    for attempt in range(max_continuations + 1):
        messages: list[dict] = [{"role": "user", "content": user_message}]
        if assistant_content:
            # Continue the paused turn: send everything generated so far, same tools.
            messages.append({"role": "assistant", "content": list(assistant_content)})

        with client.messages.stream(
            model=model,
            max_tokens=max_tokens,
            system=system,
            messages=messages,
            tools=tools,
        ) as stream:
            msg = stream.get_final_message()

        usage.add(getattr(msg, "usage", None))
        assistant_content.extend(to_param(b) for b in msg.content)
        stop = msg.stop_reason
        searches = sum(1 for b in msg.content if _btype(b) == "server_tool_use"
                       and _get(b, "name", "") == "web_search")
        fetches = sum(1 for b in msg.content if _btype(b) == "server_tool_use"
                      and _get(b, "name", "") == "web_fetch")
        log(f"request {attempt + 1}: stop_reason={stop} blocks={len(msg.content)} "
            f"searches={searches} fetches={fetches}")

        if stop == "pause_turn":
            continue
        if stop == "end_turn":
            return assistant_content, usage, stop
        if stop == "max_tokens":
            # Usually still recoverable if the brief closed; caller decides.
            return assistant_content, usage, stop
        raise ResearchError(f"unexpected stop_reason: {stop}")

    raise ResearchError(f"turn still paused after {max_continuations} continuations")


def extract_brief(blocks: list[Any]) -> tuple[str, list[tuple[str, str]], bool]:
    """Pull the published brief out of the turn and collect the citations inside it.

    Returns (brief_markdown, [(url, title)], used_markers).
    """
    text = ""
    cites: list[tuple[int, int, str, str]] = []  # (block_start, block_end, url, title)
    last_tool_result_offset = 0

    for b in blocks:
        t = _btype(b)
        if t == "text":
            b_start = len(text)
            text += _get(b, "text", "") or ""
            for c in _get(b, "citations") or []:
                url = _get(c, "url")
                if url:
                    cites.append((b_start, len(text), url, _get(c, "title") or url))
        elif t.endswith("_tool_result"):
            last_tool_result_offset = len(text)

    start = text.find(START_MARK)
    if start != -1:
        body_start = start + len(START_MARK)
        end = text.find(END_MARK, body_start)
        body_end = end if end != -1 else len(text)
        used = True
    else:
        # Fallback: everything Claude wrote after its last tool result.
        body_start, body_end, used = last_tool_result_offset, len(text), False

    brief = text[body_start:body_end].strip()
    seen: set[str] = set()
    sources: list[tuple[str, str]] = []
    for b_start, b_end, url, title in cites:
        overlaps = b_end > body_start and b_start < body_end
        if overlaps and url not in seen:
            seen.add(url)
            sources.append((url, title))
    return brief, sources, used


def research(client: Any, *, model: str, system: list[dict], user_message: str,
             tools: list[dict], max_tokens: int, max_continuations: int,
             log: Callable[[str], None] = print) -> ResearchResult:
    blocks, usage, stop = run_turn(
        client, model=model, system=system, user_message=user_message, tools=tools,
        max_tokens=max_tokens, max_continuations=max_continuations, log=log,
    )
    brief, sources, used = extract_brief(blocks)
    if not brief:
        raise ResearchError(f"no brief text produced (stop_reason={stop})")
    if stop == "max_tokens" and used and END_MARK not in "".join(
            _get(b, "text", "") or "" for b in blocks if _btype(b) == "text"):
        raise ResearchError("hit max_tokens before the brief was finished; raise model.max_tokens")
    if not used:
        log("warning: brief markers missing; used text after last tool result")
    return ResearchResult(brief, sources, usage, stop, used, blocks)


def to_param(block: Any) -> Any:
    """Convert a response block into a clean request param for continuations.

    Streaming returns Parsed* blocks with client-only fields (e.g. parsed_output)
    that the API would reject as input, so serialise and strip them.
    """
    if isinstance(block, dict):
        d = dict(block)
    elif hasattr(block, "model_dump"):
        d = block.model_dump(mode="json", exclude_none=True)
    else:                                   # test doubles
        return block
    d.pop("parsed_output", None)
    return d


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _btype(block: Any) -> str:
    return _get(block, "type", "") or ""
