"""The module page's syllabus: what the import stored about a module, ready to draw.

Everything here comes from fields the curriculum import fills (the module
write-up parsed into structured fields, lesson summaries and durations, the
code link).  Nothing is parsed at render time, and every part is optional: a
module whose write-up has not been imported yet simply draws fewer sections.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from courses.registration import render_markdown

if TYPE_CHECKING:
    from courses.models import SharedLesson

_MD_LINK = re.compile(r"(?<!!)\[([^\]]+)\]\(([^)\s]+)(\s+\"[^\"]*\")?\)")
_SKIPPED_SECTION_HEADINGS = frozenset({"license", "licence"})


@dataclass
class SyllabusSection:
    heading: str
    html: str


@dataclass
class SyllabusLesson:
    lesson: SharedLesson
    number: int
    url: str
    description: str = ""
    minutes: int | None = None
    is_read: bool = False


@dataclass
class SyllabusPart:
    title: str
    summary: str
    lessons: list[SyllabusLesson]

    @property
    def first(self) -> int:
        return self.lessons[0].number if self.lessons else 0

    @property
    def last(self) -> int:
        return self.lessons[-1].number if self.lessons else 0


@dataclass
class ModuleSyllabus:
    intro: str = ""
    intro_html: str = ""
    outcomes: list[str] = field(default_factory=list)
    sections: list[SyllabusSection] = field(default_factory=list)
    parts: list[SyllabusPart] = field(default_factory=list)
    recordings: list[dict] = field(default_factory=list)
    further: list[dict] = field(default_factory=list)
    notes: list[dict] = field(default_factory=list)
    code_url: str = ""
    total_minutes: int | None = None

    @property
    def has_overview(self) -> bool:
        return bool(self.intro_html or self.intro or self.outcomes or self.sections)

    @property
    def has_extras(self) -> bool:
        return bool(self.recordings or self.further or self.code_url)

    @property
    def extras_heading(self) -> str:
        """The extras band's heading, naming only what the module has."""

        kinds = [
            name
            for name, present in (
                ("recordings", self.recordings),
                ("further reading", self.further),
                ("code", self.code_url),
            )
            if present
        ]
        if not kinds:
            return ""
        if len(kinds) == 1:
            return kinds[0].capitalize()
        text = ", ".join(kinds[:-1]) + " and " + kinds[-1]
        return text[0].upper() + text[1:]


def _first(obj, *names, default=None):
    for name in names:
        value = getattr(obj, name, None)
        if value not in (None, "", [], {}):
            return value
    return default


def _minutes(lesson) -> int | None:
    seconds = _first(lesson, "video_duration_seconds", "duration_seconds")
    if seconds:
        return max(1, round(int(seconds) / 60))
    minutes = _first(lesson, "duration_minutes")
    return int(minutes) if minutes else None


def _links(value) -> list[dict]:
    """``[{title, url}]`` from a stored list of dicts or ``[title, url]`` pairs."""

    links = []
    for item in value or []:
        if isinstance(item, dict):
            url = item.get("url") or item.get("href") or ""
            title = item.get("title") or item.get("label") or url
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            title, url = item
        else:
            continue
        if url:
            links.append({"title": title, "url": url})
    return links


def _lesson_link_map(lessons, lesson_url) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for lesson in lessons:
        url = lesson_url(lesson)
        source_path = getattr(lesson, "source_path", "") or ""
        if source_path:
            mapping[PurePosixPath(source_path).name] = url
        slug = getattr(lesson, "slug", "") or ""
        if slug:
            mapping.setdefault(f"{slug}.md", url)
    return mapping


def _render_overview_markdown(markdown_text: str, link_map: dict[str, str]) -> str:
    if not markdown_text or not markdown_text.strip():
        return ""

    def replace(match: re.Match[str]) -> str:
        label, target, title = match.group(1), match.group(2), match.group(3) or ""
        path, sep, fragment = target.partition("#")
        resolved = link_map.get(path.removeprefix("./"))
        if not resolved:
            return match.group(0)
        return f"[{label}]({resolved}{sep}{fragment}{title})"

    rewritten = _MD_LINK.sub(replace, markdown_text) if link_map else markdown_text
    return render_markdown(rewritten)


def _overview_sections(module, link_map: dict[str, str]) -> list[SyllabusSection]:
    sections: list[SyllabusSection] = []
    for item in _first(module, "overview_sections", default=[]) or []:
        if not isinstance(item, dict):
            continue
        heading = str(item.get("heading") or "").strip()
        if heading.casefold() in _SKIPPED_SECTION_HEADINGS:
            continue
        rendered = _render_overview_markdown(str(item.get("markdown") or ""), link_map)
        if rendered:
            sections.append(SyllabusSection(heading=heading, html=rendered))
    return sections


def module_syllabus(module, lessons, *, lesson_url, read_ids=frozenset()) -> ModuleSyllabus:
    """Gather the module's imported write-up and its lessons into one syllabus."""

    rows = [
        SyllabusLesson(
            lesson=lesson,
            number=index,
            url=lesson_url(lesson),
            description=_first(lesson, "summary", default=""),
            minutes=_minutes(lesson),
            is_read=lesson.pk in read_ids,
        )
        for index, lesson in enumerate(lessons, start=1)
    ]
    by_slug = {row.lesson.slug: row for row in rows}
    link_map = _lesson_link_map(lessons, lesson_url)
    parts: list[SyllabusPart] = []
    placed: set[str] = set()
    for part in _first(module, "overview_parts", "parts", default=[]) or []:
        if not isinstance(part, dict):
            continue
        # The import stores each part's lessons as {"slug", "title", "description"}.
        slugs: list[str] = []
        for item in part.get("lessons") or []:
            slug = item.get("slug") if isinstance(item, dict) else item
            if isinstance(slug, str) and slug in by_slug:
                slugs.append(slug)
        if not slugs:
            continue
        placed.update(slugs)
        parts.append(
            SyllabusPart(
                title=part.get("title") or part.get("heading") or "",
                summary=part.get("summary") or part.get("intro_markdown") or "",
                lessons=[by_slug[slug] for slug in slugs],
            )
        )
    # Lessons the write-up does not group still belong in the list, so the
    # parts stand only when they cover every lesson; otherwise one plain list.
    if not parts or len(placed) != len(rows):
        parts = [SyllabusPart(title="", summary="", lessons=rows)] if rows else []
    known = [row.minutes for row in rows if row.minutes]
    intro_md = _first(module, "overview_intro_markdown", default="")
    return ModuleSyllabus(
        intro=_first(module, "intro", "build_summary", "description", default=""),
        intro_html=_render_overview_markdown(intro_md, link_map),
        outcomes=[str(item) for item in (_first(module, "outcomes", default=[]) or [])],
        sections=_overview_sections(module, link_map),
        parts=parts,
        recordings=_links(_first(module, "workshop_recordings", "recordings")),
        further=_links(_first(module, "further_reading", "optional_links")),
        code_url=_first(module, "code_url", default=""),
        total_minutes=sum(known) if rows and len(known) == len(rows) else None,
    )
