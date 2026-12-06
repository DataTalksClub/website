"""Read rules out of a stylesheet without depending on its indentation.

The design system is a static file whose shared declarations are often written
once for a list of selectors (``.card, .stat-tile, .event-item { ... }``), so a
test asking "what does ``.event-item`` declare?" must look at every top-level rule
that lists it, not at one block found by its indentation.
"""

from __future__ import annotations

import re

_COMMENT = re.compile(r"/\*.*?\*/", re.S)


def _top_level_rules(css: str) -> list[tuple[str, str]]:
    css = _COMMENT.sub("", css)
    # A template: read only its stylesheet, without the template's own tags.
    if "</style>" in css:
        css = "\n".join(re.findall(r"<style[^>]*>(.*?)</style>", css, re.S))
    css = re.sub(r"\{% comment %\}.*?\{% endcomment %\}", "", css, flags=re.S)
    css = re.sub(r"\{%.*?%\}|\{\{.*?\}\}|\{#.*?#\}", "", css, flags=re.S)
    css = _COMMENT.sub("", css)
    rules: list[tuple[str, str]] = []
    depth = 0
    start = 0
    selector = ""
    body_start = 0
    for index, char in enumerate(css):
        if char == "{":
            if depth == 0:
                selector = css[start:index]
                body_start = index + 1
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                rules.append((selector.strip(), css[body_start:index]))
                start = index + 1
    return rules


def selector_list(selector_text: str) -> list[str]:
    """Split a selector list on its top-level commas, whitespace-normalised."""

    items: list[str] = []
    depth = 0
    current = ""
    for char in selector_text:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        if char == "," and depth == 0:
            items.append(" ".join(current.split()))
            current = ""
        else:
            current += char
    items.append(" ".join(current.split()))
    return [item for item in items if item]


def declarations_for(css: str, selector: str) -> str:
    """Every declaration block of a top-level rule whose selector list names ``selector``."""

    wanted = " ".join(selector.split())
    return "\n".join(
        body
        for head, body in _top_level_rules(css)
        if not head.startswith("@") and wanted in selector_list(head)
    )


_STYLESHEET_LINK = re.compile(r"<link\b[^>]*\brel=\"stylesheet\"[^>]*>")
_HREF = re.compile(r"\bhref=\"([^\"]+)\"")
#: Where the design system's own hashed sheets are served from.
DESIGN_SYSTEM_SHEET_PREFIX = "/static/core/css/"


def stylesheet_links(body: str) -> list[str]:
    """The href of every ``<link rel="stylesheet">`` in a rendered page."""

    return [
        match.group(1)
        for link in _STYLESHEET_LINK.findall(body)
        if (match := _HREF.search(link)) is not None
    ]


def foreign_stylesheets(body: str) -> list[str]:
    """Linked stylesheets that are not the design system's own sheets.

    A page links the shared design system (and the feature sheets it draws) from
    ``core/css/``; anything else -- a legacy shell, a vendor or CDN sheet -- is a
    regression.
    """

    return [
        href for href in stylesheet_links(body) if not href.startswith(DESIGN_SYSTEM_SHEET_PREFIX)
    ]


def links_the_design_system(body: str) -> bool:
    """True when the page links the core design-system sheet."""

    return any(
        href.startswith(DESIGN_SYSTEM_SHEET_PREFIX + "design-system")
        for href in stylesheet_links(body)
    )
