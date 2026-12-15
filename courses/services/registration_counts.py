"""The public course registration count: a plain, current-state aggregate.

Two counts live here. :func:`public_course_registration_count` is scoped to
one cohort -- whichever edition a campaign currently promotes.
:func:`public_family_registration_count` is scoped to a whole family instead:
every visible cohort's native rows for that campaign, summed, regardless of
which edition (if any) the campaign currently promotes. The baseline fields
below describe the single-cohort count; the family count applies the same
baseline rule per cohort, not just to whichever one is current.

There is no versioned history here.  A campaign that needed a legacy backfill
(registrations that happened before this database had ``CourseRegistration``
rows for it, e.g. imported once from CMP) records that fact as plain fields
on :class:`~courses.models.cohort.RegistrationCampaign`:

* ``registration_baseline_cohort`` -- which cohort the baseline below was
  recorded for.  A campaign can rotate ``current_course`` to a new edition
  (CMP repoints it, or a finished cohort's page keeps registering through
  the same campaign for whatever runs next); a baseline recorded for a
  previous edition never carries onto a new one, so it only applies while
  this still names the campaign's current cohort.
* ``registration_baseline_count`` -- the fixed historical figure, recorded
  once.  Zero when there is nothing to backfill.
* ``registration_native_start_at`` -- the instant at which native
  ``CourseRegistration`` rows became the complete record.  Rows before that
  instant would double-count the baseline, so they are excluded; unset when
  there is no baseline to protect against.

The public count is always ``baseline + count(native rows for the campaign's
current cohort)``, computed live.  Nothing here tracks who changed a baseline,
when, or why -- that is out of scope for a number this simple.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from django.db import connection
from django.db.models import Count, Q, Value

from core.request_cache import memoized
from core.ttl_cache import MonotonicTTLCache
from courses.models import Course, CourseRegistration, RegistrationCampaign

_COUNT_TTL_SECONDS = 60.0
_REG_COUNT_CACHE: MonotonicTTLCache[tuple[object, ...], object] = MonotonicTTLCache(
    ttl_seconds=_COUNT_TTL_SECONDS,
    invalidated_by_labels=frozenset(
        {
            "courses.courseregistration",
            "courses.registrationcampaign",
            "courses.cohort",
            "courses.course",
        }
    ),
)


def _savepoint_scope() -> tuple[str, ...]:
    savepoints = getattr(connection, "savepoint_ids", None)
    return tuple(savepoints) if savepoints else ()


@dataclass(frozen=True, slots=True)
class PublicCourseRegistrationCount:
    count: int


def _visible_cohort_ids(family: Course, visible_cohort_ids: Iterable[int] | None) -> set[int]:
    if visible_cohort_ids is not None:
        return set(visible_cohort_ids)
    prefetched = getattr(family, "_prefetched_objects_cache", None) or {}
    if "cohorts" in prefetched:
        return {cohort.id for cohort in prefetched["cohorts"] if cohort.visible}
    return set(family.cohorts.filter(visible=True).values_list("id", flat=True))


def public_course_registration_count(
    campaign: RegistrationCampaign,
) -> PublicCourseRegistrationCount | None:
    """The registration total for whichever cohort this campaign currently promotes.

    Returns ``None`` when the campaign has no current cohort -- there is
    nothing to count once a campaign stops promoting a specific edition.
    """

    cohort_id = campaign.current_course_id
    if cohort_id is None:
        return None

    def _compute() -> PublicCourseRegistrationCount:
        baseline_count = 0
        native_start_at = None
        if campaign.registration_baseline_cohort_id == cohort_id:
            baseline_count = campaign.registration_baseline_count
            native_start_at = campaign.registration_native_start_at
        native_rows = CourseRegistration.objects.filter(campaign=campaign, course_id=cohort_id)
        if native_start_at is not None:
            native_rows = native_rows.filter(created_at__gte=native_start_at)
        return PublicCourseRegistrationCount(count=baseline_count + native_rows.count())

    memo_key = f"courses.reg_count.current:{campaign.pk}:{cohort_id}"
    ttl_key = ("current", campaign.pk, cohort_id, _savepoint_scope())
    result = memoized(memo_key, lambda: _REG_COUNT_CACHE.get_or_compute(ttl_key, _compute))
    return result  # type: ignore[return-value]


def public_family_registration_count(
    campaign: RegistrationCampaign | None,
    family: Course,
    *,
    visible_cohort_ids: Iterable[int] | None = None,
) -> PublicCourseRegistrationCount | None:
    """Return the attributable public registration count for one course family.

    Family-wide, always: every visible cohort in this family that carries
    ``CourseRegistration`` rows is summed across all campaigns (active and
    historical), whether or not an active campaign is currently promoting one
    of them. Only rows explicitly tied to a visible cohort in this family
    count; null-course rows, hidden cohorts, and other families never do. A
    cohort-bound baseline on ``campaign`` remains attributable to that visible
    family cohort, and its cutover suppresses only pre-cutover rows for that
    same campaign and cohort.
    """

    cohort_ids = _visible_cohort_ids(family, visible_cohort_ids)
    campaign_pk = campaign.pk if campaign is not None else None

    def _compute() -> PublicCourseRegistrationCount | None:
        if not cohort_ids:
            return None
        native_rows = CourseRegistration.objects.filter(
            course_id__in=cohort_ids,
        )
        baseline = 0
        if campaign is not None:
            baseline_cohort_id = campaign.registration_baseline_cohort_id
            if baseline_cohort_id in cohort_ids:
                baseline = campaign.registration_baseline_count
                if campaign.registration_native_start_at is not None:
                    native_rows = native_rows.exclude(
                        campaign=campaign,
                        course_id=baseline_cohort_id,
                        created_at__lt=campaign.registration_native_start_at,
                    )
        native_count = native_rows.count()
        if not baseline and not native_count:
            return None
        return PublicCourseRegistrationCount(count=baseline + native_count)

    memo_key = f"courses.reg_count.family:{campaign_pk}:{family.pk}"
    ttl_key = ("family", campaign_pk, family.pk, _savepoint_scope())
    result = memoized(memo_key, lambda: _REG_COUNT_CACHE.get_or_compute(ttl_key, _compute))
    return result  # type: ignore[return-value]


def _bucket_counts(
    branches: list[tuple[Q, str]],
) -> dict[str, int]:
    """Count rows per independently indexable branch in one round trip.

    Each branch is a plain ``filter()`` so the database can use the matching
    index directly; branches are combined with ``union(all)`` and every row is
    tagged with a constant bucket label, so the aggregation groups by that
    constant alone and can be satisfied from the indexes without a sort.
    """

    if not branches:
        return {}
    qs = [
        CourseRegistration.objects.filter(branch_q)
        .order_by()
        .annotate(bucket=Value(label))
        .values("bucket")
        .annotate(total=Count("*"))
        .values_list("bucket", "total")
        for branch_q, label in branches
    ]
    return dict(qs[0].union(*qs[1:], all=True))


def public_course_and_family_registration_counts(
    campaign: RegistrationCampaign | None,
    family: Course,
    *,
    visible_cohort_ids: Iterable[int] | None = None,
) -> tuple[PublicCourseRegistrationCount | None, PublicCourseRegistrationCount | None]:
    """Compute both current-cohort and family-wide registration counts in 1 query."""

    cohort_ids = _visible_cohort_ids(family, visible_cohort_ids)
    campaign_pk = campaign.pk if campaign is not None else None
    current_id = campaign.current_course_id if campaign is not None else None
    memo_key = f"courses.reg_count.both:{campaign_pk}:{family.pk}:{current_id}"
    ttl_key = ("both", campaign_pk, family.pk, current_id, _savepoint_scope())

    def _compute() -> tuple[
        PublicCourseRegistrationCount | None, PublicCourseRegistrationCount | None
    ]:
        baseline_cohort_id = (
            campaign.registration_baseline_cohort_id if campaign is not None else None
        )
        native_start_at = campaign.registration_native_start_at if campaign is not None else None

        current_baseline = (
            campaign.registration_baseline_count
            if campaign is not None and current_id is not None and baseline_cohort_id == current_id
            else 0
        )
        family_baseline = (
            campaign.registration_baseline_count
            if campaign is not None and baseline_cohort_id in cohort_ids
            else 0
        )

        branches: list[tuple[Q, str]] = []
        if current_id is not None:
            current_q = Q(campaign=campaign, course_id=current_id)
            if baseline_cohort_id == current_id and native_start_at is not None:
                current_q &= Q(created_at__gte=native_start_at)
            branches.append((current_q, "current"))

        if cohort_ids:
            branches.append((Q(course_id__in=cohort_ids), "family"))
            if (
                campaign is not None
                and baseline_cohort_id in cohort_ids
                and native_start_at is not None
            ):
                branches.append(
                    (
                        Q(
                            campaign=campaign,
                            course_id=baseline_cohort_id,
                            created_at__lt=native_start_at,
                        ),
                        "excluded",
                    )
                )

        buckets = _bucket_counts(branches)

        current_res = (
            PublicCourseRegistrationCount(count=current_baseline + buckets.get("current", 0))
            if current_id is not None
            else None
        )
        family_total = family_baseline + buckets.get("family", 0) - buckets.get("excluded", 0)
        family_res = PublicCourseRegistrationCount(count=family_total) if family_total else None
        return (current_res, family_res)

    current_res, family_res = memoized(  # type: ignore[misc]
        memo_key,
        lambda: _REG_COUNT_CACHE.get_or_compute(ttl_key, _compute),
    )
    # Prime the single-count request memo so ``registration_panel_context``
    # reuses this exact answer without a second query.
    if campaign is not None and current_id is not None:
        memoized(f"courses.reg_count.current:{campaign.pk}:{current_id}", lambda: current_res)
    return (current_res, family_res)
