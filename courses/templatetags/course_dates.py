"""The course pages' one date style and count style, as template filters.

``{{ cohort.start_date|course_date }}`` -> "Mon 18 Jan 2027" (the same
``courses.course_state.course_date`` the views use for hero lines and labels);
``{{ count|intcomma }}`` -> "19,670".
"""

from __future__ import annotations

from django import template

from courses.course_state import course_date as _course_date

register = template.Library()


@register.filter
def course_date(value) -> str:
    return _course_date(value) if value else ""


@register.filter
def intcomma(value) -> str:
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "" if value is None else str(value)
