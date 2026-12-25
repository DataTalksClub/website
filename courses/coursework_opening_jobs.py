"""Open scheduled coursework during its live cohort's submission window."""

from datetime import datetime

from community_base.coursework.automation import get_automation_policy
from community_base.jobs import schedule
from community_base.jobs.registry import JobContext, JobPayload, register_handler
from django.db import transaction
from django.utils import timezone

from core.audit import record_audit_event
from core.models import AuditEvent
from courses.models.cohort import DeliveryMode
from courses.models.homework import Homework, HomeworkState
from courses.models.project import Project, ProjectState
from courses.services.launch_validation import serialize_rows

OPEN_COURSEWORK = "courses.open_scheduled_coursework"


def _open_scheduled(
    model: type[Homework] | type[Project], now: datetime, *, deadline: str, open_state: str
) -> int:
    # Both kinds use CL for their initial state. A future deadline also keeps
    # the cohort active even if its announced end date has already passed.
    eligible = model.objects.filter(
        course__delivery_mode=DeliveryMode.LIVE,
        course__finished=False,
        course__start_date__lte=timezone.localdate(now),
        state=HomeworkState.CLOSED.value,
        opens_at__lte=now,
        **{f"{deadline}__gt": now},
    )
    count = 0
    for pk in eligible.order_by("pk").values_list("pk", flat=True):
        with transaction.atomic():
            serialize_rows(model.objects.filter(pk=pk))
            item = eligible.filter(pk=pk).first()
            if item is None:
                continue
            previous_state = item.state
            item.state = open_state
            item.opens_at = None
            # Use save signals so warmed learner pages and write metadata expire.
            item.save(update_fields=["state", "opens_at"])
            record_audit_event(
                action=f"{model._meta.label_lower}.opened_on_schedule",
                target_type=model._meta.label_lower,
                target_label=str(pk),
                outcome=AuditEvent.Outcome.SUCCEEDED,
                changes={"state": {"before": previous_state, "after": open_state}},
            )
            count += 1
    return count


@register_handler(OPEN_COURSEWORK)
def open_scheduled_coursework(context: JobContext, payload: JobPayload) -> int:
    if not get_automation_policy().enabled:
        return 0
    now = timezone.now()
    return _open_scheduled(
        Homework, now, deadline="due_date", open_state=HomeworkState.OPEN.value
    ) + _open_scheduled(
        Project,
        now,
        deadline="submission_due_date",
        open_state=ProjectState.COLLECTING_SUBMISSIONS.value,
    )


schedule(OPEN_COURSEWORK, cron="*/5 * * * *", payload={}, name=OPEN_COURSEWORK)
