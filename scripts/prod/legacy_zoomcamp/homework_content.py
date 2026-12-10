"""Real module titles and homework write-ups from a local course-repo checkout.

The graded exports only give us Google-Form-style question labels (already
used as ``Question.text`` -- see ``scoring_import.py``). The actual module
title and homework write-up live in the corresponding
``DataTalksClub/<course>-zoomcamp`` repository, under ``cohorts/<year>/``.
When a local checkout is present (e.g. ``~/git/data-engineering-zoomcamp``),
this module matches each imported homework to its real week/module folder --
by leading number, not position, since some editions skip a week -- and
returns its real title and homework.md content for ``scoring_import.py`` to
use instead of a generic placeholder. Entirely public course content: no
learner data involved.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .editions import HomeworkSource

BERLIN_TZ = ZoneInfo("Europe/Berlin")

_MONTH_NUMBERS = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "sept": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}

_DAY_MONTH_RE = re.compile(
    r"\b(?P<day>\d{1,2})(?:st|nd|rd|th)?\s+"
    r"(?P<month>january|february|march|april|may|june|july|august|september|october|november|december"
    r"|jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec)\b"
    r"(?:\s+(?P<year>20\d{2}))?",
    re.IGNORECASE,
)
_MONTH_DAY_RE = re.compile(
    r"\b(?P<month>january|february|march|april|may|june|july|august|september|october|november|december"
    r"|jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec)\s+"
    r"(?P<day>\d{1,2})(?:st|nd|rd|th)?\b"
    r"(?:,?\s+(?P<year>20\d{2}))?",
    re.IGNORECASE,
)
_TIME_RE = re.compile(r"\b(?P<hour>\d{1,2}):(?P<minute>\d{2})\b")

COURSE_REPO_DIR_NAME = {
    "de-zoomcamp": "data-engineering-zoomcamp",
    "ml-zoomcamp": "machine-learning-zoomcamp",
    "mlops-zoomcamp": "mlops-zoomcamp",
}

_ACRONYMS = {"sql": "SQL", "gcp": "GCP", "aws": "AWS", "dbt": "dbt", "api": "API"}

_WEEK_FOLDER_RE = re.compile(r"^week_(\d+)(?:_|$)")
_MODULE_FOLDER_RE = re.compile(r"^(\d+)-")
_LEADING_NUMBER_RE = re.compile(r"^0*(\d+)")


@dataclass(frozen=True, slots=True)
class TopicContent:
    title: str
    instructions_markdown: str
    due_date: datetime | None = None


def parse_homework_deadline(
    markdown: str,
    cohort_year: int,
    start_month: int = 1,
) -> datetime | None:
    """Extract a historical homework deadline from ``homework.md`` in UTC.

    Legacy cohort write-ups state deadlines in Berlin time (CET/CEST) using
    either ``DD Month [YYYY]`` or ``Month DD [YYYY]`` plus ``HH:MM``. When
    a write-up omits the year (or repeats the previous cohort's year by
    copy-paste), the year is anchored to ``cohort_year`` — rolling into
    ``cohort_year + 1`` when a late-year cohort (e.g. September start) has
    a January/February deadline.
    """

    if not markdown:
        return None
    lines = [line.strip() for line in markdown.splitlines()]
    candidate_snippets: list[str] = []
    for idx, line in enumerate(lines):
        if "deadline" not in line.lower():
            continue
        window = " ".join(part for part in lines[idx : idx + 3] if part)
        candidate_snippets.append(window)

    for snippet in candidate_snippets:
        cleaned = snippet.replace("*", "")
        date_match = _DAY_MONTH_RE.search(cleaned) or _MONTH_DAY_RE.search(cleaned)
        if date_match is None:
            continue
        day = int(date_match.group("day"))
        month = _MONTH_NUMBERS[date_match.group("month").lower()]
        raw_year = date_match.group("year")
        if raw_year is not None:
            year = int(raw_year)
            # Guard against copy-paste year typos from an earlier cohort
            # (e.g. ml-zoomcamp/2023 hw-10 wrote "4 December 2022").
            if year < cohort_year:
                year = cohort_year
        else:
            year = cohort_year + 1 if (start_month >= 9 and month <= 3) else cohort_year

        time_match = _TIME_RE.search(cleaned)
        hour = int(time_match.group("hour")) if time_match else 23
        minute = int(time_match.group("minute")) if time_match else 59
        try:
            local_dt = datetime(year, month, day, hour, minute, tzinfo=BERLIN_TZ)
        except ValueError:
            continue
        return local_dt.astimezone(UTC)
    return None


def _humanize_tokens(tokens: list[str]) -> str:
    words = []
    for token in tokens:
        if not token:
            continue
        if token == "n":
            words.append("and")
            continue
        words.append(_ACRONYMS.get(token.lower(), token.capitalize()))
    return " ".join(words)


def _de_zoomcamp_folder(name: str) -> tuple[int, str] | None:
    match = _WEEK_FOLDER_RE.match(name)
    if not match:
        return None
    remainder = name[match.end():]
    topic = _humanize_tokens(remainder.split("_")) if remainder else ""
    label = f"Week {match.group(1)}" + (f": {topic}" if topic else "")
    return int(match.group(1)), label


def _module_folder(name: str) -> tuple[int, str] | None:
    match = _MODULE_FOLDER_RE.match(name)
    if not match:
        return None
    remainder = name[match.end():]
    topic = _humanize_tokens(remainder.split("-")) if remainder else ""
    label = f"Module {int(match.group(1))}" + (f": {topic}" if topic else "")
    return int(match.group(1)), label


_FOLDER_PARSER = {
    "de-zoomcamp": _de_zoomcamp_folder,
    "ml-zoomcamp": _module_folder,
    "mlops-zoomcamp": _module_folder,
}


def _homework_markdown(folder: Path) -> str:
    for candidate in (
        folder / "homework.md",
        folder / "homework" / "homework.md",
        folder / "homework" / "README.md",
    ):
        if candidate.is_file():
            try:
                return candidate.read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                return ""
    return ""


def _load_topics_by_number(
    course_repo_dir: Path,
    course_slug: str,
    year: int,
    start_month: int = 1,
) -> dict[int, list[TopicContent]]:
    parser = _FOLDER_PARSER[course_slug]
    cohort_dir = course_repo_dir / "cohorts" / str(year)
    if not cohort_dir.is_dir():
        return {}

    topics_by_number: dict[int, list[TopicContent]] = defaultdict(list)
    for folder in sorted(cohort_dir.iterdir(), key=lambda path: path.name):
        if not folder.is_dir():
            continue
        parsed = parser(folder.name)
        if parsed is None:
            continue
        number, title = parsed
        markdown = _homework_markdown(folder)
        topics_by_number[number].append(
            TopicContent(
                title=title,
                instructions_markdown=markdown,
                due_date=parse_homework_deadline(markdown, year, start_month=start_month),
            )
        )
    return topics_by_number


def _load_workshop_topics(
    course_repo_dir: Path,
    year: int,
    start_month: int = 1,
) -> dict[str, TopicContent]:
    workshops_dir = course_repo_dir / "cohorts" / str(year) / "workshops"
    if not workshops_dir.is_dir():
        return {}
    topics: dict[str, TopicContent] = {}
    for md_path in sorted(workshops_dir.glob("*.md")):
        slug_part = md_path.stem.lower()
        try:
            markdown = md_path.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            continue
        topics[slug_part] = TopicContent(
            title=f"Workshop: {md_path.stem.replace('_', ' ').replace('-', ' ').title()}",
            instructions_markdown=markdown,
            due_date=parse_homework_deadline(markdown, year, start_month=start_month),
        )
    return topics


def _leading_number(slug_part: str) -> int | None:
    match = _LEADING_NUMBER_RE.match(slug_part)
    return int(match.group(1)) if match else None


def match_homeworks_to_topics(
    homeworks: tuple[HomeworkSource, ...],
    topics_by_number: dict[int, list[TopicContent]],
) -> dict[str, TopicContent]:
    """Match each homework to its real topic by leading number, not position.

    Some editions skip a numbered week entirely (e.g. de-zoomcamp-2022 has no
    week 4 folder even though ``hw-04.csv`` exists) and some split one week
    across multiple homeworks (e.g. de-zoomcamp-2023's ``01a``/``01b``).
    Matching by number and only zipping same-number groups keeps a skipped
    week from silently mislabeling the homework after it.
    """

    grouped: dict[int, list[HomeworkSource]] = defaultdict(list)
    for homework in homeworks:
        number = _leading_number(homework.slug_part)
        if number is not None:
            grouped[number].append(homework)

    matches: dict[str, TopicContent] = {}
    for number, group in grouped.items():
        topics = topics_by_number.get(number, [])
        for homework, topic in zip(sorted(group, key=lambda h: h.slug_part), topics, strict=False):
            matches[homework.slug_part] = topic
    return matches


def load_homework_topics(
    course_repos_dir: Path,
    course_slug: str,
    year: int,
    homeworks: tuple[HomeworkSource, ...],
    *,
    start_month: int = 1,
) -> dict[str, TopicContent]:
    """Best-effort: {} if the local course repo checkout isn't present."""

    repo_dir_name = COURSE_REPO_DIR_NAME.get(course_slug)
    if repo_dir_name is None:
        return {}
    course_repo_dir = course_repos_dir / repo_dir_name
    if not course_repo_dir.is_dir():
        return {}
    topics_by_number = _load_topics_by_number(
        course_repo_dir, course_slug, year, start_month=start_month
    )
    matches = match_homeworks_to_topics(homeworks, topics_by_number)
    workshop_topics = _load_workshop_topics(course_repo_dir, year, start_month=start_month)
    for homework in homeworks:
        if homework.slug_part not in matches and homework.slug_part.lower() in workshop_topics:
            matches[homework.slug_part] = workshop_topics[homework.slug_part.lower()]
    return matches


__all__ = [
    "BERLIN_TZ",
    "TopicContent",
    "load_homework_topics",
    "match_homeworks_to_topics",
    "parse_homework_deadline",
]
