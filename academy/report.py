"""Admin read of the Academy's page-view counters and signup counts (for DataOps).

Aggregates only: the day's page-view counts per page and campaign
(``academy.pageviews``) and the signup requests counted per day, kind, program,
confirmation state and test flag.  Never an address, name, answer or token.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from django.db.models import Count
from django.db.models.functions import TruncDate

from .models import AcademyPageview, AcademySignup


class AcademyReportError(Exception):
    """Domain error mapped to HTTP status codes by management_api."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


def _day(params: dict[str, Any], key: str) -> dt.date | None:
    raw = str(params.get(key) or "").strip()
    if not raw:
        return None
    try:
        return dt.date.fromisoformat(raw)
    except ValueError as exc:
        raise AcademyReportError(400, "invalid_date", f"{key} must be YYYY-MM-DD.") from exc


def academy_report(
    payload: dict[str, Any] | None = None, *, context: Any | None = None
) -> dict[str, Any]:
    """Page-view rows and signup counts, optionally within ``from``/``to`` (UTC days)."""
    del context
    params = dict(payload or {})
    start, end = _day(params, "from"), _day(params, "to")

    views = AcademyPageview.objects.all()
    signups = AcademySignup.objects.annotate(day=TruncDate("created_at"))
    if start:
        views, signups = views.filter(day__gte=start), signups.filter(day__gte=start)
    if end:
        views, signups = views.filter(day__lte=end), signups.filter(day__lte=end)

    pageviews = [
        {
            "date": row.day.isoformat(),
            "page": row.page,
            "utm_source": row.utm_source,
            "utm_medium": row.utm_medium,
            "utm_campaign": row.utm_campaign,
            "utm_content": row.utm_content,
            "count": row.count,
        }
        for row in views.order_by(
            "-day", "page", "utm_source", "utm_medium", "utm_campaign", "utm_content"
        )
    ]
    grouped = (
        signups.order_by()
        .values("day", "kind", "program", "is_test", "origin")
        .annotate(total=Count("id"), confirmed=Count("confirmed_at"))
        .order_by("-day", "kind", "program", "origin")
    )
    signup_rows = [
        {
            "date": row["day"].isoformat(),
            "kind": row["kind"],
            "program": row["program"],
            "origin": row["origin"],
            "is_test": bool(row["is_test"]),
            "signups": int(row["total"]),
            "confirmed": int(row["confirmed"]),
        }
        for row in grouped
    ]
    return {"pageviews": pageviews, "signups": signup_rows}
