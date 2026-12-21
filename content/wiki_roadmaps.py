"""Render the learning path in the two synced wiki roadmap articles."""

import re
from collections.abc import Sequence
from typing import Any

from django.template.loader import render_to_string

ROADMAP_SLUGS = frozenset({"data-engineer-roadmap", "ai-engineering-roadmap"})
_REGISTRATION = re.compile(
    r"\[(?P<label>[^\[\]]+)\]"
    r"\((?P<href>/courses/(?:de|llm)-zoomcamp\?utm_[^()\s]+#register)\)"
)


def _article_blocks(blocks: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Render a standalone, tagged course registration link as the shared CTA."""
    segments: list[dict[str, Any]] = []
    prose: list[dict[str, Any]] = []
    for block in blocks:
        link = _REGISTRATION.fullmatch(block.get("markdown", ""))
        if link and block["kind"] == "paragraph":
            if prose:
                segments.append({"prose": prose})
                prose = []
            segments.append({"registration": link.groupdict()})
        else:
            prose.append(block)
    if prose:
        segments.append({"prose": prose})
    return segments


def render_roadmap(slug: str, blocks: Sequence[dict[str, Any]]) -> str | None:
    """Use H3s under the synced 'Learning path' H2 as the roadmap nodes.

    The upstream Markdown remains a complete readable article and its heading
    fragments double as per-path local progress keys. Old content can still
    render during the interval between a code deploy and the content sync.
    """
    if slug not in ROADMAP_SLUGS:
        return None
    h2 = [
        index
        for index, block in enumerate(blocks)
        if block["kind"] == "heading" and block["level"] == 2
    ]
    start = next((index for index in h2 if blocks[index]["id"] == "learning-path"), None)
    if start is None:
        return None
    end = next((index for index in h2 if index > start), len(blocks))
    headings = [
        index
        for index in range(start + 1, end)
        if blocks[index]["kind"] == "heading" and blocks[index]["level"] == 3
    ]
    if not headings:
        return None

    nodes = [
        {
            "heading": blocks[index],
            "content": _article_blocks(blocks[index + 1 : next_index]),
            "optional": blocks[index]["text"].endswith("(optional)"),
        }
        for index, next_index in zip(headings, [*headings[1:], end], strict=True)
    ]
    return render_to_string(
        "public/_wiki_roadmap.html",
        {
            "slug": slug,
            "heading": blocks[start],
            "intro": [*blocks[:start], *blocks[start + 1 : headings[0]]],
            "nodes": nodes,
            "after": _article_blocks(blocks[end:]),
        },
    )
