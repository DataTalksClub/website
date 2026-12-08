"""Draw an Academy PDF: the type, the palette and the text blocks both documents share.

reportlab lays the page out.  This module gives it the site's own type and
colours, turns the synced Markdown into reportlab's flowables, and frames every
page the same way (the brand line, a rule and the folio), so a document is a
list of blocks rather than drawing code.  The fonts are the site's Quicksand
and a text face for running copy, both under the SIL Open Font License
(``fonts/``); each is embedded as a subset, so the PDF reads the same on any
machine and its text can be extracted by search engines.

Everything here is pure: the same blocks always draw the same bytes
(``rl_config.invariant``), so a caller may cache or compare them.
"""

from __future__ import annotations

import io
import threading
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape

from reportlab import rl_config
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import (
    Flowable,
    Frame,
    HRFlowable,
    PageTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
)
from reportlab.platypus.doctemplate import BaseDocTemplate

from . import pdf_markdown

rl_config.invariant = 1  # type: ignore[attr-defined]

FONTS = Path(__file__).resolve().parent / "fonts"

#: reportlab's registered TTFont instances share mutable subset state across
#: calls, so concurrent document.build() calls race in ttfonts.makeSubset.
_RENDER_LOCK = threading.Lock()

#: The site's palette (core/static/core/css/design-system.css), by its own names.
INK = colors.HexColor("#1e2136")
BODY_TEXT = colors.HexColor("#4c5066")
MUTED = colors.HexColor("#5c6076")
LINE_SOFT = colors.HexColor("#d6d9e8")
GREEN = colors.HexColor("#2b7a35")
GREEN_DEEP = colors.HexColor("#41704e")
INDIGO = colors.HexColor("#5a62c4")
LAVENDER = colors.HexColor("#eff1fc")
MINT = colors.HexColor("#eff5ea")
CREAM = colors.HexColor("#fdfaf3")
LINK = "#2b7a35"

PAGE_WIDTH, PAGE_HEIGHT = A4
MARGIN = 20 * mm
BOTTOM = 22 * mm
FOLIO_RULE = BOTTOM - 6 * mm
FOLIO_TEXT = FOLIO_RULE - 12

HEAD = "Quicksand"
HEAD_MEDIUM = "Quicksand-Medium"
HEAD_BOLD = "Quicksand-Bold"
TEXT = "SourceSans3"
TEXT_BOLD = "SourceSans3-Bold"


def _register_fonts() -> None:
    """The faces both families are drawn in, and which one answers ``<b>``."""

    for family, weights in (
        (HEAD, ("Regular", "Medium", "Bold")),
        (TEXT, ("Regular", "SemiBold", "Bold")),
    ):
        for weight in weights:
            name = family if weight == "Regular" else f"{family}-{weight}"
            pdfmetrics.registerFont(TTFont(name, str(FONTS / f"{family}-{weight}.ttf")))
    # Neither family ships an italic: an emphasised word keeps the roman face.
    pdfmetrics.registerFontFamily(
        HEAD, normal=HEAD, bold=HEAD_BOLD, italic=HEAD, boldItalic=HEAD_BOLD
    )
    pdfmetrics.registerFontFamily(
        TEXT, normal=TEXT, bold=TEXT_BOLD, italic=TEXT, boldItalic=TEXT_BOLD
    )


_register_fonts()

#: The text styles, as the site's type scale reads on paper.
STYLES: dict[str, ParagraphStyle] = {
    "eyebrow": ParagraphStyle(
        "eyebrow", fontName=HEAD_MEDIUM, fontSize=8, leading=10, textColor=INDIGO
    ),
    "title": ParagraphStyle(
        "title",
        fontName=HEAD_BOLD,
        fontSize=22,
        leading=27,
        textColor=INK,
        spaceBefore=4,
        spaceAfter=8,
    ),
    "subtitle": ParagraphStyle(
        "subtitle", fontName=TEXT, fontSize=11.5, leading=16, textColor=BODY_TEXT, spaceAfter=8
    ),
    "meta": ParagraphStyle("meta", fontName=TEXT, fontSize=9, leading=12.5, textColor=MUTED),
    "heading": ParagraphStyle(
        "heading",
        fontName=HEAD_BOLD,
        fontSize=12.5,
        leading=16,
        textColor=INK,
        spaceBefore=13,
        spaceAfter=5,
        keepWithNext=1,
    ),
    "body": ParagraphStyle(
        "body", fontName=TEXT, fontSize=10, leading=14.4, textColor=BODY_TEXT, spaceAfter=6
    ),
    "lead": ParagraphStyle(
        "lead", fontName=TEXT, fontSize=11, leading=15.8, textColor=INK, spaceAfter=6
    ),
    "bullet": ParagraphStyle(
        "bullet", fontName=TEXT, fontSize=10, leading=14.2, textColor=BODY_TEXT
    ),
    "note": ParagraphStyle(
        "note",
        fontName=TEXT,
        fontSize=10,
        leading=14.2,
        textColor=BODY_TEXT,
        leftIndent=9,
        spaceBefore=2,
        spaceAfter=4,
    ),
    "code": ParagraphStyle(
        "code", fontName="Courier", fontSize=8.5, leading=11.5, textColor=BODY_TEXT
    ),
    "label": ParagraphStyle(
        "label", fontName=HEAD_MEDIUM, fontSize=8, leading=10.5, textColor=MUTED
    ),
    "table_head": ParagraphStyle(
        "table_head", fontName=HEAD_BOLD, fontSize=8.5, leading=11, textColor=INK
    ),
    "table_week": ParagraphStyle(
        "table_week", fontName=HEAD_MEDIUM, fontSize=9.5, leading=12.6, textColor=INDIGO
    ),
    "table_topic": ParagraphStyle(
        "table_topic", fontName=TEXT, fontSize=9, leading=12.6, textColor=INK
    ),
    "table_cell": ParagraphStyle(
        "table_cell", fontName=TEXT, fontSize=9, leading=12.6, textColor=BODY_TEXT
    ),
}


@dataclass(frozen=True)
class Folio:
    """What every foot of a document says.

    A soft rule, the ``line`` at the left (the document's standing, when it has
    one), the brand at the right and the page count between them.  A ``link``
    in the line is a live link.
    """

    brand: str
    line: str = ""
    link: str = ""

    def draw(self, canvas: Canvas) -> None:
        canvas.saveState()
        canvas.setStrokeColor(LINE_SOFT)
        canvas.setLineWidth(0.6)
        canvas.line(MARGIN, FOLIO_RULE, PAGE_WIDTH - MARGIN, FOLIO_RULE)
        canvas.setFillColor(MUTED)
        canvas.setFont(TEXT, 7.5)
        if self.line:
            canvas.drawString(MARGIN, FOLIO_TEXT, self.line)
        if self.link and self.link in self.line:
            before, after = self.line.split(self.link, 1)
            start = MARGIN + pdfmetrics.stringWidth(before, TEXT, 7.5)
            end = start + pdfmetrics.stringWidth(self.link, TEXT, 7.5)
            canvas.linkURL(
                self.link,
                (start, FOLIO_TEXT - 2, end, FOLIO_TEXT + 9),
                relative=0,
                thickness=0,
            )
        canvas.setFont(HEAD_MEDIUM, 7.5)
        canvas.setFillColor(INDIGO)
        canvas.drawRightString(PAGE_WIDTH - MARGIN, FOLIO_TEXT, self.brand)
        canvas.restoreState()


class NumberedCanvas(Canvas):
    """A canvas that knows the page count, so the folio can say "2 / 3"."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._saved: list[tuple[dict, int]] = []

    def showPage(self) -> None:
        self._saved.append((dict(self.__dict__), self._pageNumber))
        self._startPage()

    def save(self) -> None:
        count = len(self._saved)
        for state, number in self._saved:
            self.__dict__.update(state)
            self.setFillColor(MUTED)
            self.setFont(TEXT, 7.5)
            self.drawCentredString(PAGE_WIDTH / 2, FOLIO_TEXT, f"{number} / {count}")
            Canvas.showPage(self)
        Canvas.save(self)


def render(
    blocks: Sequence[Flowable],
    *,
    title: str,
    folio: Folio,
    lang: str,
    subject: str = "",
    author: str = "Alexey Grigorev, DataTalks.Club Academy",
    creator: str = "DataTalks.Club Academy",
) -> bytes:
    """The blocks as an A4 PDF named after its title, in the page's own language."""

    buffer = io.BytesIO()
    document = BaseDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=MARGIN,
        rightMargin=MARGIN,
        topMargin=MARGIN,
        bottomMargin=BOTTOM,
        title=title,
        author=author,
        subject=subject,
        creator=creator,
        lang=lang,
        displayDocTitle=1,
    )
    frame = Frame(MARGIN, BOTTOM, PAGE_WIDTH - 2 * MARGIN, PAGE_HEIGHT - MARGIN - BOTTOM, id="page")
    document.addPageTemplates(
        [PageTemplate(id="page", frames=[frame], onPage=lambda canvas, _doc: folio.draw(canvas))]
    )
    with _RENDER_LOCK:
        document.build(list(blocks), canvasmaker=NumberedCanvas)
    return buffer.getvalue()


# --- blocks -----------------------------------------------------------------


def eyebrow(text: str) -> Paragraph:
    return Paragraph(escape(text), STYLES["eyebrow"])


def title(text: str) -> Paragraph:
    return Paragraph(escape(text), STYLES["title"])


def subtitle(text: str) -> Paragraph:
    return Paragraph(escape(text), STYLES["subtitle"])


def heading(text: str, key: str) -> list[Flowable]:
    """A section heading, entered in the outline under ``key``."""

    return [pdf_markdown.Bookmark(key, text), Paragraph(escape(text), STYLES["heading"])]


def para(text: str, style: str = "body") -> Paragraph:
    return Paragraph(escape(text), STYLES[style])


def link(url: str) -> Paragraph:
    """A web address as a live link that reads as the address itself."""

    return Paragraph(
        f'<a href="{escape(url)}" color="{LINK}">{escape(url)}</a>',
        STYLES["body"],
    )


def bullets(items: Iterable[str]) -> list[Flowable]:
    """The items as a bulleted list with a green bullet, as the site draws them."""

    return pdf_markdown.list_of(
        [[Paragraph(escape(item), STYLES["bullet"])] for item in items],
        pdf_markdown.bullet_style(STYLES["bullet"], bullet_color=GREEN, bullet_font=TEXT),
    )


def rule(space_before: float = 0, space_after: float = 0, color=GREEN, width: float = 2):
    return HRFlowable(
        width="100%",
        thickness=width,
        color=color,
        spaceBefore=space_before,
        spaceAfter=space_after,
        lineCap="butt",
    )


def gap(height: float) -> Spacer:
    return Spacer(1, height)


def table(rows: Sequence[Sequence[Paragraph]]) -> Table:
    """A week table: three columns under a lavender head, soft rules between rows."""

    week = 15 * mm
    topic = 66 * mm
    result = PAGE_WIDTH - 2 * MARGIN - week - topic
    held = Table(list(rows), colWidths=[week, topic, result], repeatRows=1, hAlign="LEFT")
    held.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), LAVENDER),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, 0), 5),
                ("BOTTOMPADDING", (0, 0), (-1, 0), 5),
                ("TOPPADDING", (0, 1), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 1), (-1, -1), 6),
                ("LINEBELOW", (0, 1), (-1, -2), 0.5, LINE_SOFT),
                ("LINEBELOW", (0, -1), (-1, -1), 0.8, LINE_SOFT),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, CREAM]),
            ]
        )
    )
    return held


def markdown(text: str) -> list[Flowable]:
    """A synced Markdown text as the blocks a document is made of."""

    return pdf_markdown.blocks(text, STYLES, link_color=LINK, bullet_color=GREEN, bullet_font=TEXT)
