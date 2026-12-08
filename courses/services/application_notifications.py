"""Operator and applicant notifications for application-style registration.

Applicant side (mirror of CMP intake 4d0452a8, ``application-approved`` /
``application-rejected``): an operator approve/reject decision emails the
applicant once per decision. Repeated decisions do not enqueue again; a
changed decision is a different purpose/key and sends anew.

Operator side (mirror of CMP's ``registration-digest-operator``, which
replaced its per-registration ``application-pending-operator`` notice): a
new application no longer emails the operators. Once per Europe/Berlin day,
from 09:00 local time, the scheduled ``courses.application-digest`` job sends
each operator one digest of the applications that arrived since the previous
digest, grouped by course with counts and one review link per course. An
empty period sends nothing. One ``ApplicationDigest`` row per day plus
per-day, per-recipient idempotency keys make re-runs send nothing new.

Operators are ``alexey@datatalks.club`` plus
``APPLICATION_NOTIFICATION_OPERATORS`` (normalized, deduplicated, default
always retained); open campaigns never appear in the digest. Transport is
the durable package mail path (``community_base.mail.send`` → Relay), so
every send is replay-safe by its idempotency key and Relay failures stay
loud (``MailError`` / ``MailConflict`` propagate; the ``cb_mail.deliver``
worker raises on transport failure). No ``fail_silently`` path exists here.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from zoneinfo import ZoneInfo

from community_base.mail.service import MailError
from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.dateformat import format as format_date

from course_management.mail_payloads import (
    registration_confirmation_course_context,
    registration_confirmation_urls,
    registration_email,
)
from course_management.package_mail import (
    PURPOSE_APPLICATION_APPROVED,
    PURPOSE_APPLICATION_DIGEST_OPERATOR,
    PURPOSE_APPLICATION_REJECTED,
    mail_idempotency_key,
    send_package_mail,
)

logger = logging.getLogger(__name__)

#: The operator address that is always retained, even when the configured
#: operator list is empty or omits it.
DEFAULT_OPERATOR_EMAIL = "alexey@datatalks.club"

#: Django setting (also ``APPLICATION_NOTIFICATION_OPERATORS`` env var, see
#: ``website/settings/base.py``) holding the extra operator recipients.
OPERATOR_SETTING_NAME = "APPLICATION_NOTIFICATION_OPERATORS"

APPLICATION_CATEGORY = "email_course_updates"

#: The digest goes out once per Europe/Berlin day from 09:00 local time, the
#: CMP ``registration-digest-operator`` cadence.
DIGEST_TIMEZONE = ZoneInfo("Europe/Berlin")
DIGEST_SEND_HOUR = 9
#: The first digest (no earlier row) looks back one day, like CMP's window.
DIGEST_FIRST_WINDOW = timedelta(hours=24)
#: Each window starts this much before the previous one ended, so an
#: application whose transaction committed just after the previous digest
#: read the table is still picked up; the previous digest's
#: ``application_ids`` keep the overlap from repeating anything.
DIGEST_WINDOW_OVERLAP = timedelta(minutes=30)


def normalize_operator_email(value) -> str:
    return str(value or "").strip().lower()


def operator_recipients() -> list[str]:
    """Operator recipients: default plus configured, normalized and deduplicated."""

    configured = getattr(settings, OPERATOR_SETTING_NAME, None) or []
    if isinstance(configured, str):
        configured = configured.split(",")
    recipients: list[str] = []
    for candidate in [DEFAULT_OPERATOR_EMAIL, *configured]:
        normalized = normalize_operator_email(candidate)
        if normalized and normalized not in recipients:
            recipients.append(normalized)
    return recipients


def application_review_url(campaign) -> str:
    """Absolute operator link to the campaign's pending-review queue."""

    from course_management.public_urls import public_route_url

    base = public_route_url(
        "studio_courses_campaign_registrations",
        {"campaign_slug": campaign.slug},
    )
    return f"{base}?status=pending"


def digest_day(now=None):
    return timezone.localtime(now or timezone.now(), DIGEST_TIMEZONE).date()


def digest_due(now=None) -> bool:
    """True from 09:00 Berlin until today's digest is recorded (sent or skipped)."""

    from courses.models import ApplicationDigest

    local = timezone.localtime(now or timezone.now(), DIGEST_TIMEZONE)
    if local.hour < DIGEST_SEND_HOUR:
        return False
    return not ApplicationDigest.objects.filter(date=local.date()).exists()


def digest_window(now):
    """``(start, end, already_included_ids)`` for a digest taken at ``now``."""

    from courses.models import ApplicationDigest

    previous = ApplicationDigest.objects.filter(window_end__lte=now).order_by("-window_end").first()
    if previous is None:
        return now - DIGEST_FIRST_WINDOW, now, set()
    start = previous.window_end - DIGEST_WINDOW_OVERLAP
    return start, now, set(previous.application_ids or [])


def collect_new_applications(start, end, exclude_ids=()):
    """Pending registrations on approval campaigns created in ``[start, end)``.

    An application an operator already decided before the digest runs needs
    no review and is left out.
    """

    from courses.models import CourseRegistration

    return list(
        CourseRegistration.objects.filter(
            campaign__requires_approval=True,
            status=CourseRegistration.Status.PENDING,
            created_at__gte=start,
            created_at__lt=end,
        )
        .exclude(pk__in=list(exclude_ids))
        .select_related("campaign", "course", "campaign__current_course")
        .order_by("created_at", "pk")
    )


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    return f"{count} {singular if count == 1 else (plural or singular + 's')}"


def _unconfirmed_label(count: int) -> str:
    if not count:
        return ""
    verb = "has" if count == 1 else "have"
    return f"{_plural(count, 'applicant')} {verb} not confirmed their email yet"


def group_applications(registrations) -> list[dict]:
    """One group per campaign (one review queue), in first-arrival order.

    The heading is the course title, or the campaign title when the campaign
    has no course, never both: the old per-application notice repeated it.
    """

    from courses.models import CourseRegistration

    groups: dict[int, dict] = {}
    campaigns = {}
    for registration in registrations:
        campaign = registration.campaign
        group = groups.get(campaign.pk)
        if group is None:
            course = registration.course or campaign.current_course
            title = registration_confirmation_course_context(course)["course_title"]
            group = {
                "title": title or campaign.title,
                "review_url": application_review_url(campaign),
                "new_count": 0,
                "unconfirmed_count": 0,
            }
            groups[campaign.pk] = group
            campaigns[campaign.pk] = campaign
        group["new_count"] += 1
        group["unconfirmed_count"] += int(not registration.email_confirmed)
    for campaign_pk, group in groups.items():
        pending_total = CourseRegistration.objects.filter(
            campaign=campaigns[campaign_pk],
            status=CourseRegistration.Status.PENDING,
        ).count()
        group["pending_total"] = pending_total
        group["new_label"] = _plural(group["new_count"], "new application")
        group["pending_label"] = _plural(pending_total, "application")
        group["unconfirmed_label"] = _unconfirmed_label(group["unconfirmed_count"])
    return list(groups.values())


def _period_label(start, end) -> str:
    local_start = timezone.localtime(start, DIGEST_TIMEZONE)
    local_end = timezone.localtime(end, DIGEST_TIMEZONE)
    return f"{format_date(local_start, 'M j, H:i')} to {format_date(local_end, 'M j, H:i')}"


def digest_context(registrations, start, end) -> dict:
    """The send context shared by every recipient (no applicant personal data)."""

    groups = group_applications(registrations)
    return {
        "application_count_label": _plural(len(registrations), "new application"),
        "period_label": _period_label(start, end),
        "digest_courses": groups,
    }


def _recipient_user(email: str):
    from django.contrib.auth import get_user_model

    return get_user_model().objects.filter(email__iexact=email).order_by("pk").first()


def recipient_name(user) -> str:
    """The greeting name of an operator's site account; empty when unknown."""

    if user is None:
        return ""
    return (user.get_full_name() or user.first_name or "").strip()


def digest_idempotency_key(day, recipient: str) -> str:
    return mail_idempotency_key("application-digest-operator", day.isoformat(), recipient)


def _validate_recipients(recipients) -> None:
    # Fail the whole digest before queueing anything: the same recipient
    # rule ``community_base.mail.send`` enforces, checked up front so one
    # bad address can neither half-notify nor fail silently.
    for recipient in recipients:
        if not recipient or len(recipient) > 254 or "@" not in recipient:
            raise MailError(f"invalid operator recipient for application digest: {recipient!r}")


def send_application_digest(now=None):
    """Queue today's operator digest of new applications, at most once per day.

    Returns the day's new ``ApplicationDigest`` row, or ``None`` when the day
    already has one (nothing is queued again). An empty period records
    ``skipped_empty`` and sends nothing. The row and the durable deliveries
    commit together, so a failure records nothing and the next run retries.
    """

    from courses.models import ApplicationDigest

    moment = now or timezone.now()
    day = digest_day(moment)
    recipients = operator_recipients()
    _validate_recipients(recipients)
    try:
        with transaction.atomic():
            if ApplicationDigest.objects.filter(date=day).exists():
                return None
            start, end, included = digest_window(moment)
            registrations = collect_new_applications(start, end, included)
            groups_context = digest_context(registrations, start, end) if registrations else {}
            digest = ApplicationDigest.objects.create(
                date=day,
                status=(
                    ApplicationDigest.Status.SENT
                    if registrations
                    else ApplicationDigest.Status.SKIPPED_EMPTY
                ),
                window_start=start,
                window_end=end,
                application_count=len(registrations),
                course_count=len(groups_context.get("digest_courses", [])),
                application_ids=[registration.pk for registration in registrations],
                recipient_count=len(recipients) if registrations else 0,
            )
            for recipient in recipients if registrations else []:
                user = _recipient_user(recipient)
                send_package_mail(
                    purpose=PURPOSE_APPLICATION_DIGEST_OPERATOR,
                    to=recipient,
                    context={**groups_context, "recipient_name": recipient_name(user)},
                    idempotency_key=digest_idempotency_key(day, recipient),
                    # Operational staff mail: no opt-out category, so an
                    # operator's newsletter preference never hides it.
                    category="",
                    user=user,
                )
    except IntegrityError:
        # A concurrent run recorded the day first; it owns the send.
        return None
    logger.info(
        "application digest %s (%s): %d application(s) across %d course(s) to %d recipient(s)",
        day,
        digest.status,
        digest.application_count,
        digest.course_count,
        digest.recipient_count,
    )
    return digest


def send_scheduled_application_digest(now=None):
    """The scheduled hook: send only once 09:00 Berlin has passed today."""

    moment = now or timezone.now()
    if not digest_due(moment):
        return None
    return send_application_digest(now=moment)


def notify_application_approved(registration):
    """Email the applicant about an approval decision, once per decision."""

    from course_management.public_urls import public_route_url

    campaign = registration.campaign
    course = registration.course or campaign.current_course
    urls = registration_confirmation_urls(campaign, course)
    course_context = registration_confirmation_course_context(course)
    course_title = course_context["course_title"] or campaign.title
    return send_package_mail(
        purpose=PURPOSE_APPLICATION_APPROVED,
        to=registration_email(registration),
        context={
            "applicant_email": registration_email(registration),
            "course_title": course_title,
            "course_url": urls["course_url"] or urls["registration_url"],
            "login_url": public_route_url("login"),
        },
        idempotency_key=mail_idempotency_key(
            "application-approved",
            str(registration.pk),
        ),
        category=APPLICATION_CATEGORY,
        user=registration.user,
    )


def notify_application_rejected(registration):
    """Email the applicant about a rejection decision, once per decision."""

    campaign = registration.campaign
    course = registration.course or campaign.current_course
    course_context = registration_confirmation_course_context(course)
    course_title = course_context["course_title"] or campaign.title
    return send_package_mail(
        purpose=PURPOSE_APPLICATION_REJECTED,
        to=registration_email(registration),
        context={
            "course_title": course_title,
        },
        idempotency_key=mail_idempotency_key(
            "application-rejected",
            str(registration.pk),
        ),
        category=APPLICATION_CATEGORY,
        user=registration.user,
    )


_DECISION_SENDERS = {
    "approved": notify_application_approved,
    "rejected": notify_application_rejected,
}


@transaction.atomic
def review_registration(registration, decision):
    """Apply an operator approve/reject decision and notify the applicant.

    The status change and the applicant notification commit together, so a
    rollback sends nothing. Repeating the same decision replays the
    original delivery instead of sending twice; changing the decision
    sends under the other purpose/key. Returns
    ``(registration, decision_changed, delivery)``.
    """

    from courses.models.cohort import CourseRegistration

    valid = {
        CourseRegistration.Status.APPROVED,
        CourseRegistration.Status.REJECTED,
    }
    if decision not in valid:
        raise ValueError(f"decision must be approved or rejected, got {decision!r}")
    # Same FOR UPDATE/outer-join constraint as the confirmation flow:
    # never ``select_related("course")`` on a locked query; ``campaign``
    # is non-nullable and stays prefetched.
    locked = (
        CourseRegistration.objects.select_for_update()
        .select_related("campaign")
        .get(pk=registration.pk)
    )
    changed = locked.status != decision
    if changed:
        locked.status = decision
        locked.save(update_fields=["status", "updated_at"])
    sender = _DECISION_SENDERS[decision]
    delivery = sender(locked)
    if decision == CourseRegistration.Status.APPROVED:
        from event_registrants.signup_events import queue_signup_events

        queue_signup_events(locked, stage="approved")
    logger.info(
        "application %s reviewed as %s (changed=%s)",
        locked.pk,
        decision,
        changed,
    )
    return locked, changed, delivery
