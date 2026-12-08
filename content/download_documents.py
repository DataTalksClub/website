"""Draw a printable download worksheet as a PDF.

The worksheet is its synced ``download_worksheet`` record (authored as
``downloads/<slug>.yaml`` in the structured content repository), word for word.
Each module is one card: its number and title with three status boxes, what
the module is for, the readiness checks as tick boxes, the mini task, and a
ruled box for the evidence link.  The type, palette and page frame are the
site's own, shared with the Academy documents (``academy.pdf``), so the same
record always draws the same bytes.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from xml.sax.saxutils import escape

from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import Flowable, KeepTogether, Paragraph, Table, TableStyle

from academy import pdf

AUTHOR = "DataTalks.Club"
BRAND = "DataTalks.Club"
CONTENT_WIDTH = pdf.PAGE_WIDTH - 2 * pdf.MARGIN
BOX = 7.5
STATUSES = ("Not started", "In progress", "Done")
#: The palette as reportlab's inline ``<font color>`` markup spells it.
INDIGO_HEX = "#5a62c4"
INK_HEX = "#1e2136"
MUTED_HEX = "#5c6076"

STYLES: dict[str, ParagraphStyle] = {
    "module_number": ParagraphStyle(
        "module_number", fontName=pdf.HEAD_MEDIUM, fontSize=8, leading=10, textColor=pdf.INDIGO
    ),
    "module_title": ParagraphStyle(
        "module_title", fontName=pdf.HEAD_BOLD, fontSize=12, leading=14.5, textColor=pdf.INK
    ),
    "focus": ParagraphStyle(
        "focus", fontName=pdf.TEXT, fontSize=9.5, leading=12.5, textColor=pdf.BODY_TEXT
    ),
    "label": ParagraphStyle(
        "label",
        fontName=pdf.HEAD_BOLD,
        fontSize=7.5,
        leading=9.5,
        textColor=pdf.GREEN_DEEP,
        spaceAfter=3,
    ),
    "item": ParagraphStyle("item", fontName=pdf.TEXT, fontSize=9.2, leading=12, textColor=pdf.INK),
    "step": ParagraphStyle(
        "step", fontName=pdf.TEXT, fontSize=9.5, leading=12.6, textColor=pdf.BODY_TEXT
    ),
    "status": ParagraphStyle(
        "status", fontName=pdf.TEXT, fontSize=8, leading=10, textColor=pdf.MUTED
    ),
    "closing": ParagraphStyle(
        "closing", fontName=pdf.TEXT, fontSize=10, leading=14, textColor=pdf.INK
    ),
    "link": ParagraphStyle(
        "link", fontName=pdf.TEXT, fontSize=9.5, leading=13.5, textColor=pdf.BODY_TEXT
    ),
}


class Box(Flowable):
    """An empty tick box, sitting on the first line of the text beside it."""

    def __init__(self, size: float = BOX) -> None:
        super().__init__()
        self.size = size
        self.width = size
        self.height = size

    def draw(self) -> None:
        self.canv.setStrokeColor(pdf.INDIGO)
        self.canv.setLineWidth(0.8)
        self.canv.roundRect(0, 0, self.size, self.size, 1.2, stroke=1, fill=0)


class WriteLines(Flowable):
    """Ruled lines to write on."""

    def __init__(self, width: float, count: int, spacing: float = 15) -> None:
        super().__init__()
        self.width = width
        self.count = count
        self.spacing = spacing
        self.height = count * spacing

    def draw(self) -> None:
        self.canv.setStrokeColor(pdf.LINE_SOFT)
        self.canv.setLineWidth(0.6)
        for index in range(self.count):
            y = index * self.spacing
            self.canv.line(0, y, self.width, y)


def _ticks(items: Sequence[str], width: float, style: str = "item") -> Table:
    """The items as tick-box rows."""

    rows = [[Box(), Paragraph(escape(item), STYLES[style])] for item in items]
    held = Table(rows, colWidths=[BOX + 6, width - BOX - 6], hAlign="LEFT")
    held.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (0, -1), 2.6),
                ("TOPPADDING", (1, 0), (1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
            ]
        )
    )
    return held


def _status() -> Table:
    """Three status boxes on one line: not started, in progress, done."""

    cells: list[Flowable] = []
    widths: list[float] = []
    for status in STATUSES:
        cells += [Box(), Paragraph(escape(status), STYLES["status"])]
        widths += [BOX + 4, pdf.pdfmetrics.stringWidth(status, pdf.TEXT, 8) + 10]
    held = Table([cells], colWidths=widths, hAlign="RIGHT")
    held.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 1),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    return held


def _module(number: int, module: Mapping[str, Any]) -> Flowable:
    """One module as a card: heading band, then checks beside the task, then evidence."""

    padding = 9
    gutter = 8
    left = CONTENT_WIDTH * 0.57
    right = CONTENT_WIDTH - left
    left_text = left - padding - gutter
    right_text = right - gutter - padding
    rows: list[list[Any]] = [
        [
            [
                Paragraph(f"MODULE {number}", STYLES["module_number"]),
                Paragraph(escape(module["title"]), STYLES["module_title"]),
            ],
            _status(),
        ],
        [Paragraph(escape(module["focus"]), STYLES["focus"]), ""],
        [
            [Paragraph("READY WHEN", STYLES["label"]), _ticks(module["checks"], left_text)],
            [
                Paragraph("MINI TASK", STYLES["label"]),
                Paragraph(escape(module["task"]), STYLES["item"]),
            ],
        ],
        [
            [
                Paragraph(
                    f"EVIDENCE <font name='{pdf.TEXT}' color='{MUTED_HEX}'>"
                    "a link someone else can open</font>",
                    STYLES["label"],
                ),
                WriteLines(left_text, 1),
            ],
            [Paragraph("DONE ON", STYLES["label"]), WriteLines(right_text, 1)],
        ],
    ]
    card = Table(rows, colWidths=[left, right], hAlign="LEFT")
    card.setStyle(
        TableStyle(
            [
                ("SPAN", (0, 1), (1, 1)),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("VALIGN", (1, 0), (1, 0), "BOTTOM"),
                ("BOX", (0, 0), (-1, -1), 0.8, pdf.LINE_SOFT),
                ("LINEBEFORE", (0, 0), (0, -1), 3, pdf.GREEN),
                ("BACKGROUND", (0, 0), (-1, 1), pdf.LAVENDER),
                ("LEFTPADDING", (0, 0), (0, -1), padding),
                ("RIGHTPADDING", (0, 0), (0, -1), gutter),
                ("LEFTPADDING", (1, 0), (1, -1), gutter),
                ("RIGHTPADDING", (1, 0), (1, -1), padding),
                ("TOPPADDING", (0, 0), (-1, 0), 6),
                ("BOTTOMPADDING", (0, 0), (-1, 0), 1),
                ("TOPPADDING", (0, 1), (-1, 1), 0),
                ("BOTTOMPADDING", (0, 1), (-1, 1), 6),
                ("TOPPADDING", (0, 2), (-1, 2), 7),
                ("BOTTOMPADDING", (0, 2), (-1, 2), 0),
                ("TOPPADDING", (0, 3), (-1, 3), 2),
                ("BOTTOMPADDING", (0, 3), (-1, 3), 7),
            ]
        )
    )
    return KeepTogether([card, pdf.gap(8)])


def _links(links: Sequence[Mapping[str, str]]) -> list[Flowable]:
    held: list[Flowable] = []
    for link in links:
        url = escape(link["url"])
        held.append(
            Paragraph(
                f"<font name='{pdf.TEXT_BOLD}' color='{INK_HEX}'>{escape(link['label'])}</font>"
                f'&nbsp;&nbsp;<a href="{url}" color="{pdf.LINK}">{url}</a>',
                STYLES["link"],
            )
        )
    return held


def blocks(record: Mapping[str, Any]) -> list[Flowable]:
    """The worksheet record as the blocks its PDF is drawn from."""

    held: list[Flowable] = [
        pdf.eyebrow(record["eyebrow"].upper()),
        pdf.title(record["title"]),
        pdf.para(record["lead"], "lead"),
        pdf.gap(2),
        Paragraph("HOW TO USE IT", STYLES["label"]),
        _steps(record["how_to"]),
        pdf.gap(8),
    ]
    for number, module in enumerate(record["modules"], start=1):
        held.append(_module(number, module))
    held += [
        pdf.rule(space_before=4, space_after=8, color=pdf.GREEN, width=1.5),
        Paragraph(escape(record["closing"]), STYLES["closing"]),
        pdf.gap(6),
        *_links(record["links"]),
    ]
    return held


def worksheet(record: Mapping[str, Any]) -> bytes:
    """The worksheet record as its PDF."""

    return pdf.render(
        blocks(record),
        title=record["title"],
        folio=pdf.Folio(
            brand=BRAND, line=record["links"][0]["url"], link=record["links"][0]["url"]
        ),
        lang="en",
        subject=record["lead"],
        author=AUTHOR,
        creator=AUTHOR,
    )


def _steps(steps: Sequence[str]) -> Table:
    """The how-to steps as one numbered row of three."""

    width = CONTENT_WIDTH / len(steps)
    cells = [
        Paragraph(
            f"<font name='{pdf.HEAD_BOLD}' color='{INDIGO_HEX}'>"
            f"{index}</font>&nbsp;&nbsp;{escape(step)}",
            STYLES["step"],
        )
        for index, step in enumerate(steps, start=1)
    ]
    held = Table([cells], colWidths=[width] * len(steps), hAlign="LEFT")
    held.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (0, 0), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 12),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    return held
