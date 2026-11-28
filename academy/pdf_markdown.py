"""Synced Markdown as the blocks of an Academy PDF.

The overview texts are Markdown (headings, paragraphs, bullet lists, links).
mistune, the parser the site's pages already read Markdown with, turns a text
into its syntax tree; this module walks that tree and writes reportlab
paragraphs and lists.  Text is escaped on the way, a link is drawn as a link
only when it is a web or mail address, and a block the documents do not use (a
quote, a rule, a code block) is still drawn as its words, so no sentence of
the copy can go missing.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from html import escape, unescape
from typing import Any, cast

import mistune
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import Flowable, HRFlowable, Paragraph

Styles = Mapping[str, ParagraphStyle]

_MARKDOWN = mistune.create_markdown(renderer="ast")
#: The links a PDF may carry: a web or mail address, never a script or a file.
LINK_SCHEMES = ("https://", "http://", "mailto:")


def inline(tokens: Sequence[Mapping], link_color: str = "") -> str:
    """Inline Markdown as the markup a reportlab paragraph reads."""

    held: list[str] = []
    for token in tokens:
        kind = token["type"]
        children = token.get("children") or []
        if kind == "text":
            held.append(escape(token["raw"]))
        elif kind == "codespan":
            held.append(f'<font name="Courier">{escape(token["raw"])}</font>')
        elif kind == "softbreak":
            held.append(" ")
        elif kind == "linebreak":
            held.append("<br/>")
        elif kind == "link":
            url = str((token.get("attrs") or {}).get("url") or "")
            label = inline(children, link_color)
            if url.startswith(LINK_SCHEMES):
                color = f' color="{link_color}"' if link_color else ""
                held.append(f'<a href="{escape(url, quote=True)}"{color}>{label}</a>')
            else:
                held.append(label)
        elif kind in {"strong", "emphasis"}:
            tag = "b" if kind == "strong" else "i"
            held.append(f"<{tag}>{inline(children, link_color)}</{tag}>")
        elif "raw" in token:
            held.append(escape(str(token["raw"])))
        else:
            held.append(inline(children, link_color))
    return "".join(held)


def plain(tokens: Sequence[Mapping]) -> str:
    """Inline Markdown as its words (for a bookmark or the plain-text checks)."""

    return re.sub(r"<[^>]+>", "", unescape(inline(tokens)))


class Bookmark(Flowable):
    """A named place in the document, listed in the PDF's outline."""

    def __init__(self, key: str, title: str, level: int = 0) -> None:
        super().__init__()
        self.key = key
        self.title = title
        self.level = level

    def wrap(self, avail_width: float, avail_height: float) -> tuple[float, float]:
        return (0, 0)

    def draw(self) -> None:
        self.canv.bookmarkPage(self.key)
        self.canv.addOutlineEntry(self.title, self.key, self.level, closed=0)


def blocks(
    markdown: str,
    styles: Styles,
    *,
    link_color: str,
    bullet_color,
    bullet_font: str,
    bullet_size: float = 10,
    prefix: str = "section",
) -> list[Flowable]:
    """The Markdown text as flowables, each heading a place in the outline.

    ``styles`` names the paragraph styles by kind: ``title`` (a level-one
    heading), ``heading`` (the levels below), ``body``, ``bullet``, ``note``
    (a quote) and ``code``.
    """
    tokens = cast(list[dict[str, Any]], _MARKDOWN(markdown))
    return _blocks(tokens, styles, link_color, bullet_color, bullet_font, bullet_size, prefix)


def _blocks(
    tokens: Sequence[Mapping],
    styles: Styles,
    link_color: str,
    bullet_color,
    bullet_font: str,
    bullet_size: float,
    prefix: str,
) -> list[Flowable]:
    held: list[Flowable] = []
    headings = 0
    for token in tokens:
        kind = token["type"]
        children = token.get("children") or []
        if kind == "blank_line":
            continue
        if kind == "heading":
            headings += 1
            level = int(token.get("level") or 1)
            key = f"{prefix}-{headings}"
            held.append(Bookmark(key, plain(children)))
            held.append(
                Paragraph(
                    inline(children, link_color), styles["title" if level == 1 else "heading"]
                )
            )
        elif kind == "paragraph":
            held.append(Paragraph(inline(children, link_color), styles["body"]))
        elif kind == "list":
            held.extend(_list(token, styles, link_color, bullet_color, bullet_font, bullet_size))
        elif kind == "block_quote":
            held.extend(
                Paragraph(inline(item.get("children") or [], link_color), styles["note"])
                for item in children
            )
        elif kind == "thematic_break":
            held.append(
                HRFlowable(
                    width="100%", thickness=0.8, color=bullet_color, spaceBefore=4, spaceAfter=8
                )
            )
        elif kind == "block_code":
            held.append(
                Paragraph(
                    escape(str(token.get("raw") or "")).replace("\n", "<br/>"), styles["code"]
                )
            )
        elif children:
            held.append(Paragraph(inline(children, link_color), styles["body"]))
        else:
            held.append(Paragraph(escape(str(token.get("raw") or "")), styles["body"]))
    return held


def bullet_style(
    base: ParagraphStyle,
    *,
    bullet_color,
    bullet_font: str,
    bullet_size: float = 10,
    left: float = 12,
) -> ParagraphStyle:
    """A paragraph style that carries its own bullet: the bullet hangs at the
    margin and the text is indented, so a wrapped line aligns under the first."""

    return ParagraphStyle(
        f"{base.name}-bullet",
        parent=base,
        leftIndent=left,
        bulletIndent=0,
        bulletFontName=bullet_font,
        bulletFontSize=bullet_size,
        bulletColor=bullet_color,
        spaceBefore=2.5,
    )


def list_of(items: Sequence[Sequence[Flowable]], style: ParagraphStyle) -> list[Flowable]:
    """Each item as its paragraphs, the first one with a bullet before it."""

    held: list[Flowable] = []
    for parts in items:
        for number, part in enumerate(parts):
            if isinstance(part, Paragraph) and number == 0:
                held.append(Paragraph(part.text, style, bulletText="\u2022"))
            else:
                held.append(part)
    return held


def _list(
    token: Mapping,
    styles: Styles,
    link_color: str,
    bullet_color,
    bullet_font: str,
    bullet_size: float,
) -> list[Flowable]:
    """A Markdown list: one bulleted paragraph per item; a nested list follows
    its item, indented one step more."""

    style = bullet_style(
        styles["bullet"],
        bullet_color=bullet_color,
        bullet_font=bullet_font,
        bullet_size=bullet_size,
        left=styles["bullet"].leftIndent + 12,
    )
    items: list[list[Flowable]] = []
    for item in token.get("children") or []:
        parts: list[Flowable] = []
        for child in item.get("children") or []:
            kind = child["type"]
            if kind in {"block_text", "paragraph"}:
                parts.append(Paragraph(inline(child.get("children") or [], link_color), style))
            elif kind == "list":
                parts.extend(
                    _list(child, styles, link_color, bullet_color, bullet_font, bullet_size)
                )
            else:
                parts.extend(
                    _blocks(
                        [child],
                        styles,
                        link_color,
                        bullet_color,
                        bullet_font,
                        bullet_size,
                        "nested",
                    )
                )
        items.append(parts)
    return list_of(items, style)
