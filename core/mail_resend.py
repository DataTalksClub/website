"""Send again the mail that died between 9 and 18 December 2026.

Some 3,700 deliveries went dead in those days (Relay refused the cohort-signup
event confirmation for a missing ``slack_url``; the Relay edge rate limit
refused bursts).  A dead delivery is never retried, so the people behind them
never heard.  ``manage.py resend_dead_mail`` plans and, on ``--send``, queues
one new delivery per person, purpose and object, each opening with a short
note: an apology and the recipient's next step.

What is sent again: only mail that is still useful today and that the person
can still act on.

- An event confirmation is rebuilt from the seat as it is now, and only for an
  event that has not ended and a seat that is still confirmed.
- A confirm-your-email mail gets a fresh link (the old ones live 7 days, or
  24 hours for an event seat), and only when the step is still open.
- Reminders, calendar updates, launch mail and ops alerts are never sent again.

Nobody is mailed when the same purpose reached them later for the same object,
when any of their mail was suppressed, bounced or complained about, or when a
re-send for the original delivery already exists: the new delivery's key is
``resend:<original delivery id>``, so a second run sends nothing. An explicit
context-rejection retry allows one more attempt when Relay definitively
refused a resend for a missing field the builder can restore.

Reports carry counts and delivery ids only, never an address.
"""

from __future__ import annotations

import re
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode, urlsplit

from django.db import transaction
from django.utils import timezone

from core.mail_templates import RESEND_PURPOSES

#: The first failures of the incident; nothing older is touched.
RESEND_SINCE = datetime(2026, 12, 9, tzinfo=UTC)
KEY_PREFIX = "resend"
TEST_KEY_PREFIX = "resend-test"
CONTEXT_RETRY_PREFIX = "resend:context-retry"
CONTEXT_REJECTIONS = {
    "course-interest-confirm": "context.download_title=required",
    "course-registered": "context.slack_url=required",
}
#: Each mail is two requests to Relay (the job, then the send); the Relay edge
#: allows one address 300 requests in 5 minutes for everything it does.
DEFAULT_PER_MINUTE = 12
DEFAULT_LIMIT = 100
TEST_LINK = "https://datatalks.club/"

APOLOGY = (
    "Our mailing service had a problem, so this email did not reach you when it should "
    "have. We are sorry for the delay."
)
_CONFIRM_BUTTON = "confirm your email with the button below."
NEXT_STEP = {
    "event-registration-confirmed": (
        "You are registered. The event details and the calendar link are below, "
        "and there is nothing more you need to do."
    ),
    "series-registration-confirmed": (
        "You are registered for the series. The link to your sessions is below, "
        "and there is nothing more you need to do."
    ),
    "course-registered": (
        "Your course registration is saved. The link to the course page is below."
    ),
    "onboarding-completed": "Your signup is complete. The details are below.",
    "application-approved": (
        "Your application is accepted. Open the course page with the link below "
        "and sign in with this email address."
    ),
    "homework-submission-confirmation": (
        "Your homework submission is saved, and there is nothing more you need to do."
    ),
    "slack-application-decision": (
        "The decision on your Slack request is below. Open your request page with "
        "the button to see what to do next."
    ),
    "newsletter-confirm": f"To finish subscribing, {_CONFIRM_BUTTON}",
    "course-interest-confirm": (
        "To finish subscribing, confirm your subscription with the button below."
    ),
    "academy-signup-confirm": f"To finish your request, {_CONFIRM_BUTTON}",
    "onboarding-verify": f"To finish your signup, {_CONFIRM_BUTTON}",
    "event-registration-verify": (
        "To finish your registration, confirm it with the link below. The link works for 24 hours."
    ),
}
#: Context keys that hold a one-person link; a test send never carries a live one.
LINK_KEYS = ("confirm_url", "verify_url", "join_url", "request_url", "update_url", "result_url")
#: What a learner wrote; a test send goes to an operator, not to them.
PRIVATE_TEXT_KEYS = ("submitted_fields_text", "submitted_answers_text", "applicant_email")
_OBJECT_KEYS = {
    "event-registration-confirmed": "event_url",
    "event-registration-verify": "event_url",
    "series-registration-confirmed": "series_url",
    "course-registered": "course_url",
    "application-approved": "course_url",
    "homework-submission-confirmation": "update_url",
    "course-interest-confirm": "course_title",
    "academy-signup-confirm": "request_title",
}
_EVENT_PATH = re.compile(r"/events/([0-9]{1,10})/[^/]+/?")


def note_for(purpose: str) -> str:
    """The note that opens a re-sent mail of ``purpose``."""

    return f"{APOLOGY} {NEXT_STEP[purpose]}"


class Skip(Exception):
    """This delivery is not sent again; ``reason`` says why."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


@dataclass
class Item:
    delivery_id: str
    purpose: str
    decision: str  # "send" or a skip reason
    recipient_ref: str = ""  # opaque, for counting distinct people only
    key: str = ""
    #: The person's next upcoming seat, when the confirmed event itself is over.
    event_url: str = ""


@dataclass
class Plan:
    items: list[Item] = field(default_factory=list)
    #: Dead or stuck mail of purposes that are never sent again, by purpose.
    not_resendable: Counter[str] = field(default_factory=Counter)

    def to_send(self) -> list[Item]:
        return [item for item in self.items if item.decision == "send"]

    def summary(self) -> dict[str, Any]:
        by_purpose: dict[str, Counter[str]] = {}
        for item in self.items:
            by_purpose.setdefault(item.purpose, Counter())[item.decision] += 1
        per_person = Counter(item.recipient_ref for item in self.to_send())
        return {
            "to_send": len(self.to_send()),
            "distinct_recipients": len(per_person),
            "recipients_with_3_or_more": sum(1 for count in per_person.values() if count >= 3),
            "by_purpose": {
                purpose: dict(sorted(counts.items()))
                for purpose, counts in sorted(by_purpose.items())
            },
            "never_resent_purposes": dict(sorted(self.not_resendable.items())),
        }


# --- what each purpose needs ---------------------------------------------------


def _event_of(url: object):
    from community_base.events.models import Event

    match = _EVENT_PATH.fullmatch(urlsplit(str(url or "")).path)
    if match is None:
        return None
    return Event.objects.filter(public_id=match[1]).first()


def _open_event(url: object, now: datetime):
    from events.lifecycle import is_published

    event = _event_of(url)
    if event is None or not is_published(event):
        raise Skip("event_not_public")
    if event.effective_end_datetime <= now:
        raise Skip("event_over")
    return event


COHORT_SIGNUP_KEY = "cohort-signup-event-confirmed"


def next_seat_event_url(delivery: Any, now: datetime) -> str:
    """The next upcoming seat a course signup gave this person, as its event page.

    A course signup registers the person for the cohort's events and mails one
    confirmation, for the soonest.  When that mail died and its event has since
    ended, the person still holds the later seats and was never told.
    """

    from community_base.events.models import EventRegistration

    from event_registrants.registrant_mail import event_page_url
    from events.lifecycle import is_published

    parts = delivery.idempotency_key.split(":")
    if delivery.purpose != "event-registration-confirmed" or parts[0] != COHORT_SIGNUP_KEY:
        return ""
    current = _event_of(delivery.context_data.get("event_url"))
    if current is None or current.effective_end_datetime > now:
        return ""
    seats = (
        EventRegistration.objects.select_related("event")
        .filter(
            normalized_email__iexact=delivery.recipient_email,
            status=EventRegistration.Status.CONFIRMED,
            event__start_datetime__gt=now,
        )
        .order_by("event__start_datetime", "event_id")
    )
    for seat in seats:
        meta = seat.acquisition_metadata or {}
        if (
            meta.get("source") == "course-signup"
            and str(meta.get("course_registration_id")) == parts[1]
            and is_published(seat.event)
        ):
            return event_page_url(seat.event)
    return ""


def _event_confirmed(delivery: Any, now: datetime, commit: bool) -> dict[str, Any]:
    from community_base.events.models import EventRegistration

    from event_registrants.registrant_mail import confirmed_context, is_imported

    del commit
    event = _open_event(delivery.context_data.get("event_url"), now)
    seat = (
        EventRegistration.objects.select_related("event", "event__event_series", "user")
        .filter(
            event=event,
            normalized_email__iexact=delivery.recipient_email,
            status=EventRegistration.Status.CONFIRMED,
        )
        .first()
    )
    if seat is None or is_imported(seat):
        raise Skip("seat_not_confirmed")
    return confirmed_context(seat)


def _event_verify(delivery: Any, now: datetime, commit: bool) -> dict[str, Any]:
    from community_base.events.models import EventRegistration
    from community_base.events.tokens import generate_registration_token
    from django.conf import settings

    from events.registration import EVENT_VERIFICATION_TTL

    event = _open_event(delivery.context_data.get("event_url"), now)
    seat = EventRegistration.objects.filter(
        event=event, normalized_email__iexact=delivery.recipient_email
    ).first()
    if seat is None or seat.status != EventRegistration.Status.PENDING_VERIFICATION:
        raise Skip("step_already_done_or_gone")
    context = dict(delivery.context_data)
    if commit:
        # The sweep expires a waiting seat at this time; the new link gets its full day.
        seat.verification_expires_at = now + EVENT_VERIFICATION_TTL
        seat.save(update_fields=["verification_expires_at", "updated_at"])
        token = generate_registration_token(
            seat,
            action="verify",
            expiry_hours=int(EVENT_VERIFICATION_TTL.total_seconds() // 3600),
        )
        site = str(settings.COMMUNITY_BASE["SITE_URL"]).rstrip("/")
        context["verify_url"] = f"{site}/events/registration/verify?{urlencode({'token': token})}"
    return context


def _newsletter_confirm(delivery: Any, now: datetime, commit: bool) -> dict[str, Any]:
    from accounts.services.newsletter_consent import STATE_PENDING, confirm_url, newsletter_state

    del now, commit
    user = delivery.recipient_user
    if user is None or not user.is_active:
        raise Skip("account_gone")
    if (user.email or "").strip().lower() != delivery.recipient_email.strip().lower():
        raise Skip("address_changed")
    if newsletter_state(user) != STATE_PENDING:
        raise Skip("step_already_done_or_gone")
    # The link is signed, not stored: a new one is valid for 7 days from now.
    return {**delivery.context_data, "confirm_url": confirm_url(user)}


def _row_id(delivery: Any) -> int:
    parts = delivery.idempotency_key.split(":")
    if len(parts) < 2 or not parts[1].isdigit():
        raise Skip("unknown_source_row")
    return int(parts[1])


def _course_interest_confirm(delivery: Any, now: datetime, commit: bool) -> dict[str, Any]:
    import secrets

    from accounts.models import CourseInterestSignup
    from accounts.services import course_interest

    row = CourseInterestSignup.objects.filter(pk=_row_id(delivery)).first()
    if row is None or row.normalized_email.lower() != delivery.recipient_email.strip().lower():
        raise Skip("unknown_source_row")
    if row.confirmed_at is not None:
        raise Skip("step_already_done_or_gone")
    context = dict(delivery.context_data)
    if not context.get("download_title") or not context.get("course_title"):
        download = course_interest.resolve_download(row.download_slug)
        if download is None or download.course_slug != row.course_slug or not download.title:
            raise Skip("source_download_unavailable")
        context["download_title"] = context.get("download_title") or download.title
        context["course_title"] = context.get("course_title") or download.course_title
    if commit:
        # Only the digest of the old token is stored, so a new one is issued.
        token = secrets.token_urlsafe(32)
        row.confirmation_token_digest = course_interest.digest(token)
        row.confirmation_sent_at = now
        row.save(update_fields=["confirmation_token_digest", "confirmation_sent_at", "updated_at"])
        context["confirm_url"] = course_interest.confirm_url(token)
    return context


def _academy_confirm(delivery: Any, now: datetime, commit: bool) -> dict[str, Any]:
    from academy import signups
    from academy.models import AcademySignup

    row = AcademySignup.objects.filter(pk=_row_id(delivery)).first()
    if row is None or row.normalized_email.lower() != delivery.recipient_email.strip().lower():
        raise Skip("unknown_source_row")
    sent = row.confirmation_sent_at
    if row.confirmed_at is not None and (sent is None or row.confirmed_at >= sent):
        raise Skip("step_already_done_or_gone")
    context = dict(delivery.context_data)
    if commit:
        token = signups.issue_token(row, now)
        row.save(update_fields=["confirmation_token_digest", "confirmation_sent_at", "updated_at"])
        context["confirm_url"] = f"{signups.academy_url('confirm/')}?token={token}"
    return context


def _onboarding_verify(delivery: Any, now: datetime, commit: bool) -> dict[str, Any]:
    from onboarding import services
    from onboarding.models import PendingIntent

    intent = PendingIntent.objects.filter(pk=_row_id(delivery)).first()
    if (
        intent is None
        or intent.email_normalized.lower() != delivery.recipient_email.strip().lower()
    ):
        raise Skip("unknown_source_row")
    if intent.verified_at is not None or intent.completed_at is not None:
        raise Skip("step_already_done_or_gone")
    context = dict(delivery.context_data)
    if commit:
        token = services._issue_token(intent, now)
        intent.save(update_fields=["token_hash", "expires_at", "send_count", "last_sent_at"])
        context["confirm_url"] = services._confirm_url(token)
    return context


def _as_it_was(delivery: Any, now: datetime, commit: bool) -> dict[str, Any]:
    del now, commit
    return dict(delivery.context_data)


def _course_registered(delivery: Any, now: datetime, commit: bool) -> dict[str, Any]:
    from course_management.public_urls import slack_join_url

    context = _as_it_was(delivery, now, commit)
    if not context.get("slack_url"):
        context["slack_url"] = slack_join_url()
    return context


def built_context(delivery: Any, now: datetime, commit: bool) -> dict[str, Any]:
    """The context a re-send of ``delivery`` carries, complete for today's template.

    A stored context was written for the template of its day.  The mail is
    rendered with today's version, which may require a key the old one did
    not: Relay refuses such a send (HTTP 400), as it did for 46 of the 838
    re-sends on 19 December 2026.  A context that still misses a required key
    after its builder ran is skipped and counted, never queued.
    """

    from core.mail_required import missing_required

    context = BUILDERS[delivery.purpose](delivery, now, commit)
    if missing_required(delivery.purpose, {**context, "resend_note": note_for(delivery.purpose)}):
        raise Skip("context_misses_required_key")
    return context


Builder = Callable[[Any, datetime, bool], dict[str, Any]]
BUILDERS: dict[str, Builder] = {
    "event-registration-confirmed": _event_confirmed,
    "event-registration-verify": _event_verify,
    "newsletter-confirm": _newsletter_confirm,
    "course-interest-confirm": _course_interest_confirm,
    "academy-signup-confirm": _academy_confirm,
    "onboarding-verify": _onboarding_verify,
    "series-registration-confirmed": _as_it_was,
    "course-registered": _course_registered,
    "onboarding-completed": _as_it_was,
    "application-approved": _as_it_was,
    "homework-submission-confirmation": _as_it_was,
    "slack-application-decision": _as_it_was,
}


# --- the plan --------------------------------------------------------------------


def _object_of(purpose: str, context: dict[str, Any]) -> str:
    name = _OBJECT_KEYS.get(purpose)
    return str(context.get(name) or "") if name else ""


def _recipient_ref(email: str) -> str:
    import hashlib

    return hashlib.sha256(email.strip().lower().encode()).hexdigest()[:16]


def _templates_published(purposes: Iterable[str]) -> dict[str, bool]:
    """Whether Relay already has each purpose's current file, the one with the note."""

    from core.mail_templates import load_templates
    from core.models import MailTemplatePublication

    digests = {template.key: template.source_digest() for template in load_templates()}
    stored = dict(MailTemplatePublication.objects.values_list("key", "source_digest"))
    return {purpose: stored.get(purpose) == digests.get(purpose) for purpose in purposes}


def _rejected_resend_keys() -> set[str]:
    from community_base.mail.models import EmailDelivery
    from django.db.models import OuterRef, Subquery

    from core.models import RelayRequestFailure

    last_response = RelayRequestFailure.objects.filter(
        idempotency_key=OuterRef("idempotency_key"),
        method="POST",
        path="/api/transactional/send",
    )
    dead_resends = EmailDelivery.objects.filter(
        state=EmailDelivery.State.DEAD,
        reason_code="relay_http_error",
        external_message_id="",
        idempotency_key__startswith=f"{KEY_PREFIX}:",
    ).exclude(idempotency_key__startswith=f"{CONTEXT_RETRY_PREFIX}:")
    confirmed = dead_resends.annotate(
        http_status=Subquery(last_response.values("status")[:1]),
        relay_code=Subquery(last_response.values("relay_code")[:1]),
        detail=Subquery(last_response.values("detail")[:1]),
    ).filter(http_status=400, relay_code="validation_error")
    return {
        key
        for purpose, key, detail in confirmed.values_list("purpose", "idempotency_key", "detail")
        if CONTEXT_REJECTIONS.get(purpose) == detail
    }


def build_plan(
    *,
    now: datetime | None = None,
    purposes: Iterable[str] | None = None,
    since: datetime = RESEND_SINCE,
    check_templates: bool = True,
    include_next_seat: bool = False,
    retry_context_rejections: bool = False,
) -> Plan:
    """Decide, without changing anything, what would be sent again and what not."""

    from community_base.mail.models import EmailDelivery

    now = now or timezone.now()
    wanted = sorted(RESEND_PURPOSES if purposes is None else set(purposes))
    unknown = [purpose for purpose in wanted if purpose not in BUILDERS]
    if unknown:
        raise ValueError(f"not a re-sendable purpose: {unknown}")
    State = EmailDelivery.State
    plan = Plan()
    stuck = [State.DEAD, State.PENDING, State.RETRYABLE, State.AMBIGUOUS]
    for row in (
        EmailDelivery.objects.filter(state__in=stuck, created_at__gte=since)
        .exclude(purpose__in=sorted(BUILDERS))
        .values_list("purpose", flat=True)
    ):
        plan.not_resendable[row] += 1

    published = _templates_published(wanted) if check_templates else {}
    blocked = set(
        EmailDelivery.objects.filter(
            state__in=[State.SUPPRESSED, State.HARD_BOUNCED, State.COMPLAINED]
        ).values_list("recipient_email", flat=True)
    )
    blocked = {email.strip().lower() for email in blocked}
    candidates = list(
        EmailDelivery.objects.filter(
            state=State.DEAD,
            created_at__gte=since,
            purpose__in=wanted,
        )
        .exclude(idempotency_key__startswith=f"{KEY_PREFIX}:")
        .exclude(idempotency_key__startswith=f"{TEST_KEY_PREFIX}:")
        .select_related("recipient_user")
        .order_by("-created_at", "id")
    )
    resent = set(
        EmailDelivery.objects.filter(idempotency_key__startswith=f"{KEY_PREFIX}:").values_list(
            "idempotency_key", flat=True
        )
    )
    rejected = _rejected_resend_keys() if retry_context_rejections else set()
    seen: set[tuple[str, str, str]] = set()
    for delivery in candidates:
        original_resend_key = f"{KEY_PREFIX}:{delivery.pk}"
        email = delivery.recipient_email.strip().lower()
        if retry_context_rejections and original_resend_key not in rejected:
            target = (email, delivery.purpose, _object_of(delivery.purpose, delivery.context_data))
            seen.add(target)
            continue
        item = Item(
            delivery_id=str(delivery.pk),
            purpose=delivery.purpose,
            decision="send",
            recipient_ref=_recipient_ref(email),
            key=(
                f"{CONTEXT_RETRY_PREFIX}:{delivery.pk}"
                if retry_context_rejections
                else original_resend_key
            ),
        )
        plan.items.append(item)
        if include_next_seat:
            item.event_url = next_seat_event_url(delivery, now)
            if item.event_url:
                delivery.context_data = {**delivery.context_data, "event_url": item.event_url}
        target = (email, delivery.purpose, _object_of(delivery.purpose, delivery.context_data))
        try:
            if item.key in resent:
                # It holds its place: an older duplicate must not go out next run.
                seen.add(target)
                raise Skip("already_resent")
            if check_templates and not published.get(delivery.purpose, False):
                raise Skip("template_with_note_not_published_yet")
            if delivery.reason_code.startswith("malformed") and delivery.external_message_id:
                # Relay answered with a message id: it holds this mail.
                raise Skip("relay_holds_the_original")
            if delivery.reason_code.startswith("malformed"):
                raise Skip("relay_may_hold_the_original")
            if email in blocked:
                raise Skip("recipient_suppressed_or_bounced")
            if target in seen:
                raise Skip("newer_dead_mail_covers_it")
            seen.add(target)
            if _received_later(delivery, target, include_in_flight=retry_context_rejections):
                raise Skip(
                    "later_delivery_exists" if retry_context_rejections else "received_later"
                )
            built_context(delivery, now, False)
        except Skip as skip:
            item.decision = skip.reason
    return plan


def _received_later(
    delivery: Any, target: tuple[str, str, str], *, include_in_flight: bool = False
) -> bool:
    from community_base.mail.models import EmailDelivery

    State = EmailDelivery.State
    states = [State.PROVIDER_ACCEPTED, State.DELIVERED, State.QUEUED]
    if include_in_flight:
        states.extend((State.PENDING, State.RETRYABLE, State.AMBIGUOUS))
    later = EmailDelivery.objects.filter(
        purpose=delivery.purpose,
        recipient_email__iexact=target[0],
        state__in=states,
        created_at__gt=delivery.created_at,
    ).exclude(idempotency_key__startswith=f"{TEST_KEY_PREFIX}:")
    return any(
        _object_of(delivery.purpose, context) == target[2]
        for context in later.values_list("context_data", flat=True)
    )


# --- sending -------------------------------------------------------------------


def _queue(
    delivery: Any,
    context: dict[str, Any],
    *,
    to: str,
    key: str,
    user: Any,
    extra: dict[str, Any] | None,
):
    from course_management.package_mail import send_package_mail

    return send_package_mail(
        purpose=delivery.purpose,
        to=to,
        context={**context, "resend_note": note_for(delivery.purpose)},
        idempotency_key=key,
        category=delivery.category,
        user=user,
        sender=delivery.sender_id or None,
        extra=extra,
    )


def send_plan(
    plan: Plan,
    *,
    now: datetime | None = None,
    limit: int = DEFAULT_LIMIT,
    per_minute: int = DEFAULT_PER_MINUTE,
    sleep: Callable[[float], None] = time.sleep,
) -> Counter[str]:
    """Queue the planned re-sends, at most ``limit``, paced; return outcome counts.

    Each one is its own transaction: the fresh link and the delivery that
    carries it commit together or not at all.
    """

    from community_base.mail.models import EmailDelivery
    from community_base.mail.service import MailConflict
    from django.db import IntegrityError

    now = now or timezone.now()
    outcome: Counter[str] = Counter()
    pause = 60.0 / per_minute if per_minute > 0 else 0.0
    for item in plan.to_send():
        if limit and outcome["queued"] >= limit:
            outcome["left_for_next_run"] += 1
            continue
        delivery = (
            EmailDelivery.objects.select_related("recipient_user")
            .filter(pk=item.delivery_id, state=EmailDelivery.State.DEAD)
            .first()
        )
        if delivery is None:
            outcome["original_changed"] += 1
            continue
        if item.event_url:
            delivery.context_data = {**delivery.context_data, "event_url": item.event_url}
        try:
            with transaction.atomic():
                context = built_context(delivery, now, True)
                _queue(
                    delivery,
                    context,
                    to=delivery.recipient_email,
                    key=item.key,
                    user=delivery.recipient_user,
                    extra=dict(delivery.transport_options) or None,
                )
        except Skip as skip:
            outcome[skip.reason] += 1
            continue
        except (MailConflict, IntegrityError):
            outcome["already_resent"] += 1
            continue
        outcome["queued"] += 1
        if pause:
            sleep(pause)
    return outcome


def send_tests(
    plan: Plan,
    *,
    to: str,
    nonce: str,
    now: datetime | None = None,
    per_minute: int = DEFAULT_PER_MINUTE,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, str]:
    """One sample per purpose to ``to`` and to nobody else; return purpose to key.

    The sample is the real mail with the real note, except that a link that
    belongs to one person is replaced: a test never carries a live token and
    never issues one.  The original delivery is not marked as re-sent.
    """

    from community_base.mail.models import EmailDelivery

    now = now or timezone.now()
    sent: dict[str, str] = {}
    pause = 60.0 / per_minute if per_minute > 0 else 0.0
    for item in plan.to_send():
        if item.purpose in sent:
            continue
        delivery = EmailDelivery.objects.select_related("recipient_user").get(pk=item.delivery_id)
        if item.event_url:
            delivery.context_data = {**delivery.context_data, "event_url": item.event_url}
        context = built_context(delivery, now, False)
        if context.get("join_url") and context.get("calendar_url"):
            # The calendar link of a Zoom event repeats the private join link.
            context["calendar_url"] = TEST_LINK
        for name in LINK_KEYS:
            if context.get(name):
                context[name] = TEST_LINK
        for name in PRIVATE_TEXT_KEYS:
            if context.get(name):
                context[name] = "(left out of the test send)"
        key = f"{TEST_KEY_PREFIX}:{delivery.pk}:{nonce}"
        with transaction.atomic():
            # No transport options: a calendar invite names the real attendee.
            _queue(delivery, context, to=to, key=key, user=None, extra=None)
        sent[item.purpose] = key
        if pause:
            sleep(pause)
    return sent
