from dataclasses import dataclass
from functools import partial
from typing import Any

from community_base.jobs import dispatch
from community_base.jobs.models import JobIntent
from community_base.jobs.registry import get_handler, validate_payload
from community_base.kernel.conf import get
from community_base.kernel.context import current_context
from community_base.kernel.hooks import resolve
from community_base.mail.idempotency import IDEMPOTENCY_PATTERN
from community_base.mail.models import EmailDelivery
from community_base.mail.service import (
    MailError,
    _context_hash,
    _preference_decision,
    _template_version,
    _validate_identifier,
)
from django.db import connection, transaction
from django.db.models import Subquery, Value
from django.db.models.functions import Coalesce
from django.http import HttpRequest
from django.urls import reverse
from django.utils import timezone

from core.mail_required import checked_context
from core.models import MailTemplatePublication
from course_management.package_mail import mail_idempotency_key, send_package_mail
from courses.models.cohort import Cohort, User
from courses.models.project import Project, ProjectSubmission
from courses.services.project_form_adapter import insert_from, insert_sql
from courses.views.project_confirmation_context import (
    ProjectConfirmationData,
    project_confirmation_context,
)
from courses.views.submission_formatting import (
    build_account_settings_url,
    request_base_url,
)
from courses.views.url_utils import absolute_url_with_fallback, canonical_cohort_url_kwargs


@dataclass(frozen=True)
class ProjectConfirmationEmailData:
    user: User
    course: Cohort
    project: Project
    submission: ProjectSubmission
    update_url: str


def build_project_update_url(
    request: HttpRequest,
    course: Cohort,
    project: Project,
) -> str:
    path = reverse(
        "cohort_project",
        kwargs={
            **canonical_cohort_url_kwargs(course),
            "project_slug": project.slug,
        },
    )
    return absolute_url_with_fallback(request, path, label="project")


def send_project_confirmation_email(data: ProjectConfirmationEmailData) -> None:
    if not data.user.email:
        return

    send_package_mail(
        purpose="project-submission-confirmation",
        to=data.user.email,
        context=project_confirmation_payload_context(data),
        idempotency_key=project_confirmation_idempotency_key(
            data.submission,
        ),
        category="submission-results",
        user=data.user,
    )


def project_confirmation_payload_context(
    data: ProjectConfirmationEmailData,
) -> dict:
    base_url = request_base_url(data.update_url)
    profile_url = build_account_settings_url(base_url)
    context_data = ProjectConfirmationData(
        course=data.course,
        project=data.project,
        submission=data.submission,
        update_url=data.update_url,
        profile_url=profile_url,
    )
    context = project_confirmation_context(context_data)
    return context


def project_confirmation_idempotency_key(
    submission: ProjectSubmission,
) -> str:
    """The replay boundary for one saved project submission.

    Built through the shared sanitizer for the reason spelled out on
    ``homework_confirmation_idempotency_key``: an aware ``isoformat()``
    carries a ``+`` the package's key pattern refuses.
    """

    return mail_idempotency_key(
        "project-submission",
        str(submission.id),
        submission.submitted_at.isoformat(),
    )


DELIVER_HANDLER = "cb_mail.deliver"


@dataclass(frozen=True)
class ProjectSubmissionMail:
    purpose: str
    to: str
    context: dict[str, Any]
    idempotency_key: str
    category: str


def _delivery(mail: ProjectSubmissionMail, user) -> EmailDelivery:
    _validate_identifier("purpose", mail.purpose, 128)
    if not mail.to or len(mail.to) > 254 or "@" not in mail.to:
        raise MailError("invalid recipient")
    if not IDEMPOTENCY_PATTERN.fullmatch(mail.idempotency_key):
        raise MailError("invalid mail idempotency key")
    resolver = get("MAIL_PREFERENCE_RESOLVER")
    resolver = resolve(resolver) if isinstance(resolver, str) else resolver
    allowed, reason = _preference_decision(
        resolver(purpose=mail.purpose, category=mail.category, to=mail.to, user=user)
    )
    delivery = EmailDelivery(
        purpose=mail.purpose,
        recipient_email=mail.to,
        recipient_user=user,
        template_key=mail.purpose,
        category=mail.category,
        idempotency_key=mail.idempotency_key,
        context_hash=_context_hash(checked_context(mail.purpose, mail.context)),
        context_data=mail.context,
        state=EmailDelivery.State.PENDING if allowed else EmailDelivery.State.SUPPRESSED,
        reason_code="" if allowed else reason,
    )
    if get("MAIL_TEMPLATE_VERSION_RESOLVER") == "core.mail_templates.published_version":
        publication = MailTemplatePublication.objects.filter(key=mail.purpose).values("version")[:1]
        delivery.template_version = Coalesce(Subquery(publication), Value(1))
    else:
        delivery.template_version = _template_version(mail.purpose)
    return delivery


def _job(delivery: EmailDelivery) -> JobIntent:
    get_handler(DELIVER_HANDLER)
    payload = validate_payload({"delivery_id": str(delivery.pk)})
    return JobIntent(
        handler=DELIVER_HANDLER,
        key_hash=dispatch.hash_key(f"mail:{delivery.idempotency_key}"),
        payload=payload,
        payload_hash=dispatch.hash_payload(payload),
        available_at=timezone.now(),
        correlation_id=current_context().correlation_id or "",
    )


def queue_project_submission_mail(messages: list[ProjectSubmissionMail], user) -> None:
    """Insert at most one enrollment and one submission confirmation in one statement.

    Each delivery references its own durable job. Jobs depend on their
    delivery's RETURNING row, so a replay never inserts a second job. A
    replay goes through the package's immutable-field conflict checks.
    """
    if not messages:
        return
    statements, params, inserted, jobs = [], [], [], []
    for index, mail in enumerate(messages):
        delivery = _delivery(mail, user)
        job = _job(delivery) if delivery.state == EmailDelivery.State.PENDING else None
        if job is not None:
            delivery.job = job
        delivery_sql, delivery_params = insert_sql(delivery, include_pk=True)
        name = f"delivery_{index}"
        statements.append(
            f'{name} AS ({delivery_sql} ON CONFLICT ("idempotency_key") DO NOTHING RETURNING "id")'
        )
        params.extend(delivery_params)
        inserted.append(f'(SELECT "id" FROM {name})')
        jobs.append(job)
        if job is not None:
            job_sql, job_params = insert_sql(job, include_pk=True)
            statements.append(f"job_{index} AS ({insert_from(job_sql, name)})")
            params.extend(job_params)

    with connection.cursor() as cursor:
        cursor.execute(f"WITH {', '.join(statements)} SELECT {', '.join(inserted)}", params)
        result = cursor.fetchone()

    for mail, delivery_id, job in zip(messages, result, jobs, strict=True):
        if delivery_id is None:
            send_package_mail(
                purpose=mail.purpose,
                to=mail.to,
                context=mail.context,
                idempotency_key=mail.idempotency_key,
                category=mail.category,
                user=user,
            )
        elif job is not None:
            transaction.on_commit(partial(dispatch._best_effort_submit, job.pk), robust=True)
