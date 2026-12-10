"""Draw a printable download worksheet as a PDF.

The worksheet is its synced ``download_worksheet`` record (authored as
``downloads/<slug>.yaml`` in the structured content repository), word for word.
Each module is one block under a thin rule: its number and title, what it is
for, the checklist as tick boxes, the mini task as the last tick box, and, when
the record names one, a link to where to learn it.  A block never splits across
pages: the blocks are shared out so every page is about equally full, and the
room left on a page goes between its blocks.  The type, palette and page frame
are the site's own, shared with the Academy documents (``academy.pdf``), so the
same record always draws the same bytes.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.platypus import Flowable, PageBreak, Paragraph, Table, TableStyle

from academy import pdf

AUTHOR = "DataTalks.Club"
BRAND = "DataTalks.Club"
#: reportlab's frame keeps 6pt clear inside each of its edges.
FRAME_PADDING = 6
WIDTH = pdf.PAGE_WIDTH - 2 * pdf.MARGIN - 2 * FRAME_PADDING
HEIGHT = pdf.PAGE_HEIGHT - pdf.MARGIN - pdf.BOTTOM - 2 * FRAME_PADDING
#: The column the block numbers hang in; titles, text and tick boxes start after it.
NUMBER = 27
BOX = 9
BOX_GAP = 8
#: The space above and below a block, and how much of a page's spare room one may take.
PAD = 9
MAX_STRETCH = 6
#: Rules and tick boxes are drawn dark enough to survive a black-and-white printer.
RULE = colors.HexColor("#b4b8cc")
BOX_STROKE = colors.HexColor("#4c5066")
INK_HEX = "#1e2136"
MUTED_HEX = "#5c6076"
#: Source Sans 3 capitals are 0.66 em tall; a tick box is centred on them.
CAP_HEIGHT = 0.66

STYLES: dict[str, ParagraphStyle] = {
    "title": ParagraphStyle(
        "title", fontName=pdf.HEAD_BOLD, fontSize=24, leading=29, textColor=pdf.INK
    ),
    "lead": ParagraphStyle(
        "lead", fontName=pdf.TEXT, fontSize=12, leading=16.5, textColor=pdf.BODY_TEXT
    ),
    "heading": ParagraphStyle(
        "heading", fontName=pdf.TEXT_BOLD, fontSize=10.5, leading=14, textColor=pdf.INK
    ),
    "module_title": ParagraphStyle(
        "module_title", fontName=pdf.HEAD_BOLD, fontSize=13, leading=16, textColor=pdf.INK
    ),
    "focus": ParagraphStyle(
        "focus", fontName=pdf.TEXT, fontSize=10, leading=13, textColor=pdf.BODY_TEXT
    ),
    "item": ParagraphStyle("item", fontName=pdf.TEXT, fontSize=10, leading=13, textColor=pdf.INK),
    "step": ParagraphStyle("step", fontName=pdf.TEXT, fontSize=10, leading=13.5, textColor=pdf.INK),
    "learn": ParagraphStyle(
        "learn", fontName=pdf.TEXT, fontSize=9.5, leading=13, textColor=pdf.MUTED
    ),
    "closing": ParagraphStyle(
        "closing", fontName=pdf.TEXT, fontSize=10.5, leading=14.5, textColor=pdf.INK
    ),
    "link": ParagraphStyle("link", fontName=pdf.TEXT, fontSize=10, leading=14, textColor=pdf.INK),
}

_FLUSH = [
    ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ("LEFTPADDING", (0, 0), (-1, -1), 0),
    ("RIGHTPADDING", (0, 0), (-1, -1), 0),
    ("TOPPADDING", (0, 0), (-1, -1), 0),
    ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
]


class Box(Flowable):
    """An empty tick box."""

    def __init__(self, size: float = BOX) -> None:
        super().__init__()
        self.size = size
        self.width = size
        self.height = size

    def draw(self) -> None:
        inset = 0.5
        self.canv.setStrokeColor(BOX_STROKE)
        self.canv.setLineWidth(0.9)
        self.canv.roundRect(
            inset, inset, self.size - 2 * inset, self.size - 2 * inset, 1.4, stroke=1, fill=0
        )


def _stack(rows: Sequence[Flowable], width: float, gaps: Sequence[float]) -> Table:
    """The flowables one under another, ``gaps[i]`` points of air above row ``i``."""

    held = Table([[row] for row in rows], colWidths=[width], hAlign="LEFT")
    held.setStyle(
        TableStyle(
            _FLUSH + [("TOPPADDING", (0, i), (0, i), gap) for i, gap in enumerate(gaps) if gap]
        )
    )
    return held


def _ticks(items: Sequence[Paragraph], width: float, between: float = 3.5) -> Table:
    """The paragraphs as tick-box rows, each box centred on the capitals of its first line."""

    style = items[0].style
    ascent, _descent = pdfmetrics.getAscentDescent(style.fontName, style.fontSize)
    lift = ascent - CAP_HEIGHT * style.fontSize / 2 - BOX / 2
    rows = [[Box(), item] for item in items]
    held = Table(rows, colWidths=[BOX + BOX_GAP, width - BOX - BOX_GAP], hAlign="LEFT")
    held.setStyle(
        TableStyle(
            [
                *_FLUSH,
                ("TOPPADDING", (0, 0), (0, -1), lift),
                ("BOTTOMPADDING", (0, 0), (-1, -2), between),
            ]
        )
    )
    return held


def _module(number: int, module: Mapping[str, Any], pad: float = PAD) -> Table:
    """One concept: number, title and focus, then the checklist, the task and the learn link."""

    text = WIDTH - NUMBER
    items = [Paragraph(escape(check), STYLES["item"]) for check in module["checks"]]
    # The mini task is the last tick box, its text led by a bold label.
    items.append(
        Paragraph(
            f"<font name='{pdf.TEXT_BOLD}'>Mini task:</font> {escape(module['task'])}",
            STYLES["item"],
        )
    )
    rows: list[Flowable] = [
        Paragraph(escape(module["title"]), STYLES["module_title"]),
        Paragraph(escape(module["focus"]), STYLES["focus"]),
        _ticks(items, text),
    ]
    gaps = [0.0, 2.0, 7.0]
    learn = module.get("learn")
    if learn:
        url = escape(learn["url"])
        rows.append(
            Paragraph(
                f"<font name='{pdf.TEXT_BOLD}' color='{INK_HEX}'>Learn it:</font> "
                f'<a href="{url}" color="{pdf.LINK}"><u>{escape(learn["label"])}</u></a>',
                STYLES["learn"],
            )
        )
        gaps.append(7.0)
    number_style = ParagraphStyle("number", parent=STYLES["module_title"], textColor=pdf.MUTED)
    block = Table(
        [[Paragraph(str(number), number_style), _stack(rows, text, gaps)]],
        colWidths=[NUMBER, text],
        hAlign="LEFT",
    )
    block.setStyle(
        TableStyle(
            [
                *_FLUSH,
                ("LINEABOVE", (0, 0), (-1, 0), 0.6, RULE),
                ("TOPPADDING", (0, 0), (-1, -1), pad),
                ("BOTTOMPADDING", (0, 0), (-1, -1), pad + 1),
            ]
        )
    )
    return block


def _steps(steps: Sequence[str]) -> Table:
    """The how-to steps as a numbered list, one step per row."""

    number = 14
    rows = [
        [Paragraph(f"{index}.", STYLES["step"]), Paragraph(escape(step), STYLES["step"])]
        for index, step in enumerate(steps, start=1)
    ]
    held = Table(rows, colWidths=[number, WIDTH - number], hAlign="LEFT")
    held.setStyle(TableStyle([*_FLUSH, ("BOTTOMPADDING", (0, 0), (-1, -2), 2.5)]))
    return held


def _head(record: Mapping[str, Any]) -> Table:
    """The title, the lead and how to use the worksheet."""

    rows = [
        Paragraph(escape(record["title"]), STYLES["title"]),
        Paragraph(escape(record["lead"]), STYLES["lead"]),
        Paragraph("How to use this tracker", STYLES["heading"]),
        _steps(record["how_to"]),
    ]
    held = _stack(rows, WIDTH, [0, 6, 16, 4])
    held.setStyle(TableStyle([("BOTTOMPADDING", (0, -1), (-1, -1), 14)]))
    return held


def _closing(record: Mapping[str, Any], pad: float = PAD) -> Table:
    """The closing line and the links, under the rule that ends the last block."""

    rows: list[Flowable] = [Paragraph(escape(record["closing"]), STYLES["closing"])]
    gaps = [0.0]
    for index, link in enumerate(record["links"]):
        url = escape(link["url"])
        rows.append(
            Paragraph(
                f"<font name='{pdf.TEXT_BOLD}'>{escape(link['label'])}:</font> "
                f'<a href="{url}" color="{pdf.LINK}"><u>{_bare(url)}</u></a>',
                STYLES["link"],
            )
        )
        gaps.append(1.5 if index else 9.0)
    held = _stack(rows, WIDTH, gaps)
    held.setStyle(
        TableStyle([("LINEABOVE", (0, 0), (-1, 0), 0.6, RULE), ("TOPPADDING", (0, 0), (0, 0), pad)])
    )
    return held


def _bare(url: str) -> str:
    """A web address as people say it: without the scheme."""

    return url.removeprefix("https://")


def _height(flowable: Flowable) -> float:
    return flowable.wrap(WIDTH, HEIGHT)[1]


def _pages(heights: Sequence[float], room: float) -> list[list[int]]:
    """The units by page when a page holds ``room`` points; unit 1 stays with unit 0."""

    pages: list[list[int]] = [[]]
    used = 0.0
    for index, height in enumerate(heights):
        if pages[-1] and index != 1 and used + height > room:
            pages.append([])
            used = 0.0
        pages[-1].append(index)
        used += height
    return pages


def _balanced(heights: Sequence[float]) -> list[list[int]]:
    """The fewest pages the units fit on, shared out so no page is fuller than it has to be."""

    room = HEIGHT - 2
    pages = _pages(heights, room)
    low, high = max(heights), room
    for _ in range(24):
        middle = (low + high) / 2
        if len(_pages(heights, middle)) == len(pages):
            high = middle
        else:
            low = middle
    return _pages(heights, high)


def blocks(record: Mapping[str, Any]) -> list[Flowable]:
    """The worksheet record as the blocks its PDF is drawn from."""

    modules = record["modules"]
    units = [_head(record), *(_module(n, module) for n, module in enumerate(modules, 1))]
    units.append(_closing(record))
    heights = [_height(unit) for unit in units]
    held: list[Flowable] = []
    for page in _balanced(heights):
        if held:
            held.append(PageBreak())
        # A page's spare room goes between its blocks, half above and half below each rule.
        spare = HEIGHT - 2 - sum(heights[index] for index in page)
        ruled = [index for index in page if index]
        pad = PAD + max(0.0, min(MAX_STRETCH, spare / (2 * max(len(ruled), 1))))
        for index in page:
            if index == 0:
                held.append(_head(record))
            elif index <= len(modules):
                held.append(_module(index, modules[index - 1], pad))
            else:
                held.append(_closing(record, pad))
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
