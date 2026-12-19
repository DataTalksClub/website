"""Transactional mail for standing subscribers and newly added cohort sessions."""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from community_base.events.audiences import (
    INVITE_AUDIENCES_HANDLER,
    AudienceRecipient,
    SeriesAudience,
    occurrence_invitation_exclusions,
)
from community_base.events.models import (
    VISIBILITY_HIDDEN,
    Event,
    EventAudienceInvitation,
    EventRegistration,
    EventSeries,
    SeriesRegistration,
)
from community_base.events.registration import SERIES_ENROLLMENT_OCCURRENCE, SERIES_SEAT_SOURCE
from community_base.jobs import dispatch_after_commit
from community_base.jobs.dispatch import hash_key
from community_base.jobs.models import JobIntent
from community_base.jobs.registry import JobContext, JobPayload, register_handler
from community_base.jobs.runner import PermanentJobError
from community_base.kernel.access import can_access
from community_base.mail import send
from community_base.mail.batch import build_batch, submit_batch
from community_base.mail.models import EmailDelivery
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Upper
from django.utils import timezone

from accounts.models import User
from core.mail_context import site_url
from core.mail_required import checked_context
from course_management.mail_preferences import resolve_mail_preference
from course_management.package_mail import send_package_mail
from courses.models import CourseRegistration
from event_registrants.models import CohortSignupEvents
from event_registrants.registrant_mail import (
    CONFIRMED_PURPOSE,
    DEFAULT_TIMEZONE,
    apply_live_event_links,
    event_page_url,
    event_when,
)
from event_registrants.sender import mail_sender_kwargs
from event_registrants.signup_events import HANDLER as COHORT_SIGNUP_HANDLER
from events.cohorts import cohort_link
from events.lifecycle import UPCOMING, derived_status

SERIES_REGISTERED = "series-registration-confirmed"
SERIES_SESSION_ADDED = "series-session-added"
COHORT_SESSION_INVITATION = "cohort-session-invitation"
BATCH_HANDLER = "events.dtc_series_mail_batch"
CATEGORIES = {SERIES_SESSION_ADDED: "events", COHORT_SESSION_INVITATION: "course-updates"}


@dataclass(frozen=True)
class _Recipient:
    email: str
    context: dict
    user: User | None
    invitation: EventAudienceInvitation | None = None


def send_series_registration(
    sender, *, series, user, standing, confirmation_queued=False, **kwargs
):
    """Queue the standing confirmation; the worker sends it (intake series-register-post-deep).

    The one-click POST queues the durable intent with the standing. Signals
    from other enrollment paths still need to queue it here. The worker
    sends the confirmation asynchronously once per standing.
    """

    from django.db import transaction

    del sender, kwargs
    if confirmation_queued:
        return
    with transaction.atomic():
        queue_series_confirmation(standing_id=standing.pk, series_id=series.pk, user_id=user.pk)


SERIES_CONFIRMED_HANDLER = "events.series_registration_confirmed"


def queue_series_confirmation(*, standing_id: int, series_id: int, user_id: int) -> bool:
    """Durably queue one series confirmation mail in a single primary statement."""

    from courses.services.registration_flow import insert_job_intent_once

    return insert_job_intent_once(
        SERIES_CONFIRMED_HANDLER,
        f"{SERIES_REGISTERED}:{standing_id}",
        {
            "standing_id": standing_id,
            "series_id": series_id,
            "user_id": user_id,
        },
        max_attempts=5,
    )


def series_confirmation_job(context: JobContext, payload: JobPayload) -> str:
    """Send the queued series registration confirmation when the standing holds."""

    from community_base.events.models import EventRegistration, SeriesRegistration
    from community_base.jobs.runner import PermanentJobError
    from django.db import transaction

    from core.page_cache import note_model_write

    del context
    standing_id = payload.get("standing_id")
    if (
        type(standing_id) is not int
        or isinstance(standing_id, bool)
        or type(payload.get("series_id")) is not int
        or type(payload.get("user_id")) is not int
    ):
        raise PermanentJobError("invalid_series_confirmation_payload")
    with transaction.atomic():
        # The request deferred its count mark here (intake series-register-post-deep).
        note_model_write(EventRegistration)
        standing = (
            SeriesRegistration.objects.select_related("series", "user")
            .filter(pk=standing_id)
            .first()
        )
        if standing is None:
            return "standing_gone"
        series = standing.series
        user = standing.user
        email = (user.email or "").strip().lower() if user is not None else ""
        if not email or user is None or not user.is_active:
            return "skipped"
        send_package_mail(
            purpose=SERIES_REGISTERED,
            to=email,
            context={
                "series_name": series.name,
                "series_url": f"{site_url()}/events/series/{series.slug}",
            },
            idempotency_key=f"{SERIES_REGISTERED}:{standing.pk}",
            category="events",
            user=user,
        )
    return "queued"


def _cohort_registrations(cohort_id: int):
    # A campaign can move on to another cohort. Only the signup's own
    # cohort identifies the learners invited to this session.
    return (
        CourseRegistration.objects.filter(
            course_id=cohort_id,
            status=CourseRegistration.Status.APPROVED,
            email_confirmed=True,
        )
        .filter(Q(user__isnull=True) | Q(user__is_active=True))
        .select_related("user")
        .order_by("pk")
    )


def _course_recipients(cohort_id: int, *, joined_at=None):
    signups = _cohort_registrations(cohort_id)
    if joined_at is not None:
        signups = signups.filter(
            Q(email_confirmation_confirmed_at__isnull=True)
            | Q(email_confirmation_confirmed_at__lte=joined_at),
            created_at__lte=joined_at,
        )
    signups = list(signups)
    first_signup_jobs: dict[int, datetime] = {}
    if joined_at is not None and signups:
        # A signup approved after this occurrence joined is handled by the
        # usual signup seat job, even when the invitation worker runs first.
        jobs = JobIntent.objects.filter(
            handler=COHORT_SIGNUP_HANDLER,
            payload__registration_id__in=[signup.pk for signup in signups],
        ).order_by("created_at")
        for signup_id, created_at in jobs.values_list("payload__registration_id", "created_at"):
            first_signup_jobs.setdefault(signup_id, created_at)

    recipients: dict[str, User | None] = {}
    for signup in signups:
        if joined_at is not None and first_signup_jobs.get(signup.pk, joined_at) > joined_at:
            continue
        email = (signup.email_normalized or signup.email or "").strip().lower()
        if not email:
            continue
        # The verified address on the registration is the destination. Do
        # not confer the linked account's event access on a different address.
        user = signup.user
        if user is not None and (user.email or "").strip().lower() != email:
            continue
        if email not in recipients or recipients[email] is None:
            recipients[email] = user
    accountless = {email.upper() for email, user in recipients.items() if user is None}
    if accountless:
        matching_users = (
            User.objects.alias(mail_address=Upper("email"))
            .filter(mail_address__in=accountless)
            .order_by("pk")
        )
        for user in matching_users:
            email = user.email.lower()
            if not user.is_active:
                recipients.pop(email, None)
            elif email in recipients and (
                recipients[email] is None or user.email_course_updates is False
            ):
                recipients[email] = user
    return recipients


def _cohort_links(event: Event):
    links = CohortSignupEvents.objects.filter(event_series_id=event.event_series_id)
    explicit_cohort = cohort_link(event)
    if explicit_cohort is not None:
        links = links.filter(cohort_id=explicit_cohort.cohort_id)
    return links.select_related("cohort").order_by("pk")


def course_audience(series: EventSeries, event: Event) -> Iterable[SeriesAudience]:
    """The approved, address-confirmed audience of each linked cohort for this session."""
    if not _event_current(event, series.pk) or not _cohort_event_visible(event):
        return
    joined_at = (
        JobIntent.objects.filter(
            key_hash=hash_key(f"{INVITE_AUDIENCES_HANDLER}:{event.pk}:{series.pk}"),
        )
        .values_list("created_at", flat=True)
        .first()
    )
    if joined_at is None:
        return
    for link in _cohort_links(event):
        yield SeriesAudience(
            key=f"cohort:{link.cohort_id}",
            label=link.cohort.title,
            recipients=(
                AudienceRecipient(email=email, user_id=user.pk if user is not None else None)
                for email, user in _course_recipients(link.cohort_id, joined_at=joined_at).items()
            ),
        )


def _batch_key(event: Event, audience: str, purpose: str) -> str:
    return f"{purpose}:{event.pk}:{audience}"


def _member_key(email: str) -> str:
    return hashlib.sha256(email.encode()).hexdigest()[:24]


def _event_current(event: Event, series_id: int | None) -> bool:
    now = timezone.now()
    return bool(
        series_id is not None
        and event.event_series_id == series_id
        and event.event_series.is_active
        and derived_status(event, now) == UPCOMING
        and event.start_datetime > now
        and event.public_id
    )


def _cohort_event_visible(event: Event) -> bool:
    return event.event_series.visibility != VISIBILITY_HIDDEN


def _event_context(event: Event) -> dict[str, str]:
    try:
        zone = ZoneInfo(event.timezone)
    except (ValueError, ZoneInfoNotFoundError):
        zone = ZoneInfo(DEFAULT_TIMEZONE)
    return {
        "event_title": event.title,
        "event_url": event_page_url(event),
        "event_when": event_when(event, zone),
    }


def _equivalent_mail(event: Event, purpose: str) -> set[str]:
    # The canonical numeric event identity survives a slug rename. Previous
    # site and cohort-signup confirmations both use the same event URL context.
    other_purpose = (
        SERIES_SESSION_ADDED if purpose == COHORT_SESSION_INVITATION else COHORT_SESSION_INVITATION
    )
    qs = EmailDelivery.objects.filter(
        purpose__in=(CONFIRMED_PURPOSE, other_purpose),
        context_data__event_url__startswith=f"{site_url()}/events/{event.public_id}/",
    ).exclude(state__in=(EmailDelivery.State.SUPPRESSED, EmailDelivery.State.DEAD))
    if event.created_at is not None:
        qs = qs.filter(created_at__gte=event.created_at - timedelta(seconds=1))
    rows = qs.values_list("recipient_email", flat=True)
    return {email.lower() for email in rows}


def _queue_batch(event: Event, audience: str, purpose: str, recipients: list[_Recipient]) -> None:
    if not recipients:
        return
    key = _batch_key(event, audience, purpose)
    intent, created = dispatch_after_commit(
        BATCH_HANDLER,
        key,
        {
            "event": event.pk,
            "series": event.event_series_id,
            "audience": audience,
            "purpose": purpose,
        },
    )
    if not created:
        # The job already owns the immutable recipient snapshot.
        invitations = [item.invitation.pk for item in recipients if item.invitation is not None]
        _skip_invitations(invitations, reason="batch_already_captured")
        return

    sender = mail_sender_kwargs(event).get("sender")
    delivery_ids = []
    bindings: list[tuple[int, EmailDelivery]] = []
    for item in recipients:
        delivery = send(
            purpose,
            item.email,
            checked_context(purpose, item.context),
            f"{key}:{_member_key(item.email)}",
            category=CATEGORIES[purpose],
            sender=sender,
            user=item.user,
            related=event,
            enqueue=False,
        )
        delivery_ids.append(delivery.pk)
        if item.invitation is not None:
            bindings.append((item.invitation.pk, delivery))
    EmailDelivery.objects.filter(pk__in=delivery_ids).update(job=intent)
    if bindings:
        _bind_invitations_bulk(bindings)


def _skip_invitations(ids: list, *, reason: str) -> None:
    if ids:
        EventAudienceInvitation.objects.filter(pk__in=ids).update(
            status=EventAudienceInvitation.Status.SKIPPED, reason=reason, updated_at=timezone.now()
        )


def _bind_invitations_bulk(bindings: list[tuple[int, EmailDelivery]]) -> None:
    """Bind queued invitations to their deliveries in two bulk statements.

    ``_queue_batch`` freezes audiences of hundreds of recipients; one UPDATE
    per invitation (the old ``_bind_invitation``) was N primary round trips
    inside ``POST /internal/jobs/run``.  The delivery state decided at send
    time is preserved per row.
    """

    by_invitation = {invitation_pk: delivery for invitation_pk, delivery in bindings}
    invitations = list(EventAudienceInvitation.objects.filter(pk__in=list(by_invitation)))
    now = timezone.now()
    for invitation in invitations:
        delivery = by_invitation[invitation.pk]
        suppressed = delivery.state == EmailDelivery.State.SUPPRESSED
        invitation.status = (
            EventAudienceInvitation.Status.SUPPRESSED
            if suppressed
            else EventAudienceInvitation.Status.QUEUED
        )
        invitation.reason = delivery.reason_code if suppressed else ""
        invitation.delivery = delivery
        invitation.updated_at = now
    EventAudienceInvitation.objects.bulk_update(
        invitations, ["status", "reason", "delivery", "updated_at"]
    )


def _bind_invitation(invitation: EventAudienceInvitation, delivery: EmailDelivery) -> None:
    status = EventAudienceInvitation.Status
    suppressed = delivery.state == EmailDelivery.State.SUPPRESSED
    invitation.status = status.SUPPRESSED if suppressed else status.QUEUED
    invitation.reason = delivery.reason_code if suppressed else ""
    invitation.delivery = delivery
    invitation.save(update_fields=("status", "reason", "delivery", "updated_at"))


def queue_series_occurrence_mail(sender, *, event: Event, series: EventSeries, **kwargs):
    """Freeze one batch for members who obtained a seat from this occurrence."""
    del sender, kwargs
    if not _event_current(event, series.pk):
        return
    audience = f"series:{series.pk}"
    seats = _occurrence_seats(event)
    covered = _equivalent_mail(event, SERIES_SESSION_ADDED)
    context = {**_event_context(event), "series_name": series.name}
    recipients = {
        seat.normalized_email.lower(): _Recipient(seat.normalized_email.lower(), context, seat.user)
        for seat in seats
        if seat.normalized_email.lower() not in covered
        and can_access(seat.user, event)
        and can_access(seat.user, series)
    }
    _queue_batch(event, audience, SERIES_SESSION_ADDED, list(recipients.values()))


def _occurrence_seats(event: Event):
    standing = SeriesRegistration.objects.filter(series_id=event.event_series_id)
    return (
        EventRegistration.objects.filter(
            event=event,
            status=EventRegistration.Status.CONFIRMED,
            user__is_active=True,
            user_id__in=standing.values("user_id"),
            acquisition_metadata__source=SERIES_SEAT_SOURCE,
            acquisition_metadata__series_enrollment=SERIES_ENROLLMENT_OCCURRENCE,
            acquisition_metadata__series_id=event.event_series_id,
        )
        .select_related("user")
        .order_by("pk")
    )


def invite_course_recipients(event: Event, invitations: list[EventAudienceInvitation]) -> None:
    """Freeze one batch per linked cohort; no event seat or direct mail job is created."""
    if not _event_current(event, event.event_series_id) or not _cohort_event_visible(event):
        _skip_invitations([item.pk for item in invitations], reason="event_not_invitable")
        return
    by_audience = defaultdict(list)
    for invitation in invitations:
        by_audience[invitation.audience_key].append(invitation)
    covered = _equivalent_mail(event, COHORT_SESSION_INVITATION)
    context = _event_context(event)
    links_by_cohort = {link.cohort_id: link for link in _cohort_links(event)}
    for audience, group in by_audience.items():
        prefix, _, cohort_id = audience.partition(":")
        cohort = (
            links_by_cohort.get(int(cohort_id))
            if prefix == "cohort" and cohort_id.isascii() and cohort_id.isdecimal()
            else None
        )
        if cohort is None:
            _skip_invitations([item.pk for item in group], reason="cohort_unlinked")
            continue
        eligible = _course_recipients(cohort.cohort_id)
        recipients = []
        skipped = []
        for invitation in group:
            email = invitation.recipient_email
            user = eligible.get(email)
            if (
                email not in eligible
                or email in covered
                or not can_access(user, event)
                or not can_access(user, event.event_series)
            ):
                skipped.append(invitation.pk)
            else:
                recipients.append(
                    _Recipient(
                        email, {**context, "cohort_name": cohort.cohort.title}, user, invitation
                    )
                )
        _skip_invitations(skipped, reason="recipient_not_invitable")
        _queue_batch(event, audience, COHORT_SESSION_INVITATION, recipients)


def _linked_cohort(event: Event, audience: str) -> CohortSignupEvents | None:
    prefix, _, cohort_id = audience.partition(":")
    if prefix != "cohort" or not cohort_id.isascii() or not cohort_id.isdecimal():
        return None
    return _cohort_links(event).filter(cohort_id=int(cohort_id)).first()


def _delivery_eligibility(event: Event, series_id: int, audience: str, purpose: str):
    """Current destinations; a cancellation, unlink or access change wins over queued mail."""
    if not _event_current(event, series_id):
        return {}
    if purpose == SERIES_SESSION_ADDED:
        return {seat.normalized_email.lower(): seat.user for seat in _occurrence_seats(event)}
    if not _cohort_event_visible(event):
        return {}
    link = _linked_cohort(event, audience)
    if link is None:
        return {}
    covered, covered_users = occurrence_invitation_exclusions(event)
    covered.update(_equivalent_mail(event, purpose))
    return {
        email: user
        for email, user in _course_recipients(link.cohort_id).items()
        if email not in covered and (user is None or user.pk not in covered_users)
    }


@register_handler(BATCH_HANDLER)
def submit_series_mail_batch(context: JobContext, payload: JobPayload) -> None:
    """One Relay request for this frozen audience, with the same keys on retry."""
    event_id = payload.get("event")
    series_id = payload.get("series")
    audience = payload.get("audience")
    purpose = payload.get("purpose")
    if (
        type(event_id) is not int
        or type(series_id) is not int
        or not isinstance(audience, str)
        or not isinstance(purpose, str)
        or purpose not in CATEGORIES
    ):
        raise PermanentJobError("invalid_dtc_series_mail_payload")

    event = Event.objects.select_related("event_series").filter(pk=event_id).first()
    deliveries = list(
        EmailDelivery.objects.filter(job_id=context.job_id, state=EmailDelivery.State.PENDING)
        .select_related("recipient_user")
        .order_by("idempotency_key")
    )
    if not deliveries:
        return

    eligible = _delivery_eligibility(event, series_id, audience, purpose) if event else {}
    pending = []
    suppressed = defaultdict(list)
    for delivery in deliveries:
        email = delivery.recipient_email
        user = eligible.get(email)
        if (
            email not in eligible
            or not can_access(user, event)
            or not can_access(user, event.event_series)
        ):
            suppressed["recipient_no_longer_eligible"].append(delivery.pk)
            continue
        decision = resolve_mail_preference(
            purpose=purpose, category=CATEGORIES[purpose], to=email, user=user
        )
        if decision is not True:
            suppressed[decision].append(delivery.pk)
        else:
            pending.append(delivery)
    for reason, ids in suppressed.items():
        _suppress_deliveries(ids, reason=reason)

    if pending and event is not None:
        from events.cohorts import attendee_qna_links_for

        link_for = attendee_qna_links_for(event)
        for delivery in pending:
            delivery.context_data = dict(delivery.context_data)
            apply_live_event_links(
                event,
                delivery.context_data,
                user=eligible[delivery.recipient_email],
                link_for=link_for,
                include_stream=purpose == SERIES_SESSION_ADDED,
            )
        batch = build_batch(
            pending,
            idempotency_key=_batch_key(event, audience, purpose),
            name=f"{event.title} / {purpose}",
        )
        result = submit_batch(batch)
        members = {member.member_key: member.delivery.pk for member in batch.members}
        skipped_by_reason: dict[str, list[int]] = defaultdict(list)
        for skipped in result.skipped:
            skipped_by_reason[skipped.reason].append(members[skipped.member_key])
        for reason, delivery_ids in skipped_by_reason.items():
            _suppress_invitations(delivery_ids, reason=reason)


@transaction.atomic
def _suppress_deliveries(ids: list, *, reason: str) -> None:
    EmailDelivery.objects.filter(pk__in=ids, state=EmailDelivery.State.PENDING).update(
        state=EmailDelivery.State.SUPPRESSED, reason_code=reason, updated_at=timezone.now()
    )
    _suppress_invitations(ids, reason=reason)


def _suppress_invitations(delivery_ids: list, *, reason: str) -> None:
    EventAudienceInvitation.objects.filter(
        delivery_id__in=delivery_ids, status=EventAudienceInvitation.Status.QUEUED
    ).update(
        status=EventAudienceInvitation.Status.SUPPRESSED, reason=reason, updated_at=timezone.now()
    )
