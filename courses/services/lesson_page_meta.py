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
from html.parser import HTMLParser
from pathlib import PurePosixPath

from courses.services.module_numbering import module_display_title
from courses.views.shared_course_assets import (
    COURSE_ASSET_DEFAULT_VARIANT_WIDTH,
    COURSE_ASSET_VARIANT_WIDTHS,
    course_asset_variant_url,
)

DESCRIPTION_LENGTH = 155
LESSON_IMAGE_SIZES = "(max-width: 768px) calc(100vw - 2rem), 768px"

_LEADING_HEADING = re.compile(r"\A\s*<h([1-3])\b[^>]*>(.*?)</h\1>\s*", re.IGNORECASE | re.DOTALL)
_ANY_HEADING = re.compile(r"<h([1-6])\b[^>]*>(.*?)</h\1>", re.IGNORECASE | re.DOTALL)
_PARAGRAPH = re.compile(r"<p\b[^>]*>(.*?)</p>", re.IGNORECASE | re.DOTALL)
_TAG = re.compile(r"<[^>]+>")
_ORDINAL_PREFIX = re.compile(r"\A\d+(?:\.\d+)*[.)]?\s+")
_STRIPPED_NOTES_HEADINGS = frozenset({"notes", "community notes"})
_MANAGED_COURSE_ASSET_RE = re.compile(
    r"\A/course-assets/lessons/"
    r"(?P<lesson_id>[0-9a-f-]{36})/(?P<checksum>[0-9a-f]{64})/"
    r"(?P<filename>[A-Za-z0-9][A-Za-z0-9._-]*)\Z"
)
_RASTER_IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".webp"})


class _LessonImageOptimizer(HTMLParser):
    """Rewrite lesson ``<img>`` tags to serve responsive WebP variants lazily.

    Managed raster images (PNG, JPEG, WebP) under ``/course-assets/lessons/``
    are rewritten to ``/images/_course/<width>/...webp`` with a ``srcset`` and
    ``sizes`` attribute so browsers download right-sized WebP from CloudFront's
    ``/images/*`` edge cache instead of full-resolution originals.  All lesson
    images also get ``loading="lazy"`` and ``decoding="async"`` unless already
    specified.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._out: list[str] = []

    def result(self) -> str:
        return "".join(self._out)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._out.append(self._render_tag(tag, attrs, self_closing=False))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._out.append(self._render_tag(tag, attrs, self_closing=True))

    def handle_endtag(self, tag: str) -> None:
        self._out.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        self._out.append(html.escape(data, quote=False))

    def handle_entityref(self, name: str) -> None:
        self._out.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self._out.append(f"&#{name};")

    def handle_comment(self, data: str) -> None:
        self._out.append(f"<!--{data}-->")

    def _render_tag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
        *,
        self_closing: bool,
    ) -> str:
        if tag.lower() != "img":
            return self._format_tag(tag, attrs, self_closing=self_closing)

        attr_dict: dict[str, str | None] = dict(attrs)
        src = (attr_dict.get("src") or "").strip()
        match = _MANAGED_COURSE_ASSET_RE.match(src)
        if match is not None:
            filename = match.group("filename")
            if PurePosixPath(filename).suffix.lower() in _RASTER_IMAGE_SUFFIXES:
                lesson_id = match.group("lesson_id")
                checksum = match.group("checksum")
                attr_dict["src"] = course_asset_variant_url(
                    lesson_id,
                    checksum,
                    filename,
                    COURSE_ASSET_DEFAULT_VARIANT_WIDTH,
                )
                attr_dict["srcset"] = ", ".join(
                    f"{course_asset_variant_url(lesson_id, checksum, filename, width)} {width}w"
                    for width in COURSE_ASSET_VARIANT_WIDTHS
                )
                if not attr_dict.get("sizes"):
                    attr_dict["sizes"] = LESSON_IMAGE_SIZES
        if not attr_dict.get("loading"):
            attr_dict["loading"] = "lazy"
        if not attr_dict.get("decoding"):
            attr_dict["decoding"] = "async"
        return self._format_tag(tag, list(attr_dict.items()), self_closing=self_closing)

    @staticmethod
    def _format_tag(
        tag: str,
        attrs: list[tuple[str, str | None]],
        *,
        self_closing: bool,
    ) -> str:
        parts = [f"<{tag}"]
        for name, value in attrs:
            if value is None:
                parts.append(f" {name}")
            else:
                parts.append(f' {name}="{html.escape(value, quote=True)}"')
        parts.append(" />" if self_closing else ">")
        return "".join(parts)


def _optimize_lesson_images(fragment: str) -> str:
    if "<img" not in fragment.lower():
        return fragment
    optimizer = _LessonImageOptimizer()
    optimizer.feed(fragment)
    optimizer.close()
    return optimizer.result()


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
    """The lesson body without duplicate heading/legacy Notes and with optimized images."""

    body = rendered_html or ""
    match = _LEADING_HEADING.match(body)
    if match and _comparable(match.group(2)) == _comparable(lesson_title):
        body = body[match.end() :]
    return _optimize_lesson_images(_strip_notes_sections(body))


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
