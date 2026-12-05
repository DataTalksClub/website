"""One honest card per course family, shared by every surface that lists them.

The ``/courses`` catalogue and the homepage's course band answer the same question --
what can a visitor do with this course family right now -- so they read one
classification instead of each deriving its own.  This module is the request-independent
half of that: grouping visible cohorts by state, collapsing them to one representative
per family, and naming the family's registration state (``CatalogCard.kind``).

It lives in ``courses.services`` rather than ``courses.views.course_list`` because that
view module imports ``core.home_content``; the homepage could not read the cards from
there without an import cycle.  The reviewed family order is likewise passed in
(``family_order``) instead of imported, since the table that defines it is the
homepage's own.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date

from django.utils import timezone

from courses.models.cohort import Cohort, Course, DeliveryMode
from courses.models.shared_curriculum import SharedModule
from courses.services.registration_campaigns import (
    FamilyRegistration,
    active_campaigns_for_cohorts,
    family_registration,
)
from courses.views.course_homepage import add_course_homepage_info
from courses.views.course_page_context import family_format_label


@dataclass(frozen=True)
class CourseListCourses:
    courses: list
    active_courses: list
    open_registration_courses: list
    finished_courses: list
    archive_courses_by_year: dict


@dataclass(frozen=True)
class CourseFamilyCard:
    """One catalogue row for a reusable course family.

    The family owns the copy shown on the card.  The selected cohort supplies
    the edition-specific facts that the catalogue already exposes, such as
    dates, registration state, assignments, and enrolment state.
    """

    family: Course
    cohort: Cohort
    cohorts: tuple[Cohort, ...]
    status: str

    @property
    def title(self) -> str:
        return self.family.title

    @property
    def outcome(self) -> str:
        return getattr(self.family, "outcome", "") or ""

    @property
    def edition_label(self) -> str:
        if self.status == "active":
            return "Current edition"
        if self.status == "open_registration":
            return "Next edition"
        return "Latest edition"

    @property
    def github_repo_url(self) -> str:
        return (
            getattr(self.family, "github_repo_url", "")
            or getattr(self.cohort, "github_repo_url", "")
            or ""
        )


@dataclass(frozen=True)
class CatalogCard:
    """One row of the unified ``/courses`` catalogue: a family card plus its real state.

    The owner's ask is that every family shows one of three honest states -- you can
    join a cohort that is running now, register for an announced cohort with a real
    date, or register for whatever cohort comes next when no date has been set --
    rather than being sorted into a "running now" or "self-paced" section.  ``kind``
    carries that state (``"active"``, ``"open_dated"``, ``"open_undated"``, or
    ``"self_paced"`` for a family with no live schedule at all; ``"archived"`` is the
    rare fallback for a family with neither a live cohort nor an open campaign).
    ``next_campaign`` is only set for ``"open_undated"``, where the promoted cohort
    (``card.cohort``) is not the edition being registered for.
    """

    card: CourseFamilyCard
    kind: str
    next_campaign: object = None
    format_label: str = ""

    @property
    def family(self) -> Course:
        return self.card.family

    @property
    def cohort(self) -> Cohort:
        return self.card.cohort

    @property
    def title(self) -> str:
        return self.card.title

    @property
    def outcome(self) -> str:
        return self.card.outcome

    @property
    def edition_label(self) -> str:
        return self.card.edition_label

    @property
    def github_repo_url(self) -> str:
        return self.card.github_repo_url

    @property
    def facts(self) -> tuple[str, ...]:
        """The card's facts line -- level, length, format -- only what the records hold.

        Level and length are the family's curated catalogue fields; the format
        is the same reading the family page's own Format fact gives.  The length
        stays in weeks ("19 weeks"), the unit the card was approved with.
        """

        family = self.family
        level = family.get_catalog_level_display() if family.catalog_level else ""
        count = family.catalog_duration_weeks
        weeks = f"{count} week{'' if count == 1 else 's'}" if count else ""
        return tuple(fact for fact in (level, weeks, self.format_label) if fact)


def catalog_card_kind(
    card: CourseFamilyCard,
    *,
    registration: FamilyRegistration | None = None,
) -> tuple[str, object]:
    """Return the honest registration state a catalogue card should show.

    Reuses the same source of truth the family landing page reads
    (``family_registration``) instead of deriving a second opinion from dates: a
    cohort delivered self-paced with no live schedule says so before anything else,
    because ``split_courses_by_status`` otherwise bundles it in with genuinely
    running cohorts.  A live cohort that is running now, or one whose registration
    is open for a real future date, keeps the state ``course_family_cards`` already
    computed.  Anything else -- a family whose newest edition has finished -- asks
    the campaign catalogue whether a next-cohort campaign is open, and offers that
    instead of a manufactured date.

    ``registration`` is the family's already-resolved registration, for a caller that
    has read every family's campaigns in one query; without it the family is asked.
    """

    cohort = card.cohort
    if (
        getattr(cohort, "delivery_mode", "") == DeliveryMode.SELF_PACED.value
        and not cohort.finished
    ):
        return "self_paced", None
    if card.status == "active":
        return "active", None
    if card.status == "open_registration":
        return "open_dated", None
    if registration is None:
        registration = family_registration(card.family, editions=card.cohorts)
    if registration.campaign is not None:
        return "open_undated", registration.campaign
    return "archived", None


# The catalogue reads top to bottom the way the page always has: the editions you can
# register for (dated or not), then the cohorts running right now, then the families
# with no live schedule at all.  Grouping ``open_dated`` and ``open_undated`` together
# keeps that reading order for the new undated state instead of inventing a fourth tier.
_CATALOG_KIND_PRIORITY = {
    "open_dated": 0,
    "open_undated": 0,
    "active": 1,
    "self_paced": 2,
    "archived": 2,
}


def course_catalog_cards(
    family_cards: list[CourseFamilyCard],
    *,
    family_order: Callable[[str], object],
) -> list[CatalogCard]:
    """Build the unified catalogue: one row per family, honest state first, then order.

    Every family renders in the same list -- nothing is sorted into a "running now" or
    "self-paced" section -- but the reading order keeps the page's established shape:
    register first, join what's running now second, browse a self-paced or archived
    family last.  Ties within a tier fall back to the site's reviewed family order,
    which the caller supplies as ``family_order`` (a sort key for a family slug).

    Every family's campaigns, and which families publish shared modules, are read once
    for the whole catalogue: two queries however many families there are.
    """

    today = timezone.localdate(timezone.now())
    campaigns = active_campaigns_for_cohorts(
        cohort for card in family_cards for cohort in card.cohorts
    )
    families_with_modules = _families_with_published_modules(
        card.family.pk for card in family_cards
    )
    catalog_cards = []
    for card in family_cards:
        registration = family_registration(
            card.family,
            editions=card.cohorts,
            campaigns=campaigns,
        )
        kind, next_campaign = catalog_card_kind(card, registration=registration)
        format_label = family_format_label(
            card.family,
            cohorts=card.cohorts,
            registration_cohort=registration.cohort,
            today=today,
            has_published_modules=card.family.pk in families_with_modules,
        )
        catalog_cards.append(
            CatalogCard(
                card=card,
                kind=kind,
                next_campaign=next_campaign,
                format_label=format_label,
            )
        )
    catalog_cards.sort(
        key=lambda entry: (
            _CATALOG_KIND_PRIORITY.get(entry.kind, 3),
            family_order(entry.family.slug),
        )
    )
    return catalog_cards


def _families_with_published_modules(family_ids: Iterable[object]) -> set[object]:
    """The families whose shared curriculum publishes at least one live module."""

    ids = set(family_ids)
    if not ids:
        return set()
    return set(
        SharedModule.objects.filter(
            curriculum__course_id__in=ids,
            published=True,
            retired_at__isnull=True,
        )
        .order_by()
        .values_list("curriculum__course_id", flat=True)
        .distinct()
    )


def split_courses_by_status(courses, now, *, include_assignments: bool = True):
    active_courses = []
    open_registration_courses = []
    finished_courses = []
    archive_courses_by_year = defaultdict(list)

    for course in courses:
        add_course_homepage_info(course, now, include_assignments=include_assignments)

        if course.finished:
            finished_courses.append(course)
            archive_courses_by_year[course.home_year].append(course)
        elif course.home_registration_open:
            open_registration_courses.append(course)
        else:
            active_courses.append(course)

    return CourseListCourses(
        courses=courses,
        active_courses=active_courses,
        open_registration_courses=open_registration_courses,
        finished_courses=finished_courses,
        archive_courses_by_year=archive_courses_by_year,
    )


def _cohort_recency_key(cohort):
    return (
        cohort.year,
        cohort.start_date or date.min,
        cohort.end_date or date.min,
        cohort.id,
    )


def course_family_cards(course_groups: CourseListCourses) -> list[CourseFamilyCard]:
    """Collapse visible cohort editions into one family card each.

    A live edition wins over an upcoming edition, and an upcoming edition wins
    over an archived one.  Within a status, the newest edition is the public
    route represented by the card.
    """

    cohorts_by_family = defaultdict(list)
    for cohort in course_groups.courses:
        cohorts_by_family[cohort.course_id].append(cohort)

    active_ids = {cohort.id for cohort in course_groups.active_courses}
    open_ids = {cohort.id for cohort in course_groups.open_registration_courses}
    finished_ids = {cohort.id for cohort in course_groups.finished_courses}

    cards = []
    for cohorts in cohorts_by_family.values():
        active = [cohort for cohort in cohorts if cohort.id in active_ids]
        open_registration = [cohort for cohort in cohorts if cohort.id in open_ids]
        finished = [cohort for cohort in cohorts if cohort.id in finished_ids]

        if active:
            status = "active"
            candidates = active
        elif open_registration:
            status = "open_registration"
            candidates = open_registration
        else:
            status = "finished"
            candidates = finished

        representative = max(candidates, key=_cohort_recency_key)
        cards.append(
            CourseFamilyCard(
                family=representative.course,
                cohort=representative,
                cohorts=tuple(sorted(cohorts, key=_cohort_recency_key, reverse=True)),
                status=status,
            )
        )

    return cards
