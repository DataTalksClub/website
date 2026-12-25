"""Daily staff notice for live coursework needing an operator's attention.

The dated automation (``coursework.close_due_deadlines``) scores homework,
assigns peer reviews and scores projects 12 hours after each deadline, but
only for deadlines on or after ``COURSEWORK_DEADLINE_START_AT`` and only while
coursework automation is enabled. Everything else waits for a staff action in
Studio: an earlier deadline, a project still ``CLOSED``, or an item the sweep
could not transition. This check reads those items once a day and mails the
ops mailbox, so they no longer wait unseen (Hub intake 6811516a). It never
scores, closes or mails learners.

Registered at app ready (``courses.apps``) and fired in production by the
dedicated worker (``WORKER_LOCAL_SCHEDULES`` in ``website.settings.worker``).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta

from community_base.coursework.deadline_policy import DEADLINE_GRACE
from community_base.jobs import schedule
from community_base.jobs.registry import JobContext, JobPayload, register_handler
from django.db.models import Exists, OuterRef
from django.utils import timezone

from core.operator_alerts import OperatorAlertError, queue_ops_alert
from course_management.package_mail import mail_idempotency_key
from courses.models.cohort import Cohort, DeliveryMode
from courses.models.homework import Homework, HomeworkState
from courses.models.project import Project, ProjectState

logger = logging.getLogger(__name__)

OVERDUE_COURSEWORK_HANDLER = "courses.overdue-coursework-check"
OVERDUE_COURSEWORK_SCHEDULE = "courses.overdue-coursework-check"
ALERT_KIND = "Coursework needing attention"
#: The sweep runs every 5 minutes once the 12-hour grace has elapsed; an hour
#: more keeps an item the sweep is about to handle out of the notice.
SWEEP_MARGIN = timedelta(hours=1)
#: Older cohorts keep unscored items forever; only recent deadlines are news.
LOOKBACK = timedelta(days=60)
UPCOMING_WINDOW = timedelta(days=7)
MAX_LINES = 30

_PROJECT_STAGES = (
    (
        ProjectState.CLOSED.value,
        "submission_due_date",
        "never opened for submissions; open it or move its dates",
    ),
    (
        ProjectState.COLLECTING_SUBMISSIONS.value,
        "submission_due_date",
        "peer reviews not assigned",
    ),
    (
        ProjectState.PEER_REVIEWING.value,
        "peer_review_due_date",
        "not scored",
    ),
)


@dataclass(frozen=True, slots=True)
class OverdueItem:
    cohort_slug: str
    kind: str
    slug: str
    item_id: int
    deadline: datetime | None
    problem: str

    def line(self) -> str:
        deadline = f"deadline {self.deadline:%Y-%m-%d %H:%M}Z, " if self.deadline else ""
        return (
            f"- {self.cohort_slug} {self.kind} {self.slug} (id {self.item_id}): "
            f"{deadline}{self.problem}"
        )


def overdue_items(now: datetime) -> list[OverdueItem]:
    """Live-cohort items whose deadline and grace passed without the next step."""

    latest = now - DEADLINE_GRACE - SWEEP_MARGIN
    window = (now - LOOKBACK, latest)
    items = [
        OverdueItem(cohort_slug, "homework", slug, pk, due, "not scored")
        for pk, slug, cohort_slug, due in Homework.objects.filter(
            course__delivery_mode=DeliveryMode.LIVE,
            state=HomeworkState.OPEN.value,
            due_date__range=window,
        )
        .order_by("due_date", "pk")
        .values_list("pk", "slug", "course__slug", "due_date")
    ]
    for state, field, problem in _PROJECT_STAGES:
        items.extend(
            OverdueItem(cohort_slug, "project", slug, pk, due, problem)
            for pk, slug, cohort_slug, due in Project.objects.filter(
                course__delivery_mode=DeliveryMode.LIVE,
                state=state,
                **{f"{field}__range": window},
            )
            .order_by(field, "pk")
            .values_list("pk", "slug", "course__slug", field)
        )
    return items


def _summary(items: list[OverdueItem]) -> str:
    lines = [item.line() for item in items[:MAX_LINES]]
    if len(items) > MAX_LINES:
        lines.append(f"- and {len(items) - MAX_LINES} more")
    return "\n".join(
        [
            f"{len(items)} live-cohort item(s) need attention:",
            *lines,
            "Check opening schedules and passing scores. Use Score or Assign peer reviews"
            " on the Studio course page for stalled items. Automatic scoring covers deadlines on or"
            " after COURSEWORK_DEADLINE_START_AT."
            " Runbook: _docs/runbooks/coursework-deadlines.md",
        ]
    )


def coursework_warnings(now: datetime) -> list[OverdueItem]:
    items = []
    for kind, model, field in (
        ("homework", Homework, "due_date"),
        ("project", Project, "submission_due_date"),
    ):
        closed = model.objects.filter(
            course__delivery_mode=DeliveryMode.LIVE,
            course__finished=False,
            state=HomeworkState.CLOSED.value,
            **{f"{field}__gte": now, f"{field}__lte": now + UPCOMING_WINDOW},
        ).order_by(field, "pk")
        for pk, slug, cohort_slug, due, opens_at in closed.values_list(
            "pk", "slug", "course__slug", field, "opens_at"
        ):
            schedule_note = (
                f"scheduled to open {opens_at:%Y-%m-%d %H:%M}Z"
                if opens_at and now < opens_at < due
                else "check the opening schedule or open it in Studio"
            )
            problem = f"closed with deadline within {UPCOMING_WINDOW.days} days; {schedule_note}"
            items.append(OverdueItem(cohort_slug, kind, slug, pk, due, problem))

    cohorts = Cohort.objects.filter(
        Exists(Project.objects.filter(course_id=OuterRef("pk"))),
        delivery_mode=DeliveryMode.LIVE,
        finished=False,
        project_passing_score=0,
    ).order_by("slug")
    items.extend(
        OverdueItem(slug, "cohort", slug, pk, None, "has projects but project passing score is 0")
        for pk, slug in cohorts.values_list("pk", "slug")
    )
    return items


@register_handler(OVERDUE_COURSEWORK_HANDLER)
def check_overdue_coursework(context: JobContext, payload: JobPayload) -> int:
    """Queue one ops notice per day while any item waits; return the item count."""

    del context, payload
    now = timezone.now()
    items = coursework_warnings(now) + overdue_items(now)
    if not items:
        return 0
    logger.warning(
        "overdue_coursework_found",
        extra={
            "count": len(items),
            "homework_ids": [item.item_id for item in items if item.kind == "homework"],
            "project_ids": [item.item_id for item in items if item.kind == "project"],
        },
    )
    key = mail_idempotency_key("overdue-coursework", f"{now:%Y%m%d}")
    try:
        queue_ops_alert(key, {"alert_kind": ALERT_KIND, "alert_summary": _summary(items)})
    except OperatorAlertError as error:
        # The next daily run queues a fresh notice; the log line above stays.
        logger.warning("overdue_coursework_alert_queue_failed", extra={"reason": error.code})
    return len(items)


schedule(
    OVERDUE_COURSEWORK_HANDLER,
    cron="0 7 * * *",
    payload={},
    name=OVERDUE_COURSEWORK_SCHEDULE,
)
