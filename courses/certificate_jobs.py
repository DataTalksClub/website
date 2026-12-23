"""Safety net that issues and sends certificates the deadline follow-up did not finish.

``coursework.deadline_action`` issues a cohort's certificates once, when its last project is
scored.  If that job dies (a missing credential, a renderer outage) nothing retried it.  This
schedule re-runs the same idempotent issue-and-notify step for every live cohort whose projects
are all settled, so a failure heals on its own and a graduate scored late still gets a
certificate.  Only cohorts whose last project closed on or after the coursework automation start
are considered: older cohorts keep their manually managed certificates.
"""

from __future__ import annotations

import logging

from community_base.coursework.automation import get_automation_policy
from community_base.coursework.deadline_policy import get_deadline_start_at
from community_base.jobs import schedule
from community_base.jobs.registry import JobContext, JobPayload, register_handler

from courses.models.cohort import Cohort, DeliveryMode
from courses.models.project import Project, ProjectState
from courses.services.deadline_automation import _issue_missing_certificates
from courses.services.deadline_notices import send_new_certificate_notices

logger = logging.getLogger(__name__)

CERTIFICATE_RECONCILE_HANDLER = "courses.certificates-reconcile"
CERTIFICATE_RECONCILE_SCHEDULE = "courses.certificates-reconcile"


def _closing_project(cohort: Cohort) -> Project | None:
    return (
        Project.objects.filter(course=cohort, state=ProjectState.COMPLETED.value)
        .order_by("-peer_review_due_date", "-pk")
        .first()
    )


def reconcile_certificates() -> int:
    """Issue and notify for each eligible cohort; returns how many cohorts issued something."""
    start = get_deadline_start_at()
    if start is None or not get_automation_policy().enabled:
        return 0
    cohorts = Cohort.objects.select_related("course").filter(
        delivery_mode=DeliveryMode.LIVE,
        course__certificate_template__isnull=False,
    )
    handled = 0
    for cohort in cohorts:
        project = _closing_project(cohort)
        if project is None or project.peer_review_due_date < start:
            continue
        try:
            _issue_missing_certificates(project)
        finally:
            # Certificates that were issued are sent even when another one failed to render,
            # for every project that issued in this cohort: the deadline follow-up may have
            # issued under a different project than ``project``.
            issuing = Project.objects.filter(
                course=cohort, automatedcertificateissue__isnull=False
            ).distinct()
            for issuing_project in issuing:
                send_new_certificate_notices(issuing_project)
                handled += 1
    return handled


@register_handler(CERTIFICATE_RECONCILE_HANDLER)
def run_certificate_reconcile(context: JobContext, payload: JobPayload) -> int:
    return reconcile_certificates()


schedule(
    CERTIFICATE_RECONCILE_HANDLER,
    cron="*/15 * * * *",
    payload={},
    name=CERTIFICATE_RECONCILE_SCHEDULE,
)
