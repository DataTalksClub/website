"""Editorial composition for the redesigned public courses index."""

from __future__ import annotations

from datetime import date


def _day_display(value: date, *, with_year: bool) -> str:
    if with_year:
        return f"{value:%b} {value.day}, {value:%Y}"
    return f"{value:%b} {value.day}"


def cohort_dates_display(start: date | None, end: date | None) -> str:
    """Write a run's dates the way the design does, or "" when there are none."""

    if start is None:
        return ""
    if end is None:
        return f"starts {_day_display(start, with_year=True)}"
    same_year = start.year == end.year
    opening = _day_display(start, with_year=not same_year)
    return f"{opening} – {_day_display(end, with_year=True)}"
