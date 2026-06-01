"""In-process Markdown -> PDF converter for Vigil publishing.

Pure-Python: markdown_it (CommonMark + tables) -> ElementTree -> reportlab.
No system libraries, no LaTeX, no cross-container call. Fonts are vendored
in assets/fonts/ (full DejaVu serif family + mono) so output is reproducible
regardless of the base image's font packages — full Unicode/Greek/subscript
coverage for academic content (e.g. DCAT: rho, D-subscripts).

History: replaces the old Forge-delegated pipeline (publish_md_as_pdf POSTing
to /forge/internal/run, a route removed in the Forge redesign, then trying
--pdf-engine=xelatex which the lightweight image lacked). Ported from the
proven /workspace/md2pdf_rl.py converter; parser swapped markdown2 -> markdown_it
(already a Vigil dependency) with xhtmlOut so output is ElementTree-parseable.

Public API:
    convert(src_md: str, out_pdf: str, title: str | None = None) -> str
        Renders src_md to out_pdf. Returns the resolved title used.
"""

import os
import re
import html
from xml.etree import ElementTree as ET

from markdown_it import MarkdownIt
from reportlab.lib.pagesizes import letter
from reportlab.lib.units import inch
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.enums import TA_LEFT
from reportlab.platypus import (BaseDocTemplate, PageTemplate, Frame, Paragraph,
    Spacer, Preformatted, Table, TableStyle, HRFlowable, ListFlowable, ListItem)
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont

# Vendored fonts live in vigil/assets/fonts/ (this file is vigil/tools/md2pdf.py)
_FONT_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "assets", "fonts"))
_FACES = {
    "Body":            "DejaVuSerif.ttf",
    "Body-Bold":       "DejaVuSerif-Bold.ttf",
    "Body-Italic":     "DejaVuSerif-Italic.ttf",
    "Body-BoldItalic": "DejaVuSerif-BoldItalic.ttf",
    "Mono":            "DejaVuSansMono.ttf",
}
_fonts_ready = False


def _ensure_fonts() -> None:
    """Register the vendored DejaVu family with reportlab (idempotent).

    Done lazily so a missing font never breaks module import / tool loading.
    Any missing face falls back to the regular Body face rather than raising,
    so emphasis degrades gracefully instead of failing the whole render.
    """
    global _fonts_ready
    if _fonts_ready:
        return
    registered = {}
    for name, fname in _FACES.items():
        path = os.path.join(_FONT_DIR, fname)
        if os.path.exists(path):
            pdfmetrics.registerFont(TTFont(name, path))
            registered[name] = True
    # Graceful fallback for any face that didn't register.
    base = "Body" if "Body" in registered else None
    if base is None:
        raise FileNotFoundError(
            f"No usable body font found in {_FONT_DIR}. Expected DejaVuSerif.ttf."
        )
    for name in ("Body-Bold", "Body-Italic", "Body-BoldItalic", "Mono"):
        if name not in registered:
            pdfmetrics.registerFontFamily(name)  # no-op guard
    pdfmetrics.registerFontFamily(
        "Body",
        normal="Body",
        bold="Body-Bold" if "Body-Bold" in registered else "Body",
        italic="Body-Italic" if "Body-Italic" in registered else "Body",
        boldItalic="Body-BoldItalic" if "Body-BoldItalic" in registered else "Body",
    )
    _fonts_ready = True


def _styles():
    getSampleStyleSheet()  # ensure reportlab style machinery initialised

    def mk(name, **kw):
        base = dict(fontName="Body", fontSize=10.5, leading=15,
                    spaceAfter=8, alignment=TA_LEFT)
        base.update(kw)
        return ParagraphStyle(name, **base)

    return {
        "p":  mk("p"),
        "h1": mk("h1", fontName="Body-Bold", fontSize=19, leading=23,
                 spaceBefore=16, spaceAfter=8, textColor=colors.HexColor("#1a1a1a")),
        "h2": mk("h2", fontName="Body-Bold", fontSize=14.5, leading=18,
                 spaceBefore=14, spaceAfter=6, textColor=colors.HexColor("#222222")),
        "h3": mk("h3", fontName="Body-Bold", fontSize=12, leading=16,
                 spaceBefore=10, spaceAfter=4, textColor=colors.HexColor("#333333")),
        "h4": mk("h4", fontName="Body-BoldItalic", fontSize=11, leading=15,
                 spaceBefore=8, spaceAfter=4),
        "li": mk("li", spaceAfter=3, leftIndent=6),
        "bq": mk("bq", leftIndent=16, textColor=colors.HexColor("#555555"),
                 fontName="Body-Italic"),
        "code": ParagraphStyle("code", fontName="Mono", fontSize=8.5, leading=11,
                 backColor=colors.HexColor("#f4f4f4"), borderPadding=6,
                 leftIndent=4, spaceAfter=8),
    }


def _inline(el):
    """Render an element's inline content (with tags) to reportlab markup."""
    parts = []
    if el.text:
        parts.append(html.escape(el.text))
    for c in el:
        tag = c.tag.lower()
        inner = _inline(c)
        if tag in ("strong", "b"):
            parts.append(f"<b>{inner}</b>")
        elif tag in ("em", "i"):
            parts.append(f"<i>{inner}</i>")
        elif tag == "code":
            parts.append(f'<font face="Mono" size="9">{inner}</font>')
        elif tag == "a":
            href = c.get("href", "")
            parts.append(f'<link href="{html.escape(href)}" color="#1a4d8f">{inner}</link>')
        elif tag == "br":
            parts.append("<br/>")
        else:
            parts.append(inner)
        if c.tail:
            parts.append(html.escape(c.tail))
    return "".join(parts)


def convert(src_md: str, out_pdf: str, title: str | None = None) -> str:
    """Convert a Markdown file to a PDF. Returns the title used.

    Args:
        src_md:  Absolute path to the source .md file.
        out_pdf: Absolute path to write the .pdf to.
        title:   Optional explicit title. If omitted, taken from YAML front
                 matter `title:`, else the first H1, else "Document".
    """
    _ensure_fonts()
    S = _styles()

    text = open(src_md, encoding="utf-8").read()

    # Strip YAML front matter; capture title if present.
    fm_title = None
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    if m:
        tm = re.search(r'title:\s*"?(.*?)"?\s*$', m.group(1), re.M)
        if tm:
            fm_title = tm.group(1).strip()
        text = text[m.end():]

    md = MarkdownIt("commonmark", {"xhtmlOut": True, "html": False, "breaks": True}).enable("table")
    htmlbody = md.render(text)
    root = ET.fromstring(f"<root>{htmlbody}</root>")

    # Title resolution order: explicit arg -> front matter -> first H1 -> default.
    if not title:
        title = fm_title
    if not title:
        h1 = root.find("h1")
        if h1 is not None:
            title = "".join(h1.itertext()).strip()
    if not title:
        title = "Document"

    flow = [
        Paragraph(html.escape(title), S["h1"]),
        Spacer(1, 6),
        HRFlowable(width="100%", thickness=1.4, color=colors.HexColor("#333333")),
        Spacer(1, 12),
    ]

    # If the document's own first H1 matches the title we just printed, drop it
    # to avoid a duplicate heading.
    first_h1 = root.find("h1")

    def handle(el):
        tag = el.tag.lower()
        if el is first_h1:
            return  # already rendered as the title banner
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            flow.append(Paragraph(_inline(el), S.get(tag, S["h4"])))
        elif tag == "p":
            flow.append(Paragraph(_inline(el), S["p"]))
        elif tag in ("ul", "ol"):
            items = [ListItem(Paragraph(_inline(li), S["li"])) for li in el.findall("li")]
            if items:
                flow.append(ListFlowable(
                    items, bulletType="bullet" if tag == "ul" else "1",
                    leftIndent=18, bulletFontName="Body"))
                flow.append(Spacer(1, 6))
        elif tag == "blockquote":
            for c in el:
                flow.append(Paragraph(_inline(c), S["bq"]))
        elif tag == "pre":
            codetxt = "".join(el.itertext())
            flow.append(Preformatted(codetxt.rstrip(), S["code"]))
        elif tag == "table":
            rows = []
            for tr in el.iter("tr"):
                cells = [Paragraph(_inline(cell), S["li"])
                         for cell in list(tr) if cell.tag.lower() in ("td", "th")]
                if cells:
                    rows.append(cells)
            if rows:
                t = Table(rows, hAlign="LEFT")
                t.setStyle(TableStyle([
                    ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#bbbbbb")),
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eeeeee")),
                    ("FONTNAME", (0, 0), (-1, -1), "Body"),
                    ("FONTSIZE", (0, 0), (-1, -1), 9),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 5),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                    ("TOPPADDING", (0, 0), (-1, -1), 3),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ]))
                flow.append(t)
                flow.append(Spacer(1, 8))
        elif tag == "hr":
            flow.append(HRFlowable(width="100%", thickness=0.6,
                        color=colors.HexColor("#cccccc"), spaceBefore=6, spaceAfter=6))
        else:
            for c in el:
                handle(c)

    for el in root:
        handle(el)

    def _footer(canvas, doc):
        canvas.saveState()
        canvas.setFont("Body", 8.5)
        canvas.setFillColor(colors.HexColor("#888888"))
        canvas.drawCentredString(letter[0] / 2, 0.55 * inch, str(doc.page))
        canvas.restoreState()

    doc = BaseDocTemplate(
        out_pdf, pagesize=letter,
        leftMargin=1.05 * inch, rightMargin=1.05 * inch,
        topMargin=1 * inch, bottomMargin=1 * inch,
        title=title, author="Matthew Zanni")
    frame = Frame(doc.leftMargin, doc.bottomMargin, doc.width, doc.height, id="f")
    doc.addPageTemplates([PageTemplate(id="main", frames=[frame], onPage=_footer)])
    doc.build(flow)
    return title
