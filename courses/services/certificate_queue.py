"""Issue a closed cohort's certificates in the background, one tracked row per certificate.

Rendering takes about 16 seconds a certificate, so a cohort never fits into one web request or
one job: on 23 Dec 2026 a request died after 9 of 52.  Here each graduate without a certificate
gets an ``AutomatedCertificateIssue`` row and short jobs work through the rows:

- a job claims one row at a time under a lease, so two jobs never render the same certificate and
  a job that dies leaves a row the next one takes over once the lease ends;
- a failure is stored on its row (attempts, error, next try) and never stops the other rows; it is
  retried until it succeeds and reported by ``courses.services.certificate_health``;
- an enrollment that already has a certificate URL, whoever issued it, is never queued;
- the notice is keyed by enrollment (``deadline_notices``), so nobody is mailed twice.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import timedelta

from community_base.jobs import dispatch_after_commit
from community_base.jobs.models import JobIntent
from community_base.jobs.registry import JobContext, JobPayload, register_handler
from community_base.jobs.runner import renew_lease
from django.db import transaction
from django.db.models import Count, F, Q, QuerySet
from django.utils import timezone

from courses.models.certificate import AutomatedCertificateIssue
from courses.models.cohort import Cohort, Enrollment
from courses.models.project import Project, ProjectState
from courses.services.certificates import (
    NO_NAME_REASON,
    CertificateError,
    Graduate,
    _s3_client,
    get_signer,
    get_template,
    graduates,
    invalidate_cdn,
    publish_certificate,
    record_certificate,
)
from courses.services.deadline_notices import send_new_certificate_notices
from courses.services.launch_validation import serialize_rows

logger = logging.getLogger(__name__)

ISSUE_HANDLER = "courses.certificates-issue"
# The worker's loop waits for its parallel jobs, so a chunk is short: no certificate is started
# after this many seconds.
CHUNK_SECONDS = 40
# Longer than the slowest render (two formats at the 90-second renderer timeout).
ROW_LEASE = timedelta(minutes=10)
FIRST_RETRY = timedelta(minutes=1)
MAX_RETRY = timedelta(hours=1)

State = AutomatedCertificateIssue.State


def closing_project(cohort: Cohort) -> Project | None:
    return (
        Project.objects.filter(course=cohort, state=ProjectState.COMPLETED.value)
        .order_by("-peer_review_due_date", "-pk")
        .first()
    )


def due_rows(project: Project) -> QuerySet[AutomatedCertificateIssue]:
    now = timezone.now()
    return AutomatedCertificateIssue.objects.filter(
        Q(available_at__isnull=True) | Q(available_at__lte=now),
        Q(leased_until__isnull=True) | Q(leased_until__lte=now),
        project=project,
        state__in=(State.PENDING, State.FAILED),
    )


def queue_certificates(project: Project) -> int:
    """Queue every graduate without a certificate and start a job; returns how many are open."""
    missing = [g for g in graduates(project.course) if not g.existing_url]
    named_ids = [g.enrollment_id for g in missing if g.name]
    with transaction.atomic():
        AutomatedCertificateIssue.objects.bulk_create(
            [
                AutomatedCertificateIssue(
                    project=project,
                    enrollment_id=g.enrollment_id,
                    state=State.PENDING if g.name else State.SKIPPED,
                    last_error="" if g.name else NO_NAME_REASON,
                )
                for g in missing
            ],
            ignore_conflicts=True,
        )
        # A cleared certificate needs a fresh attempt. A skipped row can be
        # tried again after the graduate supplies a name.
        AutomatedCertificateIssue.objects.filter(
            Q(enrollment_id__in=[g.enrollment_id for g in missing], state=State.ISSUED)
            | Q(enrollment_id__in=named_ids, state=State.SKIPPED)
        ).update(project=project, state=State.PENDING, attempts=0, available_at=None, last_error="")
    resume_queues(AutomatedCertificateIssue.objects.filter(enrollment__course=project.course))
    return len(named_ids)


def resume_queues(rows: QuerySet[AutomatedCertificateIssue] | None = None) -> None:
    """Start a job for every project with open rows and no job, so a dead job is replaced."""
    rows = AutomatedCertificateIssue.objects.all() if rows is None else rows
    open_rows = rows.filter(state__in=(State.PENDING, State.FAILED))
    for project in Project.objects.filter(pk__in=open_rows.values("project_id")):
        _start_job(project)


def queue_cohort(cohort: Cohort) -> int:
    """Queue a cohort on a staff request, after checking that it can be issued at all."""
    template = get_template(cohort)
    if any(g.name and not g.existing_url for g in graduates(cohort)):
        get_signer(cohort)
        _s3_client(template)
    project = closing_project(cohort)
    if project is None:
        raise CertificateError("no_completed_project", "The cohort has no completed project.", 409)
    return queue_certificates(project)


def queue_counts() -> dict[int, dict[str, int]]:
    """Per cohort id, how many queue rows are in each state."""
    counts: dict[int, dict[str, int]] = {}
    rows = AutomatedCertificateIssue.objects.values("enrollment__course_id", "state").annotate(
        n=Count("pk")
    )
    for row in rows:
        counts.setdefault(row["enrollment__course_id"], {})[row["state"]] = row["n"]
    return counts


def _start_job(project: Project) -> None:
    running = JobIntent.objects.filter(
        handler=ISSUE_HANDLER, payload__project_id=project.pk
    ).exclude(status__in=JobIntent.TERMINAL_STATUSES)
    if running.exists() or not due_rows(project).exists():
        return
    with transaction.atomic():
        dispatch_after_commit(
            ISSUE_HANDLER,
            f"certificates-issue:{project.pk}:{timezone.now():%Y%m%dT%H%M%S%f}",
            {"project_id": project.pk},
        )


def _claim(project: Project) -> AutomatedCertificateIssue | None:
    while True:
        row = due_rows(project).order_by("attempts", "pk").first()
        if row is None:
            return None
        claimed = due_rows(project).filter(pk=row.pk)
        if claimed.update(leased_until=timezone.now() + ROW_LEASE):
            return row


def _fail(rows: QuerySet[AutomatedCertificateIssue], code: str, attempts: int) -> None:
    now = timezone.now()
    rows = rows.exclude(state=State.ISSUED)
    delay = min(FIRST_RETRY * 2 ** min(attempts, 10), MAX_RETRY)
    rows.filter(failing_since__isnull=True).update(failing_since=now)
    rows.update(
        state=State.FAILED,
        attempts=F("attempts") + 1,
        last_error=code[:128],
        available_at=now + delay,
        leased_until=None,
        updated_at=now,
    )


def _settle(row: AutomatedCertificateIssue, graduate: Graduate | None, url: str) -> None:
    """Record a published certificate, unless somebody issued one while it was rendering."""
    rows = AutomatedCertificateIssue.objects.filter(pk=row.pk)
    with transaction.atomic():
        enrollments = Enrollment.objects.filter(pk=row.enrollment_id)
        serialize_rows(enrollments)
        enrollment = enrollments.get()
        if enrollment.certificate_url and enrollment.certificate_url != row.certificate_url:
            rows.delete()  # Issued by hand: not ours to announce.
            return
        if not enrollment.certificate_url:
            if graduate is not None and not graduate.name:
                rows.update(
                    state=State.SKIPPED,
                    last_error=NO_NAME_REASON,
                    available_at=None,
                    leased_until=None,
                    failing_since=None,
                    updated_at=timezone.now(),
                )
                return
            if graduate is None or not url:
                rows.delete()  # Not a graduate any more; a new graduate is queued again.
                return
            record_certificate(enrollment, graduate, url)
        rows.update(
            state=State.ISSUED,
            certificate_url=enrollment.certificate_url,
            last_error="",
            available_at=None,
            leased_until=None,
            failing_since=None,
            updated_at=timezone.now(),
        )


def issue_chunk(project: Project, keep_alive: Callable[[], bool] = lambda: True) -> int:
    """Issue due certificates until the time is up; returns how many were issued."""
    cohort = project.course
    people = {graduate.enrollment_id: graduate for graduate in graduates(cohort)}
    # Rows may have been queued before a name was removed. Record those skips
    # even when the signer or publishing configuration is unavailable.
    due_rows(project).filter(
        Q(enrollment__certificate_url__isnull=True) | Q(enrollment__certificate_url=""),
        enrollment_id__in=[g.enrollment_id for g in people.values() if not g.name],
    ).update(
        state=State.SKIPPED,
        certificate_url="",
        last_error=NO_NAME_REASON,
        available_at=None,
        leased_until=None,
        failing_since=None,
        updated_at=timezone.now(),
    )
    if not due_rows(project).exists():
        return 0
    try:
        template = get_template(cohort)
        get_signer(cohort)
        s3 = _s3_client(template)
    except CertificateError as error:
        # Nothing can be issued: say so on every waiting row instead of trying each in turn.
        logger.warning("certificate_issue_blocked project=%s code=%s", project.pk, error.code)
        waiting = list(due_rows(project).values_list("pk", "attempts"))
        for pk, attempts in waiting:
            _fail(AutomatedCertificateIssue.objects.filter(pk=pk), error.code, attempts)
        return 0

    published: list[str] = []
    issued = 0
    stop_at = time.monotonic() + CHUNK_SECONDS
    try:
        while time.monotonic() < stop_at and keep_alive():
            row = _claim(project)
            if row is None:
                break
            graduate = people.get(row.enrollment_id)
            try:
                url = ""
                if graduate is not None and graduate.name and not graduate.existing_url:
                    # One try per format: the row itself is retried later, with a longer pause.
                    url = publish_certificate(cohort, template, graduate, s3, published, attempts=1)
                _settle(row, graduate, url)
                issued += bool(url)
            except Exception as error:
                code = error.code if isinstance(error, CertificateError) else type(error).__name__
                logger.warning(
                    "certificate_issue_failed enrollment=%s code=%s", row.enrollment_id, code
                )
                _fail(AutomatedCertificateIssue.objects.filter(pk=row.pk), code, row.attempts)
    finally:
        invalidate_cdn(template, published)
    return issued


@register_handler(ISSUE_HANDLER)
def run_issue_job(context: JobContext, payload: JobPayload) -> None:
    project = (
        Project.objects.select_related("course__course").filter(pk=payload["project_id"]).first()
    )
    if project is None:
        return
    issue_chunk(project, lambda: renew_lease(context.job_id, context.lease_token))
    if due_rows(project).exists():
        with transaction.atomic():
            # Keyed by this job, so a retried job starts one successor, not two.
            dispatch_after_commit(
                ISSUE_HANDLER,
                f"certificates-issue:after:{context.job_id}",
                {"project_id": project.pk},
            )
        return
    send_new_certificate_notices(project)
