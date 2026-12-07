"""Tidy a course's dated schedule into the rows a reader needs (t4315u).

Owner feedback on the course page's "Dates" list: "Напиши названия, убери
ненужное, объедини проект и ревью" -- name the modules, drop what is not
needed, merge the project and its review.  Every schedule row, whether it
comes from a campaign's Markdown copy or from the cohort records, goes
through :func:`tidy_schedule_rows`:

* a bare "Module N" row (maybe with a note such as "(three weeks)", which its
  date range already says) takes the module's title from the course program:
  "Module 1: Make it work";
* "Teaching ends" is dropped: it repeats the last module's end date;
* a project submission row and the peer-review row of the same attempt
  become one row: "Capstone project, Attempt 1" -- "Submit by Fri 15 Jan
  2027, peer review by Fri 22 Jan 2027".

Labels and values may be already-rendered safe HTML; the text is only ever
re-assembled from those safe parts (``format_html`` escapes anything else).
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterable, Sequence
from typing import Any

from django.utils.html import format_html, strip_tags

_MODULE_ROW = re.compile(r"^\s*module\s+(?P<number>\d+)\s*(?:\([^)]*\))?\s*$", re.IGNORECASE)
_PROGRAM_MODULE = re.compile(
    r"^\s*module\s+(?P<number>\d+)\s*[-–—:.]\s*(?P<title>.+?)\s*\.?\s*$", re.IGNORECASE
)
_TEACHING_ENDS = re.compile(r"^\s*teaching\s+ends\b", re.IGNORECASE)
_ATTEMPT = re.compile(r"[,(]?\s*\battempt\s+(?P<number>\d+)\s*\)?", re.IGNORECASE)
_REVIEW = re.compile(r"\breview\b", re.IGNORECASE)
_SUBMISSION_WORDS = re.compile(r"\s*\b(?:submission|deadline)\b\s*", re.IGNORECASE)
_PROJECT_WORDS = re.compile(r"\b(?:project|capstone|submission)\b", re.IGNORECASE)
_NOT_A_MODULE = re.compile(r"\b(?:project|capstone|optional)\b", re.IGNORECASE)


def _text(value: Any) -> str:
    return " ".join(html.unescape(strip_tags(str(value))).split())


def module_titles(program_labels: Sequence[Any]) -> dict[int, str]:
    """Module number -> title, read from the course program's step titles.

    A program step reads "Module 2 - Make it intelligent." or just the title
    ("Workflow Orchestration").  Numbered steps give their own number; when no
    step is numbered, the steps that are not a project are numbered in order.
    """

    texts = [_text(label) for label in program_labels]
    numbered = {
        int(match["number"]): match["title"]
        for text in texts
        if (match := _PROGRAM_MODULE.match(text))
    }
    if numbered:
        return numbered
    modules = [text for text in texts if text and not _NOT_A_MODULE.search(text)]
    return {index: title for index, title in enumerate(modules, start=1)}


def _attempt(label: str) -> int | None:
    match = _ATTEMPT.search(label)
    return int(match["number"]) if match else None


def _is_review(label: str) -> bool:
    return bool(_REVIEW.search(label))


def _is_submission(label: str) -> bool:
    return not _is_review(label) and bool(_PROJECT_WORDS.search(label))


def _project_name(label: str) -> str:
    """ "Capstone submission, Attempt 1" -> "Capstone project"."""

    name = _ATTEMPT.sub("", label)
    name = _SUBMISSION_WORDS.sub(" ", name)
    name = " ".join(name.strip(" ,:-–—").split())
    if not re.search(r"\bproject\b", name, re.IGNORECASE):
        name = f"{name} project" if name else "Project"
    return name


def merged_project_value(submit: Any, review: Any) -> str:
    """ "Submit by <date>, peer review by <date>", each clause kept unbroken.

    On a phone the value wraps between the two clauses, never inside a date.
    """

    return format_html(
        '<span class="schedule-clause">Submit by {}</span>, '
        '<span class="schedule-clause">peer review by {}</span>',
        submit,
        review,
    )


def tidy_schedule_rows(
    rows: Iterable[tuple[Any, Any]],
    *,
    program_labels: Sequence[Any] = (),
) -> list[tuple[Any, Any]]:
    """The schedule's (label, value) rows, named, trimmed and merged."""

    titles = module_titles(program_labels)
    rows = [(label, value) for label, value in rows if not _TEACHING_ENDS.match(_text(label))]

    # Each attempt's peer review, keyed by attempt number, when exactly one
    # submission row of that attempt exists to carry it.
    submissions: dict[int, list[int]] = {}
    reviews: dict[int, list[int]] = {}
    for index, (label, _value) in enumerate(rows):
        text = _text(label)
        attempt = _attempt(text)
        if attempt is None:
            continue
        if _is_review(text):
            reviews.setdefault(attempt, []).append(index)
        elif _is_submission(text):
            submissions.setdefault(attempt, []).append(index)
    merges = {
        submissions[attempt][0]: reviews[attempt][0]
        for attempt in submissions
        if len(submissions[attempt]) == 1 and len(reviews.get(attempt, ())) == 1
    }
    merged_reviews = set(merges.values())

    tidy: list[tuple[Any, Any]] = []
    for index, (label, value) in enumerate(rows):
        if index in merged_reviews:
            continue
        text = _text(label)
        if index in merges:
            attempt = _attempt(text)
            tidy.append(
                (
                    format_html("{}, Attempt {}", _project_name(text), attempt),
                    merged_project_value(value, rows[merges[index]][1]),
                )
            )
            continue
        module = _MODULE_ROW.match(text)
        if module and (title := titles.get(int(module["number"]))):
            tidy.append((format_html("Module {}: {}", module["number"], title), value))
            continue
        tidy.append((label, value))
    return tidy
