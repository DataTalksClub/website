"""Nightly approve/reject decisions for the Production AI Agents campaign.

Each pending application on the campaign's current cohort is decided through
the operator review service (``review_registration``), exactly like an admin
approve/reject: the applicant gets one decision email per decision and an
approval queues the cohort signup events.  Applicants from a restricted
location are rejected; everyone else is approved until the campaign reaches
``AUTO_APPROVAL_LIMIT`` registrations.  The cap holds approvals only, so
restricted applicants are still rejected at the cap.

Every row is locked and re-read as pending before its decision, and
``review_registration`` keys each email and signup job per decision, so an
overlapping or repeated run neither decides a row twice nor sends twice.
The night's approvals are the rows' ``auto_approved_at``; the admin's
"Preview latest nightly approvals" page lists and downloads them.  Nothing is
written to disk (the production image's tree is read-only).
"""

from __future__ import annotations

import logging
from zoneinfo import ZoneInfo

from community_base.jobs import schedule
from community_base.jobs.registry import JobContext, JobPayload, register_handler
from django.db import transaction
from django.utils import timezone

from courses.genmedia_policy import (
    AUTO_APPROVAL_HOUR,
    AUTO_APPROVAL_LIMIT,
    CAMPAIGN_SLUG,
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


def _nightly_window(now=None):
    current = now or timezone.now()
    return timezone.localtime(current, AUTO_APPROVAL_TIMEZONE)


def _decide(pk, decision, decided_at):
    """Decide one still-pending row through the review service; None if already decided."""

    from courses.models import CourseRegistration
    from courses.services.application_notifications import review_registration

    with transaction.atomic():
        locked = (
            CourseRegistration.objects.select_for_update()
            .filter(pk=pk, status=CourseRegistration.Status.PENDING)
            .first()
        )
        if locked is None:
            return None
        if decision == CourseRegistration.Status.APPROVED:
            locked.auto_approved_at = decided_at
            locked.save(update_fields=["auto_approved_at"])
        registration, _changed, _delivery = review_registration(locked, decision)
        return registration


def decide_pending_registrations(*, now=None, ignore_window=False):
    """Approve eligible and reject restricted pending applicants.

    Runs only in the 20:00 Europe/Berlin hour unless ``ignore_window`` (the
    an operator one-off reconciling the backlog).
    """

    from courses.models import CourseRegistration, RegistrationCampaign

    local_now = _nightly_window(now)
    empty = {
        "approved": 0,
        "rejected": 0,
        "excluded": 0,
        "failed": 0,
        "stopped_at_limit": False,
    }
    if not ignore_window and local_now.hour != AUTO_APPROVAL_HOUR:
        return empty
    campaign = RegistrationCampaign.objects.filter(slug=CAMPAIGN_SLUG).first()
    if campaign is None:
        return empty

    rows = CourseRegistration.objects.filter(
        campaign=campaign, course_id=campaign.current_course_id
    )
    pending = list(
        rows.filter(status=CourseRegistration.Status.PENDING).order_by("created_at", "pk")
    )
    restricted = [row for row in pending if excluded_reason(row)]
    eligible = [row for row in pending if not excluded_reason(row)]
    stopped_at_limit = rows.count() >= AUTO_APPROVAL_LIMIT

    decided_at = timezone.now()
    rejected, approved, failed = [], [], []
    plan = [(row, CourseRegistration.Status.REJECTED) for row in restricted]
    if not stopped_at_limit:
        plan += [(row, CourseRegistration.Status.APPROVED) for row in eligible]
    for row, decision in plan:
        try:
            registration = _decide(row.pk, decision, decided_at)
        except Exception:
            logger.exception(
                "genmedia_decision_failed",
                extra={"registration_id": row.pk, "decision": decision},
            )
            failed.append(row.pk)
            continue
        if registration is None:
            continue
        if decision == CourseRegistration.Status.APPROVED:
            approved.append(registration)
        else:
            rejected.append(registration)

    result = {
        "approved": len(approved),
        "rejected": len(rejected),
        "excluded": len(restricted),
        "failed": len(failed),
        "stopped_at_limit": stopped_at_limit,
    }
    logger.info(
        "genmedia_nightly_decisions",
        extra=result,
    )
    if failed:
        raise GenmediaDecisionError(f"{len(failed)} GenMedia decision(s) failed: ids {failed}")
    return result


@register_handler(AUTO_APPROVAL_HANDLER)
def dispatch_nightly_approval(context: JobContext, payload: JobPayload) -> None:
    del context, payload
    decide_pending_registrations()


# UTC 18:00 and 19:00 cover 20:00 Europe/Berlin in both DST seasons. The
# handler's local-time guard makes exactly one of the two invocations active.
schedule(
    AUTO_APPROVAL_HANDLER,
    cron="0 18,19 * * *",
    payload={},
    name=AUTO_APPROVAL_SCHEDULE,
)
