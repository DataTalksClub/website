"""Draw a printable download worksheet as a PDF.

The worksheet is its synced ``download_worksheet`` record (authored as
``downloads/<slug>.yaml`` in the structured content repository), word for word.
Each module is one block under a thin rule: its number in the margin, its
title and what it is for, the checklist as tick boxes, the mini task as one
more tick box, and, when the record names one, a link to where to learn it.
The type, palette and page frame are the site's own, shared with the Academy
documents (``academy.pdf``), so the same record always draws the same bytes.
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
#: The palette as reportlab's inline ``<font color>`` markup spells it.
INDIGO_HEX = "#5a62c4"
INK_HEX = "#1e2136"

STYLES: dict[str, ParagraphStyle] = {
    "number": ParagraphStyle(
        "number", fontName=pdf.HEAD_BOLD, fontSize=18, leading=20, textColor=pdf.INDIGO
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


def _module(number: int, module: Mapping[str, Any]) -> Flowable:
    """One concept: number in the margin, then title, focus, checklist, task and learn link."""

    margin = 30
    text = CONTENT_WIDTH - margin
    task = Paragraph(
        f"<font name='{pdf.TEXT_BOLD}'>Mini task.</font> {escape(module['task'])}", STYLES["item"]
    )
    # The mini task is one more tick box, its text led by a bold label.
    task_row = Table([[Box(), task]], colWidths=[BOX + 6, text - BOX - 6], hAlign="LEFT")
    task_row.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (0, 0), 2.6),
                ("TOPPADDING", (1, 0), (1, 0), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )
    body = [
        Paragraph(escape(module["title"]), STYLES["module_title"]),
        Paragraph(escape(module["focus"]), STYLES["focus"]),
        pdf.gap(6),
        _ticks(module["checks"], text),
        pdf.gap(3),
        task_row,
    ]
    learn = module.get("learn")
    if learn:
        url = escape(learn["url"])
        body.append(
            Paragraph(
                f"<font name='{pdf.TEXT_BOLD}' color='{INK_HEX}'>Learn it:</font>&nbsp;"
                f'<a href="{url}" color="{pdf.LINK}">{escape(learn["label"])}</a>',
                STYLES["link"],
            )
        )
    block = Table(
        [[Paragraph(str(number), STYLES["number"]), body]],
        colWidths=[margin, text],
        hAlign="LEFT",
    )
    block.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LINEABOVE", (0, 0), (-1, 0), 0.6, pdf.LINE_SOFT),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 10),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
            ]
        )
    )
    return KeepTogether([block])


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
        pdf.rule(space_before=0, space_after=10, color=pdf.LINE_SOFT, width=0.6),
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
    """The how-to steps as a numbered list, one step per line."""

    number = 14
    rows = [
        [
            Paragraph(
                f"<font name='{pdf.HEAD_BOLD}' color='{INDIGO_HEX}'>{index}</font>",
                STYLES["step"],
            ),
            Paragraph(escape(step), STYLES["step"]),
        ]
        for index, step in enumerate(steps, start=1)
    ]
    held = Table(rows, colWidths=[number, CONTENT_WIDTH - number], hAlign="LEFT")
    held.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    return held
