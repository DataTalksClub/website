"""Nightly decisions for one explicit GenMedia cohort.

The planner also powers the read-only operator preview. The rollout holds
decisions until the owner authorizes processing the existing backlog.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from zoneinfo import ZoneInfo

from community_base.jobs import schedule
from community_base.jobs.registry import JobContext, JobPayload, register_handler
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from course_management.package_mail import (
    PURPOSE_APPLICATION_APPROVED,
    PURPOSE_APPLICATION_REJECTED,
)
from courses.genmedia_policy import (
    AUTO_APPROVAL_HOUR,
    AUTO_APPROVAL_LIMIT,
    CAMPAIGN_SLUG,
    DECISION_COHORT_SLUG,
    excluded_reason,
)
from courses.genmedia_policy import (
    AUTO_APPROVAL_TIMEZONE as AUTO_APPROVAL_TIMEZONE_NAME,
)

logger = logging.getLogger(__name__)

AUTO_APPROVAL_TIMEZONE = ZoneInfo(AUTO_APPROVAL_TIMEZONE_NAME)
AUTO_APPROVAL_SCHEDULE = "courses.genmedia-nightly-approval"
AUTO_APPROVAL_HANDLER = "courses.genmedia-nightly-approval"


class GenmediaDecisionError(RuntimeError):
    """Some decisions failed; the rest committed and a rerun picks up the failures."""


class Decision(StrEnum):
    APPROVED = "approved"
    REJECTED = "rejected"
    COHORT_FULL = "cohort_full"

    @property
    def mail_purpose(self) -> str:
        if self == Decision.APPROVED:
            return PURPOSE_APPLICATION_APPROVED
        return PURPOSE_APPLICATION_REJECTED


@dataclass(frozen=True)
class PlannedDecision:
    registration_id: int
    created_at: datetime
    decision: Decision


@dataclass(frozen=True)
class DecisionPlan:
    total_registrations: int
    entries: list[PlannedDecision]

    @property
    def stopped_at_limit(self) -> bool:
        return self.total_registrations >= AUTO_APPROVAL_LIMIT


def _cohort_registrations():
    from courses.models import CourseRegistration

    return CourseRegistration.objects.filter(
        campaign__slug=CAMPAIGN_SLUG, course__slug=DECISION_COHORT_SLUG
    )


def plan_pending_registrations() -> DecisionPlan:
    """Preview all pending decisions using only the explicitly selected cohort."""

    from courses.models import CourseRegistration

    rows = _cohort_registrations()
    total = rows.count()
    eligible_decision = Decision.COHORT_FULL if total >= AUTO_APPROVAL_LIMIT else Decision.APPROVED
    pending = (
        rows.filter(status=CourseRegistration.Status.PENDING)
        .only("pk", "created_at", "country", "ukraine_region")
        .order_by("created_at", "pk")
    )
    return DecisionPlan(
        total_registrations=total,
        entries=[
            PlannedDecision(
                row.pk,
                row.created_at,
                Decision.REJECTED if excluded_reason(row) else eligible_decision,
            )
            for row in pending
        ],
    )


def _decide(pk, decision, decided_at):
    """Apply a decision only if the row is still pending for this cohort."""

    from courses.models import CourseRegistration
    from courses.services.application_notifications import review_registration

    with transaction.atomic():
        locked = (
            _cohort_registrations()
            .select_for_update(of=("self",))
            .filter(pk=pk, status=CourseRegistration.Status.PENDING)
            .first()
        )
        if locked is None:
            return None
        if decision == Decision.APPROVED:
            locked.auto_approved_at = decided_at
            locked.save(update_fields=["auto_approved_at"])
        registration, _changed, _delivery = review_registration(
            locked,
            CourseRegistration.Status.APPROVED
            if decision == Decision.APPROVED
            else CourseRegistration.Status.REJECTED,
            cohort_full=decision == Decision.COHORT_FULL,
        )
        return registration


def decide_pending_registrations(*, now=None):
    """Decide pending applications during the scheduled Berlin hour when enabled."""

    moment = now or timezone.now()
    result = {
        "approved": 0,
        "rejected": 0,
        "cohort_full": 0,
        "excluded": 0,
        "failed": 0,
        "stopped_at_limit": False,
        "held": 0,
    }
    if timezone.localtime(moment, AUTO_APPROVAL_TIMEZONE).hour != AUTO_APPROVAL_HOUR:
        return result

    plan = plan_pending_registrations()
    result["stopped_at_limit"] = plan.stopped_at_limit
    result["excluded"] = sum(entry.decision == Decision.REJECTED for entry in plan.entries)
    if not settings.GENMEDIA_NIGHTLY_DECISIONS_ENABLED:
        result["held"] = len(plan.entries)
        logger.info("genmedia_nightly_decisions_held", extra=result)
        return result

    failed = []
    for entry in plan.entries:
        try:
            registration = _decide(entry.registration_id, entry.decision, moment)
        except Exception:
            logger.exception(
                "genmedia_decision_failed",
                extra={"registration_id": entry.registration_id, "decision": entry.decision},
            )
            failed.append(entry.registration_id)
            continue
        if registration is not None:
            result[entry.decision.value] += 1

    result["failed"] = len(failed)
    logger.info("genmedia_nightly_decisions", extra=result)
    if failed:
        raise GenmediaDecisionError(f"{len(failed)} GenMedia decision(s) failed: ids {failed}")
    return result


@register_handler(AUTO_APPROVAL_HANDLER)
def dispatch_nightly_approval(context: JobContext, payload: JobPayload) -> None:
    del context, payload
    decide_pending_registrations()


# UTC 18:00 and 19:00 cover 20:00 Europe/Berlin in both DST seasons.
schedule(
    AUTO_APPROVAL_HANDLER,
    cron="0 18,19 * * *",
    payload={},
    name=AUTO_APPROVAL_SCHEDULE,
)
