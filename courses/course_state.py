"""The one state a course family is in today, derived from its cohorts' dates.

Every public surface that talks about "when can I take this course" reads this
one decision -- the family hero and its actions, the "How the course works"
cards, the registration section's heading, a cohort page's closing panel, the
``/courses`` catalogue card, and the family ``<title>`` / ``<h1>`` -- so they can
never disagree (owner-approved design, 2026-12-09):

``LIVE_RUNNING``
    A live cohort has started and still has a graded item open (a homework,
    project submission or peer-review deadline today or later).  Late joining
    is allowed.  Once the cohort's last deadline passes it is over, whatever
    its ``finished`` flag or end date say.
``UPCOMING_ANNOUNCED``
    A live cohort with a start date ahead of today is published.
``BETWEEN``
    The family runs live cohorts, the last one is over and none is announced.
``SELF_PACED_ONLY``
    No live cohort is planned: the family's newest edition is its self-paced
    one (MLOps Zoomcamp), or it never ran a live cohort.

Nothing here reads a request or a user; the per-reader states (registered,
enrolled, an application under review) stay with
``courses.views.family_primary_action``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from django.db.models import Max
from django.utils import timezone

LIVE_RUNNING = "live_running"
UPCOMING_ANNOUNCED = "upcoming_announced"
BETWEEN = "between"
SELF_PACED_ONLY = "self_paced_only"

#: The states in which a live cohort is running or announced: the only ones
#: whose family ``<title>`` may name a cohort year.
DATED_STATES = frozenset({LIVE_RUNNING, UPCOMING_ANNOUNCED})

_LIVE = "live"
_SELF_PACED = "self_paced"


def course_date(value: date | datetime | None) -> str:
    """The one date style of the course pages: "Mon 18 Jan 2027"."""

    if value is None:
        return ""
    if isinstance(value, datetime):
        value = timezone.localdate(value) if timezone.is_aware(value) else value.date()
    return value.strftime("%a %-d %b %Y")


def _as_date(value: date | datetime | None) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return timezone.localdate(value) if timezone.is_aware(value) else value.date()
    return value


def span_weeks(start: date | None, end: date | None) -> int | None:
    """How many whole weeks a cohort runs from ``start`` to ``end``.

    ``None`` unless both dates are on record and the end is after the start.
    The running hero's "Week N of M" (``_week_of``) and a family recorded with
    ``catalog_duration_from_cohort_dates`` (``Course.duration_weeks``) both
    take their total from here, so they never disagree.
    """

    if start is None or end is None or end <= start:
        return None
    return max(1, round((end - start).days / 7))


def cohort_last_deadlines(cohort_ids: Iterable[int]) -> dict[int, date | None]:
    """The last graded deadline of each cohort, in one query.

    A graded item is a homework due date, a project submission deadline or a
    project peer-review deadline.  A homework still titled "[DRAFT]" is a
    placeholder, not a published deadline.  A cohort with no graded item is
    absent from the result.
    """

    from courses.models.homework import Homework
    from courses.models.project import Project

    ids = sorted({int(cohort_id) for cohort_id in cohort_ids})
    if not ids:
        return {}

    def latest(queryset, field: str):
        return (
            queryset.filter(course_id__in=ids)
            .order_by()
            .values_list("course_id")
            .annotate(last=Max(field))
        )

    # One statement over the graded tables only (never the cohort table the
    # page has already read): the three maxima, unioned.
    rows = latest(Homework.objects.exclude(title__icontains="[draft]"), "due_date").union(
        latest(Project.objects.all(), "submission_due_date"),
        latest(Project.objects.all(), "peer_review_due_date"),
        all=True,
    )
    result: dict[int, date | None] = {}
    for cohort_id, value in rows:
        when = _as_date(value)
        if when is None:
            continue
        current = result.get(cohort_id)
        if current is None or when > current:
            result[cohort_id] = when
    return result


def cohort_closing_date(cohort, last_deadline: date | None) -> date | None:
    """When a live cohort is over: its last graded deadline, else its end date."""

    return last_deadline or cohort.end_date


def live_cohort_is_running(cohort, today: date, last_deadline: date | None) -> bool:
    """A live cohort that has started and still has a graded item open today."""

    if cohort.delivery_mode != _LIVE or cohort.finished:
        return False
    if cohort.start_date is None or cohort.start_date > today:
        return False
    closing = cohort_closing_date(cohort, last_deadline)
    if closing is None:
        # Nothing dates its end: a started cohort of this year (or later) is
        # taken at its word ("not finished"); one of a past year is over.
        return cohort.year >= today.year
    return closing >= today


def cohort_runs_today(cohort) -> bool:
    """Whether ``cohort`` is a live cohort running today.

    The one question the cohort-free module, lesson and homework pages ask:
    while a cohort runs they carry its deadlines and the learner's status; at
    any other time they are the self-paced page, content only.  Public (a
    cohort's dates and deadlines), so the last deadline is read from the
    shared cache, once a day per cohort.
    """

    if cohort is None or cohort.delivery_mode != _LIVE or cohort.finished:
        return False
    today = timezone.localdate()
    # Not started: nothing to read.
    if cohort.start_date is None or cohort.start_date > today:
        return False
    from core.request_cache import current_memo
    from core.shared_public_cache import shared_public_value

    cohort_id = cohort.pk
    memo = current_memo()
    memo_key = ("courses.cohort_runs_today", cohort_id, today)
    if memo is not None and memo_key in memo:
        return bool(memo[memo_key])
    last_deadline = shared_public_value(
        "cohort-last-deadline",
        lambda: cohort_last_deadlines([cohort_id]).get(cohort_id),
        parts=(cohort_id,),
        bucket=today.isoformat(),
    )
    running = live_cohort_is_running(cohort, today, last_deadline)
    if memo is not None:
        memo[memo_key] = running
    return running


def homework_is_live(cohort, homework) -> bool:
    """Whether a cohort-free page shows ``homework`` as its cohort's live work.

    While the cohort runs, or while this homework is open for submissions
    (a deadline a learner can still meet).  Otherwise the homework is content.
    """

    if homework is not None and getattr(homework, "state", "") == "OP":
        return True
    return cohort_runs_today(cohort)


def live_cohort_is_upcoming(cohort, today: date) -> bool:
    return (
        cohort.delivery_mode == _LIVE
        and not cohort.finished
        and cohort.start_date is not None
        and cohort.start_date > today
    )


def live_cohort_has_ended(cohort, today: date, last_deadline: date | None) -> bool:
    """A live cohort that ran and is over: started, and no longer running."""

    if cohort.delivery_mode != _LIVE:
        return False
    if live_cohort_is_upcoming(cohort, today):
        return False
    if cohort.start_date is None and not cohort.finished:
        return False
    return not live_cohort_is_running(cohort, today, last_deadline)


def _cohort_year(cohort) -> str:
    identifier = str(getattr(cohort, "identifier", "") or "")
    if re.fullmatch(r"\d{4}", identifier):
        return identifier
    return str(cohort.year)


def _recency(cohort) -> tuple:
    return (cohort.year, cohort.start_date or date.min, cohort.id)


@dataclass(frozen=True, slots=True)
class CohortEdition:
    """One past live cohort, for the family page's "Cohort editions" rows."""

    cohort: Any
    ended_on: date | None

    @property
    def year(self) -> str:
        return _cohort_year(self.cohort)

    @property
    def ended_words(self) -> str:
        return f"ended {course_date(self.ended_on)}" if self.ended_on else "ended"


#: Upcoming cohorts starting within this window hide the hero's secondary
#: "Start self-paced now" button so the primary registration CTA stands alone.
UPCOMING_SOON_DAYS = 60


@dataclass(frozen=True, slots=True)
class FamilyCourseState:
    """Where a course family stands today, and the words every surface uses for it.

    ``cohort`` is the running cohort (``LIVE_RUNNING``) or the announced one
    (``UPCOMING_ANNOUNCED``); ``ended_cohort`` is the newest live cohort that is
    over, ``self_paced_cohort`` the family's self-paced edition, if any.
    ``published`` is false for an announced cohort a campaign promotes before
    its edition is published: it is then "the next cohort", never named.
    """

    state: str
    cohort: Any = None
    ended_cohort: Any = None
    ended_on: date | None = None
    self_paced_cohort: Any = None
    week: int | None = None
    total_weeks: int | None = None
    past_editions: tuple[CohortEdition, ...] = ()
    published: bool = True
    starts_soon: bool = False
    # A running cohort whose applications have closed: the page offers the
    # next-cohort waitlist instead of joining this one.
    applications_closed: bool = False
    registration_closed: bool = False

    @property
    def is_running(self) -> bool:
        return self.state == LIVE_RUNNING

    @property
    def is_upcoming(self) -> bool:
        return self.state == UPCOMING_ANNOUNCED

    @property
    def is_between(self) -> bool:
        return self.state == BETWEEN

    @property
    def is_self_paced_only(self) -> bool:
        return self.state == SELF_PACED_ONLY

    @property
    def has_dates(self) -> bool:
        """A running or announced cohort exists: the program can carry its dates."""

        return self.state in DATED_STATES

    @property
    def year(self) -> str:
        if self.cohort is None or not self.published:
            return ""
        return _cohort_year(self.cohort)

    @property
    def ended_year(self) -> str:
        return _cohort_year(self.ended_cohort) if self.ended_cohort is not None else ""

    @property
    def hero_line(self) -> str:
        if self.state == LIVE_RUNNING:
            progress = (
                f" Week {self.week} of {self.total_weeks}."
                if self.week is not None and self.total_weeks
                else ""
            )
            if self.applications_closed:
                return (
                    f"The {self.year} cohort is running.{progress} Applications are closed. "
                    "Join the waitlist for the next cohort."
                )
            if self.registration_closed:
                return f"The {self.year} cohort is running.{progress} Registration is closed."
            return f"The {self.year} cohort is running.{progress} You can still join."
        if self.state == UPCOMING_ANNOUNCED:
            if not self.published:
                return "Registration for the next cohort is open."
            return (
                f"Next cohort starts {course_date(self.cohort.start_date)}. Registration is open."
            )
        if self.state == BETWEEN:
            return (
                "No live cohort right now. Start self-paced today and we'll move you "
                "into the next cohort when it's announced."
            )
        return "This course is self-paced. All materials are open."

    @property
    def primary_label(self) -> str:
        if self.state == LIVE_RUNNING:
            if self.applications_closed:
                return "Join the next-cohort waitlist"
            if self.registration_closed:
                return "Notify me about the next cohort"
            return f"Join the {self.year} cohort"
        if self.state == UPCOMING_ANNOUNCED:
            return (
                f"Register for the {self.year} cohort"
                if self.year
                else ("Register for the next cohort")
            )
        return "Start self-paced"

    @property
    def secondary_label(self) -> str:
        if self.state == LIVE_RUNNING:
            return "Browse the program"
        if self.state == UPCOMING_ANNOUNCED:
            return "" if self.starts_soon else "Start self-paced now"
        if self.state == BETWEEN:
            return "Notify me about the next cohort"
        return ""

    @property
    def catalog_label(self) -> str:
        """The ``/courses`` card's format fact."""

        if self.state == LIVE_RUNNING:
            return "Live cohort running"
        if self.state == UPCOMING_ANNOUNCED:
            if not self.published:
                return "Next cohort registration open"
            return f"Next cohort starts {course_date(self.cohort.start_date)}"
        if self.state == BETWEEN:
            return "Self-paced until the next cohort"
        return "Self-paced"

    @property
    def ended_line(self) -> str:
        """The program's closing row in ``BETWEEN``: "2026 cohort ended Mon 30 Nov 2026"."""

        if self.ended_cohort is None:
            return ""
        when = f" {course_date(self.ended_on)}" if self.ended_on else ""
        return f"{self.ended_year} cohort ended{when}"


def family_course_state(
    cohorts: Iterable,
    today: date,
    *,
    last_deadlines: dict[int, date | None],
    extra_cohort=None,
) -> FamilyCourseState:
    """Decide one family's state from its visible cohorts and their deadlines.

    ``last_deadlines`` is :func:`cohort_last_deadlines` for these cohorts.
    ``extra_cohort`` is a cohort a registration campaign promotes that is not
    among the visible editions (an unpublished upcoming edition); it can only
    announce a start, never make the family running.
    """

    editions = [cohort for cohort in cohorts if cohort is not None]
    if extra_cohort is not None and all(c.pk != extra_cohort.pk for c in editions):
        editions.append(extra_cohort)
    live = [cohort for cohort in editions if cohort.delivery_mode == _LIVE]
    self_paced = max(
        (
            cohort
            for cohort in editions
            if cohort.delivery_mode == _SELF_PACED and not cohort.finished
        ),
        key=_recency,
        default=None,
    )
    ended = sorted(
        (
            cohort
            for cohort in live
            if live_cohort_has_ended(cohort, today, last_deadlines.get(cohort.pk))
        ),
        key=_recency,
        reverse=True,
    )
    past_editions = tuple(
        CohortEdition(
            cohort=cohort,
            ended_on=cohort_closing_date(cohort, last_deadlines.get(cohort.pk)),
        )
        for cohort in ended
    )
    ended_cohort = ended[0] if ended else None
    common: dict[str, Any] = {
        "ended_cohort": ended_cohort,
        "ended_on": past_editions[0].ended_on if past_editions else None,
        "self_paced_cohort": self_paced,
        "past_editions": past_editions,
    }

    running = max(
        (
            cohort
            for cohort in live
            if (extra_cohort is None or cohort.pk != extra_cohort.pk or cohort.visible)
            and live_cohort_is_running(cohort, today, last_deadlines.get(cohort.pk))
        ),
        key=_recency,
        default=None,
    )
    if running is not None:
        week, total = _week_of(running, today, last_deadlines.get(running.pk))
        return FamilyCourseState(
            LIVE_RUNNING, cohort=running, week=week, total_weeks=total, **common
        )
    upcoming = min(
        (cohort for cohort in live if live_cohort_is_upcoming(cohort, today)),
        key=lambda cohort: (cohort.start_date, cohort.id),
        default=None,
    )
    if upcoming is not None:
        return FamilyCourseState(
            UPCOMING_ANNOUNCED,
            cohort=upcoming,
            published=bool(getattr(upcoming, "visible", True)),
            starts_soon=(upcoming.start_date - today).days <= UPCOMING_SOON_DAYS,
            **common,
        )
    newest = max(editions, key=_recency, default=None)
    if not live or (newest is not None and newest.delivery_mode == _SELF_PACED):
        return FamilyCourseState(SELF_PACED_ONLY, **common)
    return FamilyCourseState(BETWEEN, **common)


def _week_of(cohort, today: date, last_deadline: date | None) -> tuple[int | None, int | None]:
    """ "Week N of M" of a running cohort, from its start to its end (or last deadline)."""

    start = cohort.start_date
    total = span_weeks(start, cohort.end_date or last_deadline)
    if total is None:
        return None, None
    week = min(total, (today - start).days // 7 + 1)
    return max(1, week), total


_TITLE_YEAR = re.compile(r"\s(?:19|20)\d{2}\b")
_DATES_PROMISE = "Syllabus, Dates and Registration"


def family_heading(seo_heading: str, title: str) -> str:
    """The family ``<h1>``: never a cohort year ("MLOps Zoomcamp", not "... 2025")."""

    heading = (seo_heading or "").strip() or title
    return _TITLE_YEAR.sub("", heading, count=1).strip() or title


def family_seo_title(seo_title: str, fallback: str, course_state: FamilyCourseState) -> str:
    """The family ``<title>``: the approved SEO pattern, honest about the state.

    The year of the running or announced cohort stays for brand queries
    ("LLM Zoomcamp 2026: Free LLM Engineering Course, ..."); with no live cohort
    running or announced the title names no year, and it promises dates only
    when there are some.
    """

    title = (seo_title or "").strip()
    if not title:
        return fallback
    if course_state.has_dates and course_state.year:
        return _TITLE_YEAR.sub(f" {course_state.year}", title, count=1)
    if course_state.has_dates:
        return _TITLE_YEAR.sub("", title, count=1)
    title = _TITLE_YEAR.sub("", title, count=1)
    if course_state.is_self_paced_only:
        return title.replace(_DATES_PROMISE, "Self-Paced Syllabus and Materials")
    return title.replace(_DATES_PROMISE, "Syllabus and Registration")


def hero_meta_line(
    course_state: FamilyCourseState,
    *,
    duration_weeks: int | None,
    hours_per_week: str = "",
    registered: int | None = None,
    dated: bool = False,
) -> str:
    """The hero's one meta line: "Starts Mon 18 Jan 2027 · 12 weeks · Free · 19,681 registered".

    ``dated`` leads with the state's date ("Starts ...", "Week 13 of 19") for a
    reader who sees a status instead of the state's sentence, which already
    carries it.  The registered count is said only for a running or announced
    cohort, the registration it counts.
    """

    parts: list[str] = []
    cohort = course_state.cohort
    if dated and course_state.is_upcoming and course_state.published and cohort.start_date:
        parts.append(f"Starts {course_date(cohort.start_date)}")
    elif dated and course_state.is_running and course_state.week and course_state.total_weeks:
        parts.append(f"Week {course_state.week} of {course_state.total_weeks}")
    if duration_weeks:
        parts.append(f"{duration_weeks} week{'' if duration_weeks == 1 else 's'}")
    hours = (hours_per_week or "").strip()
    if hours:
        parts.append(f"{hours} h/week")
    parts.append("Free")
    if registered and course_state.has_dates:
        parts.append(f"{registered:,} registered")
    return " · ".join(parts)


def cohort_facts_line(
    course_state: FamilyCourseState,
    *,
    duration_weeks: int | None = None,
    registered: int | None = None,
) -> str:
    """The live-cohort card's one fact line.

    "12 weeks" or "12 weeks · week 3 now".  Neither the dates nor the registered
    count is said here (owner 2026-12-11); the hero carries the date.
    """

    cohort = course_state.cohort
    if not course_state.has_dates or cohort is None or not course_state.published:
        return "Next cohort not announced yet"
    parts: list[str] = []
    # The family's length (``Course.duration_weeks``): its curriculum, or -- for
    # a family recorded with ``catalog_duration_from_cohort_dates`` -- this span.
    if duration_weeks:
        parts.append(f"{duration_weeks} week{'' if duration_weeks == 1 else 's'}")
    if course_state.is_running and course_state.week and course_state.total_weeks:
        parts.append(f"week {course_state.week} now")
    return " · ".join(parts)
