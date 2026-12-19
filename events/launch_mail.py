"""A durable transactional email batch for one occurrence's YouTube launch."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from community_base.events.audiences import occurrence_invitation_exclusions
from community_base.events.models import Event, EventRegistration, SeriesOccurrenceOptOut
from community_base.events.registration import SERIES_ENROLLMENT_OCCURRENCE, SERIES_SEAT_SOURCE
from community_base.jobs import dispatch_after_commit
from community_base.jobs.models import JobIntent
from community_base.jobs.registry import JobContext, JobPayload, register_handler
from community_base.jobs.runner import PermanentJobError, RetryableJobError, renew_lease
from community_base.kernel.access import can_access
from community_base.kernel.conf import get
from community_base.mail import send
from community_base.mail.batch import build_batch, submit_batch
from community_base.mail.models import EmailDelivery
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from accounts.models import User
from core.mail_context import site_url
from core.mail_required import checked_context
from core.models import MailTemplatePublication
from course_management.mail_preferences import resolve_mail_preference
from event_registrants.models import CohortSignupEvents
from event_registrants.registrant_mail import event_page_url, is_imported
from event_registrants.sender import mail_sender_kwargs
from event_registrants.signup_events import SEAT_SOURCE
from events.cohorts import QnaLink, cohort_link
from events.lifecycle import has_ended, is_published
from events.registration_rules import is_gated
from events.series_mail import _cohort_event_visible, _course_recipients, _member_key

PURPOSE = "event-launch"
CATEGORY = "events"
HANDLER = "events.dtc_launch_mail_batch"


@dataclass(frozen=True)
class LaunchRecipient:
    user: User | None
    course_invitee: bool = False


def _valid_email(value: str) -> bool:
    try:
        validate_email(value)
    except ValidationError:
        return False
    return True


def launch_available(event: Event) -> bool:
    return bool(
        event.public_id
        and is_published(event)
        and event.platform != "in_person"
        and not has_ended(event.start_datetime, event.end_datetime)
    )


def _can_receive(event: Event, user: User | None) -> bool:
    return bool(
        (user is None or user.is_active)
        and can_access(user, event)
        and (event.event_series_id is None or can_access(user, event.event_series))
    )


def launch_recipients(event: Event) -> dict[str, LaunchRecipient]:
    """Union confirmed seats and confirmed learners in this occurrence's linked course cohort."""
    recipients = {}
    series = event.event_series
    skipped = list(
        SeriesOccurrenceOptOut.objects.filter(event=event).values_list("user_id", "user__email")
    )
    skipped_users = {user_id for user_id, _ in skipped}
    skipped_emails = {email.strip().lower() for _, email in skipped if email}
    standing_ids = (
        set(series.series_registrations.values_list("user_id", flat=True))
        if series and series.is_active
        else set()
    )
    seats = EventRegistration.objects.filter(
        event=event,
        status__in=(EventRegistration.Status.CONFIRMED, EventRegistration.Status.ATTENDED),
    ).select_related("user")
    for seat in seats:
        email = seat.normalized_email.strip().lower()
        user = seat.user
        if (
            not _valid_email(email)
            or email in skipped_emails
            or seat.user_id in skipped_users
            or not _can_receive(event, user)
            or is_imported(seat)
        ):
            continue
        if user is not None and (user.email or "").strip().lower() != email:
            continue
        source = seat.acquisition_metadata or {}
        if source.get("source") == SERIES_SEAT_SOURCE and (
            source.get("series_id") != event.event_series_id
            or (
                source.get("series_enrollment") == SERIES_ENROLLMENT_OCCURRENCE
                and seat.user_id not in standing_ids
            )
        ):
            continue
        recipients[email] = LaunchRecipient(
            user, course_invitee=source.get("source") == SEAT_SOURCE
        )

    if is_gated(event) or (series and (not series.is_active or not _cohort_event_visible(event))):
        return recipients
    preferred_cohort = cohort_link(event)
    if preferred_cohort is not None:
        cohort_ids = [preferred_cohort.cohort_id]
    else:
        links = Q(kickoff_event=event)
        if series is not None:
            links |= Q(event_series=series)
        cohort_ids = list(
            CohortSignupEvents.objects.filter(links).values_list("cohort_id", flat=True)
        )
    if not cohort_ids:
        return recipients

    covered_emails, covered_users = occurrence_invitation_exclusions(event)
    for cohort_id in cohort_ids:
        for email, user in _course_recipients(cohort_id).items():
            if (
                email not in covered_emails
                and _valid_email(email)
                and getattr(user, "pk", None) not in covered_users
                and _can_receive(event, user)
                and (email not in recipients or recipients[email].user is None)
            ):
                recipients[email] = LaunchRecipient(user, course_invitee=True)
    return recipients


def _preference(email: str, recipient: LaunchRecipient):
    categories = (CATEGORY, "course-updates") if recipient.course_invitee else (CATEGORY,)
    for category in categories:
        outcome = resolve_mail_preference(
            purpose=PURPOSE, category=category, to=email, user=recipient.user
        )
        if outcome is not True:
            return outcome
    return True


def _batch_key(event_id: int, stream_ref: str, sequence: int) -> str:
    return f"{PURPOSE}:{event_id}:{sequence}:{stream_ref}"


def _latest_launch(event_id: int) -> JobIntent | None:
    return (
        JobIntent.objects.filter(handler=HANDLER, payload__event_id=event_id)
        .order_by("-created_at", "-pk")
        .first()
    )


@dataclass(frozen=True)
class LaunchResult:
    job_id: UUID
    stream_url: str
    repeat: bool
    pending: int
    provider_accepted: int
    suppressed: int
    failed: int
    preparing: bool
    batch_failed: bool


def queue_launch_mail(event: Event) -> LaunchResult:
    """Write the durable batch intent in the same transaction as the stream."""
    from event_qna.models import EventQnaSession
    from events.admin_services import EventAdminError
    from events.cohorts import resolve_qna_room

    stream_url = event.location
    stream_ref = _member_key(stream_url)
    latest = _latest_launch(event.pk)
    if latest is not None and latest.payload["stream_ref"] == stream_ref:
        return _launch_result(latest, stream_url, repeat=True)
    room = resolve_qna_room(event)
    if room is None or room.session.state != EventQnaSession.State.OPEN:
        raise EventAdminError("Open the on-site Q&A before emailing attendees.")
    key = _batch_key(event.pk, stream_ref, event.ics_sequence)
    job, created = dispatch_after_commit(
        HANDLER,
        key,
        {"event_id": event.pk, "stream_ref": stream_ref, "sequence": event.ics_sequence},
    )
    return _launch_result(job, stream_url, repeat=not created)


def _launch_result(job: JobIntent, stream_url: str, *, repeat: bool) -> LaunchResult:
    states = Counter(EmailDelivery.objects.filter(job=job).values_list("state", flat=True))
    pending = states[EmailDelivery.State.PENDING]
    failed = sum(
        states[state]
        for state in (
            EmailDelivery.State.DEAD,
            EmailDelivery.State.HARD_BOUNCED,
            EmailDelivery.State.COMPLAINED,
        )
    )
    if job.status == job.Status.DEAD:
        failed += pending
        pending = 0
    suppressed = states[EmailDelivery.State.SUPPRESSED]
    return LaunchResult(
        job_id=job.pk,
        stream_url=stream_url,
        repeat=repeat,
        pending=pending,
        provider_accepted=states.total() - pending - suppressed - failed,
        suppressed=suppressed,
        failed=failed,
        preparing=not states and job.status not in job.TERMINAL_STATUSES,
        batch_failed=not states and job.status == job.Status.DEAD,
    )


@transaction.atomic
def _prepare_deliveries(
    context: JobContext,
    event: Event,
    key: str,
    eligible: dict[str, LaunchRecipient],
    link_for: Callable[[User | None], QnaLink | None],
) -> None:
    """Materialize many recipients off the web request, once per durable batch."""
    if not renew_lease(context.job_id, context.lease_token):
        return
    if EmailDelivery.objects.filter(job_id=context.job_id).exists():
        return
    # Same approved sender used by the existing series batch. The transient
    # submission contract has no per-recipient transport options.
    sender = mail_sender_kwargs(event).get("sender")
    page_url = event_page_url(event)
    deliveries = []
    blocked = defaultdict(list)
    for email, recipient in eligible.items():
        room = link_for(recipient.user)
        if room is None:
            raise PermanentJobError("event_launch_qna_unavailable")
        delivery = send(
            PURPOSE,
            email,
            checked_context(
                PURPOSE,
                {
                    "event_title": event.title,
                    "event_url": page_url,
                    "stream_url": event.location,
                    "qna_url": f"{site_url()}{room.path}",
                },
            ),
            f"{key}:{_member_key(email)}",
            category=CATEGORY,
            user=recipient.user,
            related=event,
            sender=sender,
            enqueue=False,
        )
        deliveries.append(delivery.pk)
        preference = _preference(email, recipient)
        if delivery.state == EmailDelivery.State.PENDING and preference is not True:
            blocked[preference].append(delivery.pk)
    EmailDelivery.objects.filter(pk__in=deliveries).update(job_id=context.job_id)
    for reason, ids in blocked.items():
        _suppress(context, ids, reason)


def _suppress(context: JobContext, ids: list, reason: str) -> None:
    EmailDelivery.objects.filter(
        pk__in=ids,
        job_id=context.job_id,
        job__lease_token=context.lease_token,
        state=EmailDelivery.State.PENDING,
    ).update(state=EmailDelivery.State.SUPPRESSED, reason_code=reason, updated_at=timezone.now())


def recover_launches_from_old_workers() -> None:
    """Recover launch and calendar jobs an old worker did not recognize."""
    from event_registrants.registrant_mail import STREAM_CALENDAR_HANDLER

    now = timezone.now()
    JobIntent.objects.filter(
        handler__in=(HANDLER, STREAM_CALENDAR_HANDLER),
        status=JobIntent.Status.DEAD,
        last_error="unknown_handler",
    ).update(
        status=JobIntent.Status.PENDING,
        attempts=0,
        last_error="",
        available_at=now,
        updated_at=now,
    )


def _current_launch(context: JobContext, event_id: int, stream_ref: str) -> Event | None:
    event = Event.objects.select_related("event_series").filter(pk=event_id).first()
    latest = _latest_launch(event_id)
    if (
        event is not None
        and launch_available(event)
        and event.platform == "custom"
        and _member_key(event.location) == stream_ref
        and latest is not None
        and latest.pk == context.job_id
        and latest.lease_token == context.lease_token
    ):
        return event
    return None


@register_handler(HANDLER)
def submit_launch_mail(context: JobContext, payload: JobPayload) -> None:
    """One Relay transient submission, with stable batch and member keys on retry."""
    from events.cohorts import attendee_qna_links_for

    event_id = payload.get("event_id")
    stream_ref = payload.get("stream_ref")
    sequence = payload.get("sequence")
    if type(event_id) is not int or not isinstance(stream_ref, str) or type(sequence) is not int:
        raise PermanentJobError("invalid_dtc_launch_mail_payload")
    deliveries = EmailDelivery.objects.filter(
        job_id=context.job_id, state=EmailDelivery.State.PENDING
    ).order_by("idempotency_key")
    event = _current_launch(context, event_id, stream_ref)
    if event is None:
        _suppress(context, list(deliveries.values_list("pk", flat=True)), "event_launch_superseded")
        return
    eligible = launch_recipients(event)
    if (
        eligible
        and get("MAIL_BACKEND") == "relay"
        and not MailTemplatePublication.objects.filter(key=PURPOSE).exists()
    ):
        raise RetryableJobError("event_launch_template_not_published")
    link_for = attendee_qna_links_for(event)
    key = _batch_key(event_id, stream_ref, sequence)
    _prepare_deliveries(context, event, key, eligible, link_for)

    # A large cohort can take time to prepare. Check the occurrence again
    # after releasing the preparation transaction and before submitting.
    event = _current_launch(context, event_id, stream_ref)
    if event is None:
        _suppress(context, list(deliveries.values_list("pk", flat=True)), "event_launch_superseded")
        return
    eligible = launch_recipients(event)
    link_for = attendee_qna_links_for(event)
    pending = []
    suppressed = defaultdict(list)
    for delivery in deliveries.select_related("recipient_user"):
        recipient = eligible.get(delivery.recipient_email)
        if recipient is None or getattr(recipient.user, "pk", None) != delivery.recipient_user_id:
            suppressed["recipient_no_longer_eligible"].append(delivery.pk)
            continue
        room = link_for(recipient.user)
        if room is None or f"{site_url()}{room.path}" != delivery.context_data["qna_url"]:
            suppressed["qna_destination_changed"].append(delivery.pk)
            continue
        preference = _preference(delivery.recipient_email, recipient)
        if preference is True:
            pending.append(delivery)
        else:
            suppressed[preference].append(delivery.pk)
    for reason, ids in suppressed.items():
        _suppress(context, ids, reason)
    if pending:
        batch = build_batch(pending, idempotency_key=key, name=f"{event.title} / {PURPOSE}")
        if not renew_lease(context.job_id, context.lease_token):
            return
        if _current_launch(context, event_id, stream_ref) is None:
            _suppress(context, [delivery.pk for delivery in pending], "event_launch_superseded")
            return
        submit_batch(batch)
