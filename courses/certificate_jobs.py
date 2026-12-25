"""Safety net that queues the certificates the deadline follow-up did not.

``coursework.deadline_action`` queues a cohort's certificates once, when its last project is
scored, and its deduplication key never lets it run again.  This schedule repeats the same
idempotent step for every live cohort whose projects are all settled, restarts a queue whose job
died, retries failed certificates that are due, and sends the notices still owed.  Only cohorts
whose last project closed on or after the coursework automation start are considered: older
cohorts keep their manually managed certificates.
"""

from __future__ import annotations

from community_base.coursework.automation import get_automation_policy
from community_base.coursework.deadline_policy import get_deadline_start_at
from community_base.jobs import schedule
from community_base.jobs.registry import JobContext, JobPayload, register_handler

from courses.models.certificate import AutomatedCertificateIssue
from courses.models.cohort import Cohort, DeliveryMode
from courses.models.project import Project
from courses.services.certificate_queue import closing_project, resume_queues
from courses.services.deadline_automation import queue_settled_certificates
from courses.services.deadline_notices import send_new_certificate_notices

CERTIFICATE_RECONCILE_HANDLER = "courses.certificates-reconcile"
CERTIFICATE_RECONCILE_SCHEDULE = "courses.certificates-reconcile"


def reconcile_certificates() -> int:
    """Queue and notify for each eligible cohort; returns how many cohorts were checked."""
    # Also the queues a staff member started for a cohort older than the automation.
    resume_queues()
    start = get_deadline_start_at()
    if start is None or not get_automation_policy().enabled:
        return 0
    cohorts = Cohort.objects.select_related("course").filter(
        delivery_mode=DeliveryMode.LIVE,
        course__certificate_template__isnull=False,
    )
    checked = 0
    for cohort in cohorts:
        project = closing_project(cohort)
        if project is None or project.peer_review_due_date < start:
            continue
        queue_settled_certificates(project)
        # Every project that issued in this cohort: the deadline follow-up may have used
        # another one than ``project``.
        issuing = Project.objects.filter(
            course=cohort, automatedcertificateissue__state=AutomatedCertificateIssue.State.ISSUED
        ).distinct()
        for issuing_project in issuing:
            send_new_certificate_notices(issuing_project)
        checked += 1
    return checked


@register_handler(CERTIFICATE_RECONCILE_HANDLER)
def run_certificate_reconcile(context: JobContext, payload: JobPayload) -> int:
    return reconcile_certificates()


schedule(
    CERTIFICATE_RECONCILE_HANDLER,
    cron="*/15 * * * *",
    payload={},
    name=CERTIFICATE_RECONCILE_SCHEDULE,
)
