"""One rule for a shared module's number and its display title.

A course repository names its module folders with the number the course
itself uses everywhere else -- ``08-deep-learning`` is "Module 8" in the
homework ("Homework 8"), the FAQ and the videos.  A course can skip a number
(ML Zoomcamp has no module 7 folder: week 7 is the midterm project), so
counting the published modules in order (the old rail rule) called
``08-deep-learning`` module 7 while every other surface called it 8.  The
slug prefix is the course's own number, so every surface reads it from there;
only a slug without a numeric prefix falls back to its place in the list.

Module titles arrive two ways: ML Zoomcamp's "Introduction to Machine
Learning" and MLOps Zoomcamp's "Module 1: Introduction".  The number is
drawn by the page chrome (the rail disc, the module page eyebrow), so the
display title drops a "Module N:" prefix and every course reads the same.
The stored title is untouched.
"""

from __future__ import annotations

import re

_SLUG_NUMBER = re.compile(r"^(\d{1,3})(?:-|$)")
_MODULE_TITLE_PREFIX = re.compile(r"^\s*module\s+\d+\s*[:.\-–—]\s*", re.IGNORECASE)


def module_number(slug: str | None, fallback: int | None = None) -> int | None:
    """The module's number from its slug prefix (``08-deep-learning`` -> 8).

    ``fallback`` (usually the module's 1-based place in the curriculum) is
    returned when the slug carries no numeric prefix.
    """

    match = _SLUG_NUMBER.match(slug or "")
    if match:
        return int(match.group(1))
    return fallback


def module_display_title(title: str | None) -> str:
    """The module title without a leading "Module N:" the chrome already says."""

    original = str(title or "")
    stripped = _MODULE_TITLE_PREFIX.sub("", original, count=1).strip()
    return stripped or original
