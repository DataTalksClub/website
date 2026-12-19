"""Send the certificates issued by one automatic project closeout in one Relay batch."""

from community_base.mail import send
from community_base.mail.batch import build_batch, submit_batch
from community_base.mail.models import EmailDelivery
from django.db import transaction
from django.db.models import F

from core.mail_required import checked_context
from course_management.mail_payloads import certificate_availability_urls, normalized_user_email
from course_management.package_mail import PURPOSE_CERTIFICATE_READY, mail_idempotency_key
from courses.models.certificate import AutomatedCertificateIssue
from courses.models.project import Project


def _record_notice(issue: AutomatedCertificateIssue, batch_key: str) -> EmailDelivery | None:
    enrollment = issue.enrollment
    email = normalized_user_email(enrollment.student)
    if not email:
        return None
    return send(
        purpose=PURPOSE_CERTIFICATE_READY,
        to=email,
        context=checked_context(
            PURPOSE_CERTIFICATE_READY,
            {
                "course_title": enrollment.course.title,
                "certificate_url": certificate_availability_urls(enrollment)[
                    "certificate_page_url"
                ],
            },
        ),
        idempotency_key=f"{batch_key}:{enrollment.pk}",
        category="email_course_updates",
        user=enrollment.student,
        enqueue=False,
    )


def send_new_certificate_notices(project: Project) -> None:
    batch_key = f"deadline-certificates:{project.pk}"
    issues = list(
        AutomatedCertificateIssue.objects.filter(
            project=project, enrollment__certificate_url=F("certificate_url")
        )
        .select_related("enrollment__student", "enrollment__course__course")
        .order_by("enrollment_id")
    )
    legacy_keys = {
        mail_idempotency_key("certificate-available", str(issue.enrollment_id)) for issue in issues
    }
    batch_keys = {f"{batch_key}:{issue.enrollment_id}" for issue in issues}
    recorded = EmailDelivery.objects.in_bulk(legacy_keys | batch_keys, field_name="idempotency_key")
    pending: list[EmailDelivery] = []
    with transaction.atomic():
        for issue in issues:
            if mail_idempotency_key("certificate-available", str(issue.enrollment_id)) in recorded:
                continue
            delivery = recorded.get(f"{batch_key}:{issue.enrollment_id}")
            if delivery is None:
                delivery = _record_notice(issue, batch_key)
            if delivery is not None and delivery.state == EmailDelivery.State.PENDING:
                pending.append(delivery)
    if pending:
        submit_batch(build_batch(pending, idempotency_key=batch_key, name="Course certificates"))
