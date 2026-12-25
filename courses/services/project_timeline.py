"""The learner-visible timeline of one project: where it is, and what comes next.

Every surface that tells a learner about a project's dates reads this one
value (issue #794): the project page, the peer-reviews page, the cohort
page's project rows and the submission confirmation email.  They used to work
the phase out separately from ``project.state``, so the page said "submissions
closed" and nothing about the reviews that came next, or when.

The four instants:

- ``submission_due`` (X): the published submission deadline.
- ``submissions_close`` (C): when the form stops saving, X plus the grace, on a
  live cohort with a managed deadline; ``None`` where nothing closes the form
  on a date.
- ``review_due`` (Y): the stored peer-review deadline.
- ``reviews_close`` (R): when review forms stop saving and scoring may start,
  on a live cohort with a managed Y; ``None`` otherwise.

A project that is not open yet may also carry ``submissions_open_at``, its
scheduled opening.

A surface states an instant only when the system enforces it.  ``automated``
says the deadline sweep moves this project (live cohort, managed deadline,
coursework automation on: the conditions ``close_due_deadlines`` and
``courses.services.deadline_automation`` use), and only then may copy say when
peer review starts or when scoring runs.  ``review_due_published`` says Y is a
date the site can stand behind: always once peer review has opened; before
that only on an automated project whose Y is later than C, because a manual
"Assign peer reviews" starts a fresh seven-day window and the sweep replaces a
Y that has already passed.

The phase gates are the write gates (``courses.services.deadline_availability``):
no surface says "closed" while the form still saves.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from community_base.config.models import Setting
from community_base.coursework.automation import get_automation_policy
from django.utils import timezone

from core.ttl_cache import MonotonicTTLCache
from courses.models.cohort import DeliveryMode
from courses.models.project import Project, ProjectState
from courses.services.deadline_availability import (
    automatic_close_at,
    project_accepting_reviews,
    project_accepting_submissions,
)


class ProjectPhase(StrEnum):
    """Where a project is, as a learner experiences it."""

    NOT_OPEN = "not_open"  # state CL: no form yet
    OPEN = "open"  # accepting submissions, before the deadline
    LATE = "late"  # past the deadline, the form still saves
    AWAITING_ASSIGNMENT = "awaiting_assignment"  # form closed, reviews not assigned
    REVIEWING = "reviewing"  # peer review is open
    AWAITING_RESULTS = "awaiting_results"  # reviews closed, not scored yet
    COMPLETED = "completed"  # results are out


#: Phases in which a learner can still send or change a submission.
SUBMITTING = frozenset({ProjectPhase.OPEN, ProjectPhase.LATE})
#: Phases before peer reviews exist.
BEFORE_REVIEW = frozenset(
    {
        ProjectPhase.NOT_OPEN,
        ProjectPhase.OPEN,
        ProjectPhase.LATE,
        ProjectPhase.AWAITING_ASSIGNMENT,
    }
)


@dataclass(frozen=True, slots=True)
class ProjectTimeline:
    """One project's phase, instants and what may be promised about them."""

    phase: ProjectPhase
    #: A live cohort: its projects are graded and peer reviewed.  A self-paced
    #: edition takes no graded work, so nothing about peer review is promised.
    live: bool
    #: Whether X is behind us: a project still not open then never opened.
    submission_due_passed: bool
    submission_due: datetime
    #: The scheduled opening, while it is still ahead of a project not open yet.
    submissions_open_at: datetime | None
    submissions_close: datetime | None
    review_due: datetime | None
    #: Whether Y is behind us: a review sent now is late.
    review_due_passed: bool
    reviews_close: datetime | None
    automated: bool
    review_due_published: bool
    reviews_required: int

    @property
    def submitting(self) -> bool:
        return self.phase in SUBMITTING

    @property
    def before_review(self) -> bool:
        return self.phase in BEFORE_REVIEW

    @property
    def published_review_due(self) -> datetime | None:
        """Y when the site can stand behind it, else ``None``."""

        return self.review_due if self.review_due_published else None

    @property
    def review_start(self) -> datetime | None:
        """C as the moment peer review starts: only where the sweep assigns the reviews."""

        return self.submissions_close if self.automated and self.before_review else None

    @property
    def late_reviews_until(self) -> datetime | None:
        """R while the review forms still save after Y, else ``None``."""

        if self.phase == ProjectPhase.REVIEWING and self.review_due_passed:
            return self.reviews_close
        return None

    @property
    def scoring_start(self) -> datetime | None:
        """R as the moment scoring runs: only where the sweep scores the project."""

        return self.reviews_close if self.automated else None


def _phase(project: Project, now: datetime) -> ProjectPhase:
    state = project.state
    if state == ProjectState.COMPLETED.value:
        return ProjectPhase.COMPLETED
    if state == ProjectState.PEER_REVIEWING.value:
        if project_accepting_reviews(project, now=now):
            return ProjectPhase.REVIEWING
        return ProjectPhase.AWAITING_RESULTS
    if state == ProjectState.CLOSED.value:
        return ProjectPhase.NOT_OPEN
    if not project_accepting_submissions(project, now=now):
        return ProjectPhase.AWAITING_ASSIGNMENT
    if project.submission_due_date > now:
        return ProjectPhase.OPEN
    return ProjectPhase.LATE


#: The sweep's on/off switch is a runtime setting: the config layer keeps the
#: value but checks its freshness stamp in the shared cache on every read.  Each
#: process keeps the answer for a minute, so a warm cohort or project page
#: spends no extra cache operation on a switch staff touch rarely.
_AUTOMATION_ENABLED: MonotonicTTLCache[str, bool] = MonotonicTTLCache(
    ttl_seconds=60.0,
    invalidated_by_labels=frozenset({Setting._meta.label_lower}),
)


def automation_enabled() -> bool:
    """Whether the deadline sweep runs at all."""

    return _AUTOMATION_ENABLED.get_or_compute("enabled", lambda: get_automation_policy().enabled)


def project_timeline(
    project: Project,
    *,
    now: datetime | None = None,
    automation: bool | None = None,
) -> ProjectTimeline:
    """The project's timeline at ``now``.  Reads nothing but the project and its cohort.

    ``automation`` is the sweep's on/off switch; a caller that draws many
    projects reads it once (``automation_enabled``) and passes it in.
    """

    now = now or timezone.now()
    live = project.course.delivery_mode == DeliveryMode.LIVE
    submission_due = project.submission_due_date
    review_due = project.peer_review_due_date
    submissions_close = automatic_close_at(project, submission_due)
    reviews_close = automatic_close_at(project, review_due)
    if automation is None:
        automation = automation_enabled() if submissions_close is not None else False
    automated = submissions_close is not None and automation
    phase = _phase(project, now)
    opens_at = project.opens_at or project.starts_at
    if phase in BEFORE_REVIEW:
        review_due_published = (
            automated
            and review_due is not None
            and submissions_close is not None
            and review_due > submissions_close
        )
    else:
        review_due_published = review_due is not None
    return ProjectTimeline(
        phase=phase,
        live=live,
        submission_due_passed=submission_due <= now,
        submission_due=submission_due,
        submissions_open_at=(
            opens_at
            if phase == ProjectPhase.NOT_OPEN and opens_at and now < opens_at < submission_due
            else None
        ),
        submissions_close=submissions_close,
        review_due=review_due,
        review_due_passed=review_due is not None and review_due <= now,
        reviews_close=reviews_close,
        automated=automated,
        review_due_published=review_due_published,
        reviews_required=project.number_of_peers_to_evaluate,
    )
