"""Admin read of course registration totals, grouped by cohort.

``CourseRegistration.course`` is the cohort FK; a null cohort is a "next
cohort" registration taken while the campaign promoted no cohort.  Per cohort
the response carries the raw native row counts (all rows, email-confirmed
true/false, per-status pending/approved/rejected) plus ``unique_emails``
(``COUNT(DISTINCT email_normalized)`` -- one person registered in two
cohorts counts once per cohort but once globally) plus the campaign baseline
rule from :mod:`courses.services.registration_counts`: each campaign's
``registration_baseline_count`` recorded for its
``registration_baseline_cohort`` is added, while native rows of that same
campaign and cohort created before ``registration_native_start_at`` are
excluded (they would double-count the baseline).  Baselines are fixed
historical figures with no row-level emails, so they never enter the
``unique_emails`` counts.

Output is aggregate counts only -- never emails or learner identities.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from django.db.models import Count, Q

from courses.models.cohort import (
    Cohort,
    Course,
    CourseRegistration,
    RegistrationCampaign,
)


class CourseRegistrationTotalsError(Exception):
    """Domain error mapped to HTTP status codes by management_api."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


_PENDING = CourseRegistration.Status.PENDING
_APPROVED = CourseRegistration.Status.APPROVED
_REJECTED = CourseRegistration.Status.REJECTED


def _cohort_universe(family: Course | None) -> dict[int, dict[str, Any]]:
    """Cohorts in scope, keyed by id, with the family facts the CLI shows."""
    if family is not None:
        cohorts = family.cohorts.all().order_by("slug")
    else:
        baseline_ids = set(
            RegistrationCampaign.objects.filter(
                registration_baseline_cohort_id__isnull=False,
                registration_baseline_count__gt=0,
            ).values_list("registration_baseline_cohort_id", flat=True)
        )
        row_ids = set(
            CourseRegistration.objects.filter(course_id__isnull=False)
            .order_by()
            .values_list("course_id", flat=True)
            .distinct()
        )
        cohorts = Cohort.objects.filter(pk__in=sorted(row_ids | baseline_ids)).order_by("slug")
    universe: dict[int, dict[str, Any]] = {}
    for cohort in cohorts.select_related("course"):
        universe[cohort.pk] = {
            "cohort_id": cohort.pk,
            "cohort_slug": cohort.slug,
            "cohort_title": cohort.title,
            "family_slug": cohort.course.slug,
            "family_title": cohort.course.title,
            "visible": bool(cohort.visible),
            "finished": bool(cohort.finished),
        }
    return universe


def _row_stats(queryset: Any) -> dict[Any, dict[str, int]]:
    """Raw native row counts per course_id (None key is the null cohort)."""
    stats: dict[Any, dict[str, int]] = {}
    for row in (
        queryset.order_by()
        .values("course_id")
        .annotate(
            total=Count("id"),
            people=Count("email_normalized", distinct=True),
            confirmed=Count("id", filter=Q(email_confirmed=True)),
            unconfirmed=Count("id", filter=Q(email_confirmed=False)),
            pending=Count("id", filter=Q(status=_PENDING)),
            approved=Count("id", filter=Q(status=_APPROVED)),
            rejected=Count("id", filter=Q(status=_REJECTED)),
        )
    ):
        stats[row["course_id"]] = {
            "rows": int(row["total"] or 0),
            "people": int(row["people"] or 0),
            "confirmed": int(row["confirmed"] or 0),
            "unconfirmed": int(row["unconfirmed"] or 0),
            "pending": int(row["pending"] or 0),
            "approved": int(row["approved"] or 0),
            "rejected": int(row["rejected"] or 0),
        }
    return stats


def _source_counts(queryset: Any) -> dict[int | None, Counter[str]]:
    counts: dict[int | None, Counter[str]] = defaultdict(Counter)
    for row in queryset.order_by().values("course_id", "heard_from").annotate(rows=Count("id")):
        counts[row["course_id"]][row["heard_from"]] = row["rows"]
    return counts


def _source_breakdown(counts: Counter[str]) -> list[dict[str, Any]]:
    return [
        {"source": source, "label": label, "rows": counts[source]}
        for source, label in (*CourseRegistration.HeardFrom.choices, ("", "Unanswered"))
    ]


def _family_stats(queryset: Any) -> list[dict[str, Any]]:
    """Rows and distinct emails per course family (null-cohort rows excluded)."""
    families: list[dict[str, Any]] = []
    for row in (
        queryset.filter(course_id__isnull=False)
        .order_by()
        .values("course__course__slug", "course__course__title")
        .annotate(
            total=Count("id"),
            people=Count("email_normalized", distinct=True),
        )
    ):
        families.append(
            {
                "family_slug": row["course__course__slug"],
                "family_title": row["course__course__title"],
                "rows": int(row["total"] or 0),
                "unique_emails": int(row["people"] or 0),
            }
        )
    families.sort(key=lambda item: (-item["rows"], item["family_slug"]))
    return families


def _baseline_adjustments(
    cohort_ids: set[int],
) -> tuple[dict[int, int], dict[int, int]]:
    """``(baselines, excluded)`` per cohort id.

    ``baselines`` sums every campaign's ``registration_baseline_count`` recorded
    for that cohort; ``excluded`` counts the native rows of that same campaign
    and cohort created before ``registration_native_start_at`` (they are part
    of the baseline already).  Mirrors
    :func:`courses.services.registration_counts.public_family_registration_count`.
    """
    baselines: dict[int, int] = {}
    excluded: dict[int, int] = {}
    campaigns = RegistrationCampaign.objects.filter(
        registration_baseline_cohort_id__in=cohort_ids,
        registration_baseline_count__gt=0,
    )
    for campaign in campaigns:
        cohort_id = campaign.registration_baseline_cohort_id
        if cohort_id is None:
            continue
        baselines[cohort_id] = baselines.get(cohort_id, 0) + campaign.registration_baseline_count
        if campaign.registration_native_start_at is not None:
            count = CourseRegistration.objects.filter(
                campaign=campaign,
                course_id=cohort_id,
                created_at__lt=campaign.registration_native_start_at,
            ).count()
            if count:
                excluded[cohort_id] = excluded.get(cohort_id, 0) + count
    return baselines, excluded


def course_registration_totals(
    payload: dict[str, Any] | None = None, *, context: Any | None = None
) -> dict[str, Any]:
    """Group ``CourseRegistration`` rows by cohort, with baselines and grand totals."""
    del context
    params = dict(payload or {})
    family_slug = str(params.get("family") or "").strip()
    family: Course | None = None
    if family_slug:
        family = Course.objects.filter(slug=family_slug).first()
        if family is None:
            raise CourseRegistrationTotalsError(
                404, "unknown_course_family", "Course family was not found."
            )

    universe = _cohort_universe(family)
    rows_qs = CourseRegistration.objects.all()
    if family is not None:
        rows_qs = rows_qs.filter(course__course=family)
    stats = _row_stats(rows_qs)
    source_counts = _source_counts(rows_qs)
    total_sources: Counter[str] = Counter()
    for counts in source_counts.values():
        total_sources.update(counts)
    families = _family_stats(rows_qs)
    baselines, excluded = _baseline_adjustments(set(universe))
    distinct = rows_qs.aggregate(people=Count("email_normalized", distinct=True))
    linked_distinct = rows_qs.filter(course_id__isnull=False).aggregate(
        people=Count("email_normalized", distinct=True)
    )

    cohorts: list[dict[str, Any]] = []
    for cohort_id, info in universe.items():
        stat = stats.get(
            cohort_id,
            {
                "rows": 0,
                "people": 0,
                "confirmed": 0,
                "unconfirmed": 0,
                "pending": 0,
                "approved": 0,
                "rejected": 0,
            },
        )
        baseline = baselines.get(cohort_id, 0)
        cut = excluded.get(cohort_id, 0)
        cohorts.append(
            {
                **info,
                "rows": stat["rows"],
                "by_source": _source_breakdown(source_counts.get(cohort_id, Counter())),
                "unique_emails": stat["people"],
                "email_confirmed": {"true": stat["confirmed"], "false": stat["unconfirmed"]},
                "status": {
                    "pending": stat["pending"],
                    "approved": stat["approved"],
                    "rejected": stat["rejected"],
                },
                "baseline_count": baseline,
                "excluded_pre_cutover_rows": cut,
                "site_total": stat["rows"] - cut + baseline,
            }
        )
    cohorts.sort(key=lambda item: (-item["site_total"], item["cohort_slug"]))

    null_stat = stats.get(
        None,
        {
            "rows": 0,
            "people": 0,
            "confirmed": 0,
            "unconfirmed": 0,
            "pending": 0,
            "approved": 0,
            "rejected": 0,
        },
    )
    null_row: dict[str, Any] | None = None
    if family is None and null_stat["rows"]:
        null_row = {
            "cohort_id": None,
            "cohort_slug": None,
            "cohort_title": "Next cohort",
            "family_slug": None,
            "family_title": None,
            "visible": None,
            "finished": None,
            "rows": null_stat["rows"],
            "by_source": _source_breakdown(source_counts.get(None, Counter())),
            "unique_emails": null_stat["people"],
            "email_confirmed": {"true": null_stat["confirmed"], "false": null_stat["unconfirmed"]},
            "status": {
                "pending": null_stat["pending"],
                "approved": null_stat["approved"],
                "rejected": null_stat["rejected"],
            },
            "baseline_count": 0,
            "excluded_pre_cutover_rows": 0,
            "site_total": null_stat["rows"],
        }

    def _sum(items: list[dict[str, Any]], field: str) -> int:
        return sum(int(item[field]) for item in items)

    counted = cohorts
    with_null = [*cohorts, null_row] if null_row is not None else cohorts
    status_total = {
        name: sum(int(item["status"][name]) for item in with_null)
        for name in ("pending", "approved", "rejected")
    }
    confirmed_total = {
        name: sum(int(item["email_confirmed"][name]) for item in with_null)
        for name in ("true", "false")
    }
    rows_total = _sum(with_null, "rows")
    site_total = _sum(with_null, "site_total")
    totals = {
        "rows": rows_total,
        "by_source": _source_breakdown(total_sources),
        "unique_emails": int(distinct["people"] or 0),
        "email_confirmed": confirmed_total,
        "status": status_total,
        "baseline_count": _sum(counted, "baseline_count"),
        "excluded_pre_cutover_rows": _sum(counted, "excluded_pre_cutover_rows"),
        "site_total": site_total,
        "rows_excluding_null_cohort": _sum(counted, "rows"),
        "unique_emails_excluding_null_cohort": int(linked_distinct["people"] or 0),
        "site_total_excluding_null_cohort": _sum(counted, "site_total"),
    }
    return {
        "family": family.slug if family is not None else None,
        "cohorts": [*counted, null_row] if null_row is not None else counted,
        "families": families,
        "null_cohort": null_row,
        "totals": totals,
    }
