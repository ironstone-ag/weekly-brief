"""Render the brief's markdown to PDF (archive copy) and HTML (email body).

The charter constrains the brief to #/## headings, paragraphs, - bullets, **bold**,
_italic_ and links, so a small parser is enough and avoids system dependencies.
"""
from __future__ import annotations

import html
import re
from pathlib import Path

ACCENT = "#1f4e3d"     # deep green
LINK = "#1a5fb4"
GREY = "#666666"

_LINK = re.compile(r"\[([^\]\n]+)\]\(<?([^)\s>]+)>?\)")


# ── parsing ──────────────────────────────────────────────────────────────────

def parse_blocks(md: str) -> list[tuple[str, object]]:
    """Return [(kind, payload)] with kind in h1/h2/h3/p/ul/ol."""
    blocks: list[tuple[str, object]] = []
    para: list[str] = []
    items: list[str] | None = None
    list_kind = "ul"

    def flush_para() -> None:
        if para:
            blocks.append(("p", " ".join(para)))
            para.clear()

    def flush_list() -> None:
        nonlocal items
        if items:
            blocks.append((list_kind, items))
        items = None

    for raw in md.splitlines():
        s = raw.strip()
        if not s:
            flush_para()
            flush_list()
            continue
        m = re.match(r"^(#{1,6})\s+(.*?)\s*#*$", s)
        if m:
            flush_para()
            flush_list()
            level = len(m.group(1))
            blocks.append(("h1" if level == 1 else "h2" if level == 2 else "h3", m.group(2)))
            continue
        if re.fullmatch(r"(-{3,}|\*{3,}|_{3,})", s):
            flush_para()
            flush_list()
            continue
        m = re.match(r"^(?:([-*•])|(\d{1,2})[.)])\s+(.*)$", s)
        if m:
            flush_para()
            kind = "ul" if m.group(1) else "ol"
            if items is not None and kind != list_kind:
                flush_list()
            list_kind = kind
            items = items or []
            items.append(m.group(3))
            continue
        if items is not None and raw[:1] in (" ", "\t"):
            items[-1] += " " + s          # wrapped continuation of a bullet
            continue
        flush_list()
        para.append(s)
    flush_para()
    flush_list()
    return blocks


def title_of(md: str, default: str = "Weekly brief") -> str:
    for kind, text in parse_blocks(md):
        if kind == "h1":
            return _plain(str(text))
    return default


def _plain(text: str) -> str:
    text = _LINK.sub(r"\1", text)
    return re.sub(r"(\*\*|__|`)", "", text).strip()


def inline(text: str, mode: str) -> str:
    """Markdown inline → markup. mode 'html' for email, 'rl' for ReportLab."""
    links: list[str] = []

    def stash(m: re.Match) -> str:
        t = html.escape(m.group(1), quote=False)
        u = html.escape(m.group(2), quote=True)
        links.append(f'<a href="{u}" color="{LINK}">{t}</a>' if mode == "rl"
                     else f'<a href="{u}" style="color:{LINK}">{t}</a>')
        return f"\x00{len(links) - 1}\x00"

    s = _LINK.sub(stash, text)
    s = html.escape(s, quote=False)
    s = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)
    code = r'<font face="Courier">\1</font>' if mode == "rl" else r"<code>\1</code>"
    s = re.sub(r"`([^`\n]+)`", code, s)
    s = re.sub(r"(?<![\w*])_(?!\s)([^_\n]+?)(?<!\s)_(?![\w*])", r"<i>\1</i>", s)
    s = re.sub(r"(?<![\w*])\*(?![\s*])([^*\n]+?)(?<![\s*])\*(?![\w*])", r"<i>\1</i>", s)
    return re.sub(r"\x00(\d+)\x00", lambda m: links[int(m.group(1))], s)


# ── email HTML ───────────────────────────────────────────────────────────────

def to_email_html(md: str, footer: str = "") -> str:
    out: list[str] = []
    for kind, payload in parse_blocks(md):
        if kind == "h1":
            out.append(f'<h1 style="font-size:22px;color:{ACCENT};margin:0 0 12px">'
                       f'{inline(str(payload), "html")}</h1>')
        elif kind == "h2":
            out.append(f'<h2 style="font-size:17px;color:{ACCENT};margin:22px 0 6px;'
                       f'border-bottom:1px solid #dde5e1;padding-bottom:3px">'
                       f'{inline(str(payload), "html")}</h2>')
        elif kind == "h3":
            out.append(f'<h3 style="font-size:15px;margin:16px 0 4px">{inline(str(payload), "html")}</h3>')
        elif kind == "p":
            out.append(f'<p style="margin:0 0 10px">{inline(str(payload), "html")}</p>')
        else:
            lis = "".join(f'<li style="margin:0 0 5px">{inline(i, "html")}</li>' for i in payload)
            out.append(f'<{kind} style="margin:0 0 10px;padding-left:22px">{lis}</{kind}>')
    if footer:
        out.append(f'<p style="margin:24px 0 0;font-size:12px;color:{GREY}">{html.escape(footer)}</p>')
    return ('<!doctype html><html><body style="margin:0;padding:16px;background:#ffffff">'
            '<div style="max-width:680px;margin:0 auto;font-family:-apple-system,Segoe UI,'
            'Roboto,Helvetica,Arial,sans-serif;font-size:15px;line-height:1.5;color:#1d1d1d">'
            + "\n".join(out) + "</div></body></html>")


# ── PDF ──────────────────────────────────────────────────────────────────────

_SUBS = {"→": "->", "←": "<-", "≈": "~", "≥": ">=", "≤": "<=", "×": "x", "−": "-",
         "\u2009": " ", "\u202f": " ", "\u00a0": " ", "⚡": "", "🔴": "", "🧪": ""}


def _fonts() -> tuple[str, str, str, str, object]:
    """Prefer DejaVu Sans (wide Unicode) if installed; else built-in Helvetica."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    base = Path("/usr/share/fonts/truetype/dejavu")
    files = {"DV": "DejaVuSans.ttf", "DV-B": "DejaVuSans-Bold.ttf",
             "DV-I": "DejaVuSans-Oblique.ttf", "DV-BI": "DejaVuSans-BoldOblique.ttf"}
    if all((base / f).exists() for f in files.values()):
        try:
            for name, f in files.items():
                if name not in pdfmetrics.getRegisteredFontNames():
                    pdfmetrics.registerFont(TTFont(name, str(base / f)))
            pdfmetrics.registerFontFamily("DV", normal="DV", bold="DV-B", italic="DV-I",
                                          boldItalic="DV-BI")
            glyphs = set(pdfmetrics.getFont("DV").face.charToGlyph)
            return "DV", "DV-B", "DV-I", "DV-BI", lambda ch: ord(ch) in glyphs
        except Exception:
            pass

    def cp1252(ch: str) -> bool:
        try:
            ch.encode("cp1252")
            return True
        except UnicodeEncodeError:
            return False
    return "Helvetica", "Helvetica-Bold", "Helvetica-Oblique", "Helvetica-BoldOblique", cp1252


def _fit(text: str, supports) -> str:
    for a, b in _SUBS.items():
        text = text.replace(a, b)
    return "".join(ch if ch in "\x00\n" or supports(ch) else "" for ch in text).strip()


def to_pdf(md: str, path: Path, footer_label: str | None = None, author: str = "",
           subject: str = "", default_title: str = "Weekly brief") -> Path:
    from reportlab.lib.colors import HexColor
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import ListFlowable, ListItem, Paragraph, SimpleDocTemplate, Spacer

    reg, bold, ital, _, supports = _fonts()
    title = _fit(title_of(md, default_title), supports)
    label = _fit(footer_label or title, supports)

    st = {
        "h1": ParagraphStyle("h1", fontName=bold, fontSize=19, leading=23,
                             textColor=HexColor(ACCENT), spaceAfter=10),
        "h2": ParagraphStyle("h2", fontName=bold, fontSize=12.5, leading=16,
                             textColor=HexColor(ACCENT), spaceBefore=12, spaceAfter=4),
        "h3": ParagraphStyle("h3", fontName=bold, fontSize=11, leading=14,
                             spaceBefore=8, spaceAfter=3),
        "p": ParagraphStyle("p", fontName=reg, fontSize=10, leading=14.2,
                            alignment=TA_LEFT, spaceAfter=6),
        "li": ParagraphStyle("li", fontName=reg, fontSize=10, leading=14),
        "src": ParagraphStyle("src", fontName=reg, fontSize=8, leading=10.5,
                              textColor=HexColor("#333333")),
    }

    def para(text: str, style: str) -> Paragraph:
        return Paragraph(_fit(inline(text, "rl"), supports), st[style])

    flow: list = []
    in_sources = False
    for kind, payload in parse_blocks(md):
        if kind in ("h1", "h2", "h3"):
            in_sources = kind == "h2" and _plain(str(payload)).lower() == "sources"
            flow.append(para(str(payload), kind))
        elif kind == "p":
            flow.append(para(str(payload), "p"))
        else:
            style = "src" if in_sources else "li"
            numbered = kind == "ol"
            flow.append(ListFlowable(
                [ListItem(para(i, style), leftIndent=14 if numbered else 12) for i in payload],
                bulletType="1" if numbered else "bullet", start=1 if numbered else "•",
                leftIndent=14 if numbered else 12, bulletFontName=reg,
                bulletFontSize=8 if in_sources else (9.5 if numbered else 9), spaceAfter=6))
    if not flow:
        flow.append(Spacer(1, 1))

    def page(canvas, doc):
        canvas.saveState()
        canvas.setFont(reg, 7.5)
        canvas.setFillColor(HexColor(GREY))
        canvas.drawString(18 * mm, 10 * mm, label)
        canvas.drawRightString(A4[0] - 18 * mm, 10 * mm, f"Page {doc.page}")
        canvas.setStrokeColor(HexColor("#dde5e1"))
        canvas.line(18 * mm, 13.5 * mm, A4[0] - 18 * mm, 13.5 * mm)
        canvas.restoreState()

    path = Path(path)
    doc = SimpleDocTemplate(str(path), pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm,
                            topMargin=16 * mm, bottomMargin=20 * mm, title=title,
                            author=author, subject=subject)
    doc.build(flow, onFirstPage=page, onLaterPages=page)
    return path
