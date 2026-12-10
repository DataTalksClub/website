"""The lesson page's head and body text: its own title, description and body.

A lesson page used to share its module's ``<title>`` shape, describe itself
as "<Lesson>, part of <Module> in the current <Course> curriculum." and draw
the lesson file's opening heading right under an ``h1`` with the same words.
These helpers give each lesson page a title of its own, a description taken
from the lesson's first paragraph, and the body without that repeated
heading.  The stored lesson is never changed.
"""

from __future__ import annotations

import html
import re

from courses.services.module_numbering import module_display_title

DESCRIPTION_LENGTH = 155

_LEADING_HEADING = re.compile(r"\A\s*<h([1-3])\b[^>]*>(.*?)</h\1>\s*", re.IGNORECASE | re.DOTALL)
_ANY_HEADING = re.compile(r"<h([1-6])\b[^>]*>(.*?)</h\1>", re.IGNORECASE | re.DOTALL)
_PARAGRAPH = re.compile(r"<p\b[^>]*>(.*?)</p>", re.IGNORECASE | re.DOTALL)
_TAG = re.compile(r"<[^>]+>")
_ORDINAL_PREFIX = re.compile(r"\A\d+(?:\.\d+)*[.)]?\s+")
_STRIPPED_NOTES_HEADINGS = frozenset({"notes", "community notes"})


def _plain(fragment: str) -> str:
    text = html.unescape(_TAG.sub(" ", fragment or ""))
    return re.sub(r"\s+", " ", text).strip()


def _comparable(text: str) -> str:
    return _ORDINAL_PREFIX.sub("", _plain(text)).casefold().rstrip(" .:")


def _strip_notes_sections(body: str) -> str:
    """Remove legacy GitHub ``Notes`` / ``Community notes`` sections from lesson HTML."""

    headings = list(_ANY_HEADING.finditer(body))
    if not headings:
        return body
    cut_ranges: list[tuple[int, int]] = []
    index = 0
    while index < len(headings):
        match = headings[index]
        level = int(match.group(1))
        if (
            level <= 3
            and _plain(match.group(2)).casefold().rstrip(" .:") in _STRIPPED_NOTES_HEADINGS
        ):
            end = len(body)
            next_index = index + 1
            while next_index < len(headings):
                if int(headings[next_index].group(1)) <= level:
                    end = headings[next_index].start()
                    break
                next_index += 1
            cut_ranges.append((match.start(), end))
            index = next_index
        else:
            index += 1
    if not cut_ranges:
        return body
    parts: list[str] = []
    cursor = 0
    for start, end in cut_ranges:
        parts.append(body[cursor:start])
        cursor = end
    parts.append(body[cursor:])
    return "".join(parts).rstrip()


def lesson_body_html(rendered_html: str, lesson_title: str) -> str:
    """The lesson body without a duplicate opening heading or legacy Notes section."""

    body = rendered_html or ""
    match = _LEADING_HEADING.match(body)
    if match and _comparable(match.group(2)) == _comparable(lesson_title):
        body = body[match.end() :]
    return _strip_notes_sections(body)


def lesson_description(rendered_html: str, *, fallback: str = "") -> str:
    """The lesson's first paragraph as plain text, cut to about 155 characters.

    A paragraph holding only an image (or nothing) is skipped.  Text longer
    than the limit is cut at a word boundary and ends in an ellipsis.
    """

    for match in _PARAGRAPH.finditer(rendered_html or ""):
        text = _plain(match.group(1))
        if len(text) < 20:
            continue
        if len(text) <= DESCRIPTION_LENGTH:
            return text
        cut = text[: DESCRIPTION_LENGTH - 1].rsplit(" ", 1)[0].rstrip(" ,;:-–—")
        return f"{cut}…"
    return fallback


def lesson_document_title(lesson, module, course) -> str:
    """``<Lesson> — <Module> · <Course short name>``: unique per lesson page."""

    return f"{lesson.title} — {module_display_title(module.title)} · {course.short_title}"
