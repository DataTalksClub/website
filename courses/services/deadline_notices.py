"""Send the certificates issued by one automatic project closeout in one Relay batch."""

import re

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
from courses.services.launch_validation import serialize_rows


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


_KEY_RE = re.compile(r"^(?P<batch>deadline-certificates:\d+(?:-\d+)?):(?P<enrollment>\d+)$")


def send_new_certificate_notices(project: Project) -> None:
    """Send each issued certificate's notice once, in Relay batches keyed per project.

    A later run for the same project (a certificate issued after an earlier batch) uses a new
    batch generation, so Relay never replays the first batch's recipient set for it.
    """
    pending: dict[str, list[EmailDelivery]] = {}
    with transaction.atomic():
        # Two jobs finishing together must not plan the same batch from different rows.
        serialize_rows(Project.objects.filter(pk=project.pk))
        base = f"deadline-certificates:{project.pk}"
        issues = list(
            AutomatedCertificateIssue.objects.filter(
                project=project,
                state=AutomatedCertificateIssue.State.ISSUED,
                enrollment__certificate_url=F("certificate_url"),
            )
            .select_related("enrollment__student", "enrollment__course__course")
            .order_by("enrollment_id")
        )
        legacy_keys = {
            mail_idempotency_key("certificate-available", str(issue.enrollment_id))
            for issue in issues
        }
        existing = EmailDelivery.objects.filter(idempotency_key__startswith=base)
        recorded = {d.idempotency_key: d for d in existing}
        recorded.update(EmailDelivery.objects.in_bulk(legacy_keys, field_name="idempotency_key"))
        batch_of: dict[int, str] = {}
        for key in recorded:
            match = _KEY_RE.match(key)
            if match and match["batch"].startswith(base):
                batch_of[int(match["enrollment"])] = match["batch"]
        used = len(set(batch_of.values()))
        new_batch = base if used == 0 else f"{base}-{used + 1}"
        for issue in issues:
            if mail_idempotency_key("certificate-available", str(issue.enrollment_id)) in recorded:
                continue
            batch_key = batch_of.get(issue.enrollment_id, new_batch)
            delivery = recorded.get(f"{batch_key}:{issue.enrollment_id}")
            if delivery is None:
                delivery = _record_notice(issue, batch_key)
            if delivery is not None and delivery.state == EmailDelivery.State.PENDING:
                pending.setdefault(batch_key, []).append(delivery)
    for batch_key, deliveries in pending.items():
        submit_batch(build_batch(deliveries, idempotency_key=batch_key, name="Course certificates"))
