"""The onboarding engine's business steps (issue #670, workstream W2a).

One entrance for every signup:

1. ``start_intent`` stores the requested action, its handler-validated
   context, the questionnaire answers and the explicit newsletter consent.
   A signed-in member whose account address is verified completes at once;
   anyone else gets one verification email (``onboarding-verify``).
2. The emailed link opens a page with one button (a GET changes nothing, so
   mail scanners confirm nobody).  Its POST calls ``complete_intent``: the
   address is proven, the account is resolved or created the way the course
   and survey sign-ups do it (``accounts.services.confirmed_accounts``), the
   answers move to the account, a ticked newsletter box becomes confirmed
   consent, and the action's handler runs.
3. Exactly one follow-up email confirms the action and carries the **Join
   DataTalks.Club Slack** button, which opens the DTC request page and never
   approves anything: ``onboarding-completed`` for the Slack request and a
   worksheet, or the domain's own confirmation (an event's or a course's
   "you're registered", the newsletter's Relay welcome) when the handler
   says so (``CompletionResult.followup``).  A proven click first confirms
   the address for every first touch (``courses.services.email_verification``),
   so the event, course and worksheet services register it at once.

A confirmation that creates a new account signs the clicking browser in, the
same as ``PendingCourseRegistration`` (accepted in the #670 tester review); an
existing account is never signed in by the link, and a signed-out start never
overwrites the answers an existing account already saved.

Completion is idempotent: the intent row is locked, a completed intent
returns what the first completion made, and both emails carry idempotency
keys derived from the intent.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from allauth.account.models import EmailAddress
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from accounts.services import newsletter_consent
from accounts.services.confirmed_accounts import account_for_confirmed_email
from accounts.services.email_verification import is_account_email_verified
from course_management.package_mail import mail_idempotency_key, send_package_mail

from .models import EntranceAnswers, PendingIntent
from .partners import PARTNER_CODE_KEY, run_partner_hooks
from .registry import ActionHandler, CompletionResult, get_handler

logger = logging.getLogger(__name__)

INTENT_TTL = timedelta(days=7)
MAX_SENDS = 5
RESEND_COOLDOWN = timedelta(seconds=60)
#: An expired link still offers a resend for this long; after it the
#: unconfirmed answers (personal data nobody can use) are deleted.
PURGE_AFTER = timedelta(days=30)
#: At most this many distinct requests mail one address per day, so varying
#: the context (a partner code, say) cannot flood someone else's inbox.
DAILY_ADDRESS_INTENTS = 5
VERIFY_PURPOSE = "onboarding-verify"
FOLLOWUP_PURPOSE = "onboarding-completed"
NEWSLETTER_SOURCE = "onboarding"
ENTRANCE_KEYS = ("who", "what", "work", "not_working")

SENT = "sent"
COOLDOWN = "cooldown"
LIMIT = "limit"
DONE = "done"


class IntentError(Exception):
    """A confirmation that cannot complete; ``code`` names the page state."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Completion:
    intent: PendingIntent
    user: Any
    created_account: bool
    already_done: bool

    @property
    def result(self) -> CompletionResult:
        return CompletionResult(url=self.intent.result_url, message=self.intent.result_message)


def normalized(email: str) -> str:
    return (email or "").strip().lower()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def site_url() -> str:
    return str(settings.COMMUNITY_BASE["SITE_URL"]).rstrip("/")


def slack_request_url() -> str:
    """The DTC Slack request page; never a Slack URL."""

    return f"{site_url()}{reverse('slack-access:application')}"


# ---- the questionnaire ----------------------------------------------------


def answers_for(user: Any) -> EntranceAnswers | None:
    if user is None or not getattr(user, "pk", None):
        return None
    return EntranceAnswers.objects.filter(user=user).first()


def member_email_verified(user: Any) -> bool:
    return bool(user is not None and user.email and is_account_email_verified(user, user.email))


def member_can_reuse(user: Any) -> bool:
    """A signed-in member with answers and a verified address skips both steps.

    One read: every event, course, worksheet and newsletter POST asks it, so it
    stays a single indexed lookup on the hot path.
    """

    if user is None or not getattr(user, "pk", None) or not (user.email or "").strip():
        return False
    return (
        EntranceAnswers.objects.filter(
            user_id=user.pk,
            user__emailaddress__email__iexact=user.email.strip(),
            user__emailaddress__verified=True,
        )
        .values_list("pk", flat=True)
        .first()
        is not None
    )


def action_title(intent: PendingIntent) -> str:
    """What the visitor asked for, for this intent ("register for <event>")."""

    handler = get_handler(intent.action)
    if handler is None:
        return ""
    try:
        return handler.describe(intent.context or {})
    except (LookupError, ValueError, TypeError, ValidationError):
        return handler.title


def address_has_account(intent: PendingIntent) -> bool:
    """Whether the intent's address already belongs to an account."""

    from django.contrib.auth import get_user_model

    if intent.user_id is not None:
        return True
    email = intent.email_normalized
    return (
        EmailAddress.objects.filter(email__iexact=email).exists()
        or get_user_model().objects.filter(email__iexact=email).exists()
    )


def _completes_at_once(handler: ActionHandler, user: Any) -> bool:
    """A signed-in member skips the emailed link when the address is already proven.

    Every action needs the account address verified; an event, course or
    worksheet also needs the address itself confirmed by one of our links
    (the first-touch rule, ``courses.services.email_verification``).
    """

    if user is None or not member_email_verified(user):
        return False
    if not handler.requires_confirmed_address:
        return True
    from courses.services import email_verification

    return email_verification.is_confirmed(user.email)


def entrance_payload(cleaned_data: dict[str, Any]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "who": str(cleaned_data.get("who") or "").strip(),
        "what": str(cleaned_data.get("what") or "").strip(),
        "work": str(cleaned_data.get("work") or "").strip(),
        "not_working": cleaned_data.get("not_working") is True,
    }
    if not payload["who"] or not payload["what"]:
        raise ValidationError("The questionnaire answers are required.")
    if not payload["work"] and not payload["not_working"]:
        raise ValidationError("Say where you work or study, or that you are not working.")
    return payload


def save_answers(user: Any, entrance: dict[str, Any], now: datetime | None = None):
    """Store the person's one current answer set (the latest submitted wins)."""

    now = now or timezone.now()
    values = {key: entrance.get(key) for key in ENTRANCE_KEYS}
    answers, _ = EntranceAnswers.objects.update_or_create(
        user=user,
        defaults={
            "who": str(values["who"] or "")[:500],
            "what": str(values["what"] or "")[:2000],
            "work": str(values["work"] or "")[:500],
            "not_working": values["not_working"] is True,
            "answered_at": now,
        },
    )
    return answers


# ---- starting an intent ---------------------------------------------------


def _handler(action: str) -> ActionHandler:
    handler = get_handler(action)
    if handler is None:
        raise LookupError(f"no onboarding handler for {action!r}")
    return handler


def clean_context(
    handler: ActionHandler, context: dict[str, Any] | None, email: str = ""
) -> dict[str, Any]:
    """The handler-validated context; a partner code only while it is usable.

    An unknown, expired, disabled or exhausted code, or one whose company
    domain rule ``email`` fails, is dropped silently (attribution only).
    """

    from .partner_codes import usable_code

    raw = dict(context or {})
    code = usable_code(raw.pop(PARTNER_CODE_KEY, ""), email)
    cleaned = handler.validate(raw)
    if code is not None:
        cleaned[PARTNER_CODE_KEY] = code.code
    return cleaned


def _confirm_url(token: str) -> str:
    return f"{site_url()}{reverse('onboarding:confirm', args=[token])}"


def _issue_token(intent: PendingIntent, now: datetime) -> str:
    token = secrets.token_urlsafe(32)
    intent.token_hash = _token_hash(token)
    intent.expires_at = now + INTENT_TTL
    intent.send_count = (intent.send_count or 0) + 1
    intent.last_sent_at = now
    return token


def _send_verify_mail(intent: PendingIntent, token: str) -> None:
    send_package_mail(
        purpose=VERIFY_PURPOSE,
        to=intent.email_normalized,
        context={"action_title": action_title(intent), "confirm_url": _confirm_url(token)},
        idempotency_key=mail_idempotency_key(
            VERIFY_PURPOSE, str(intent.pk), _token_hash(token)[:24]
        ),
        category="account",
        user=intent.user,
    )


def start_intent(
    *,
    action: str,
    email: str,
    user: Any = None,
    entrance: dict[str, Any] | None = None,
    answers: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
    newsletter: bool = False,
    now: datetime | None = None,
) -> PendingIntent:
    """Store a requested action; complete it now or email the confirm link.

    ``user`` is the signed-in starter (``None`` for a visitor).  A member whose
    account address is verified completes at once with no email to confirm.
    Anyone else gets one verification email.  A second submit for the same
    action, address and context replaces the answers and sends a fresh link
    (the old one stops working), up to ``MAX_SENDS``.
    """

    now = now or timezone.now()
    handler = _handler(action)
    if handler.newsletter_is_action and not newsletter:
        raise ValidationError("The newsletter needs its explicit consent box.")
    if user is not None and not getattr(user, "is_authenticated", False):
        user = None
    email_normalized = normalized(user.email if user is not None else email)
    if not email_normalized:
        raise ValidationError("An email address is required.")
    cleaned_context = clean_context(handler, context, email_normalized)
    fields: dict[str, Any] = {
        "entrance": dict(entrance or {}),
        "answers": dict(answers or {}),
        "newsletter_consent": newsletter is True,
        "consented_at": now if newsletter is True else None,
    }
    with transaction.atomic():
        PendingIntent.objects.filter(
            completed_at__isnull=True, expires_at__lt=now - PURGE_AFTER
        ).delete()
        if _completes_at_once(handler, user):
            intent = PendingIntent.objects.create(
                action=action,
                context=cleaned_context,
                email=user.email,
                email_normalized=email_normalized,
                user=user,
                token_hash=_token_hash(secrets.token_urlsafe(32)),
                expires_at=now + INTENT_TTL,
                **fields,
            )
            complete_intent(intent, proven=False, now=now)
            intent.refresh_from_db()
            return intent
        existing = (
            PendingIntent.objects.select_for_update()
            .filter(
                action=action,
                email_normalized=email_normalized,
                user=user,
                completed_at__isnull=True,
                expires_at__gt=now,
                context=cleaned_context,
            )
            .first()
        )
        if existing is not None:
            intent = existing
        else:
            intent = PendingIntent(
                action=action,
                context=cleaned_context,
                email=(user.email if user is not None else email).strip(),
                email_normalized=email_normalized,
                user=user,
            )
        for name, value in fields.items():
            setattr(intent, name, value)
        if (intent.pk is not None and intent.send_count >= MAX_SENDS) or not _address_budget_left(
            email_normalized, now, exclude_pk=intent.pk
        ):
            if intent.pk is None:
                # Kept without mailing: an explicit resend can still send it.
                intent.token_hash = _token_hash(secrets.token_urlsafe(32))
                intent.expires_at = now + INTENT_TTL
            intent.save()
            return intent
        token = _issue_token(intent, now)
        intent.save()
        _send_verify_mail(intent, token)
    return intent


def _address_budget_left(email_normalized: str, now: datetime, *, exclude_pk: int | None) -> bool:
    recent = PendingIntent.objects.filter(
        email_normalized=email_normalized, last_sent_at__gte=now - timedelta(days=1)
    )
    if exclude_pk is not None:
        recent = recent.exclude(pk=exclude_pk)
    return recent.count() < DAILY_ADDRESS_INTENTS


def resend(intent: PendingIntent, now: datetime | None = None) -> str:
    """Send a fresh link; return ``sent``, ``cooldown``, ``limit`` or ``done``."""

    now = now or timezone.now()
    with transaction.atomic():
        intent = PendingIntent.objects.select_for_update().get(pk=intent.pk)
        if intent.completed_at is not None:
            return DONE
        if intent.send_count >= MAX_SENDS:
            return LIMIT
        if intent.last_sent_at and now - intent.last_sent_at < RESEND_COOLDOWN:
            return COOLDOWN
        if not _address_budget_left(intent.email_normalized, now, exclude_pk=intent.pk):
            return LIMIT
        token = _issue_token(intent, now)
        intent.save()
        _send_verify_mail(intent, token)
    return SENT


def decline(intent: PendingIntent) -> bool:
    """The address owner says "this wasn't me": discard the request, create nothing."""

    with transaction.atomic():
        deleted, _ = PendingIntent.objects.filter(pk=intent.pk, completed_at__isnull=True).delete()
    return bool(deleted)


def intent_for_token(token: str) -> PendingIntent | None:
    if not token:
        return None
    return PendingIntent.objects.filter(token_hash=_token_hash(token)).first()


def is_usable(intent: PendingIntent | None, now: datetime | None = None) -> bool:
    now = now or timezone.now()
    return bool(intent is not None and intent.completed_at is None and intent.expires_at > now)


# ---- completing an intent -------------------------------------------------


def _mark_member_address_verified(user: Any, email: str) -> None:
    address = EmailAddress.objects.filter(user=user, email__iexact=email).first()
    if address is None:
        has_primary = EmailAddress.objects.filter(user=user, primary=True).exists()
        EmailAddress.objects.create(user=user, email=email, verified=True, primary=not has_primary)
    elif not address.verified:
        address.verified = True
        address.save(update_fields=["verified"])


def _resolve_account(intent: PendingIntent, *, proven: bool) -> tuple[Any, bool]:
    if intent.user_id is not None:
        user = intent.user
        if user is None or normalized(user.email) != intent.email_normalized:
            # The account address changed after the link was sent: the new
            # address has to be verified on its own.
            raise IntentError("changed")
        if proven:
            _mark_member_address_verified(user, intent.email_normalized)
        return user, False
    user, created = account_for_confirmed_email(intent.email_normalized)
    if user is None:
        raise IntentError("ambiguous")
    return user, created


def _confirm_address(intent: PendingIntent, now: datetime) -> None:
    """The click is one of our confirmation links: the address is confirmed.

    The first-touch state (``courses.services.email_verification``) is what
    the event, course and worksheet services ask, so they register a proven
    address at once; whatever else waited on the address (an event seat, a
    course sign-up) is confirmed with it, as any of our links does.
    """

    from courses.services import email_verification

    email_verification.confirm_address(
        intent.email_normalized,
        method=email_verification.EmailVerification.Method.ONBOARDING_LINK,
        now=now,
    )


def _apply_newsletter(
    user: Any, intent: PendingIntent, handler: ActionHandler, *, proven: bool, now: datetime
) -> None:
    """Only an explicit tick subscribes; a Relay opt-out always wins.

    A handler that owns the consent (the newsletter's list signup, the
    download's interest signup) pushes it through its own one pipeline, so
    the engine adds nothing.  Otherwise the account records the tick and the
    push after commit first checks Relay for an opt-out
    (``newsletter_consent.activate_signup_consent``).  A member's own tick on
    an account whose address was never clicked still gets the
    ``newsletter-confirm`` email first (no push before that click).
    """

    if not intent.newsletter_consent or handler.owns_newsletter_consent:
        return
    if user.newsletter_subscribed:
        return
    if proven or newsletter_consent.email_signup_already_confirmed(user):
        newsletter_consent.activate_signup_consent(user, source=NEWSLETTER_SOURCE, now=now)
    elif newsletter_consent.newsletter_state(user) == newsletter_consent.STATE_OFF:
        # Pending until its own emailed link; nothing reaches Relay before it.
        newsletter_consent.record_signup_email_choice(
            user, subscribe=True, now=now, source=NEWSLETTER_SOURCE
        )


def _send_followup(intent: PendingIntent, user: Any, handler: ActionHandler) -> None:
    result_url = intent.result_url
    if result_url.startswith("/"):
        result_url = f"{site_url()}{result_url}"
    if handler.kind == "slack":
        # The Join button opens the request itself: it is the only link.
        result_url = ""
    send_package_mail(
        purpose=FOLLOWUP_PURPOSE,
        to=intent.email_normalized,
        context={
            "result_message": intent.result_message,
            "result_url": result_url,
            "result_label": handler.result_label or "See it on DataTalks.Club",
            "slack_url": slack_request_url(),
            # Block-tag-only flag: the Slack request's own wording.
            "slack_request": handler.kind == "slack",
        },
        idempotency_key=mail_idempotency_key(FOLLOWUP_PURPOSE, str(intent.pk)),
        category="account",
        user=user,
    )


def complete_intent(
    intent: PendingIntent, *, proven: bool = True, now: datetime | None = None
) -> Completion:
    """Run the requested action once; a repeat returns the first result.

    ``proven`` is an emailed confirmation click (the address is verified now);
    ``False`` is a signed-in member whose account address was verified
    before.  Raises ``IntentError`` (``expired``, ``changed``, ``ambiguous``)
    when the intent cannot complete.
    """

    now = now or timezone.now()
    with transaction.atomic():
        intent = (
            PendingIntent.objects.select_for_update(of=("self",))
            .select_related("user")
            .get(pk=intent.pk)
        )
        if intent.completed_at is not None:
            return Completion(intent, intent.user, False, True)
        if intent.expires_at <= now:
            raise IntentError("expired")
        handler = _handler(intent.action)
        user, created = _resolve_account(intent, proven=proven)
        if proven:
            _confirm_address(intent, now)
        if intent.entrance and (created or intent.user_id is not None or answers_for(user) is None):
            # A signed-out start for an existing account never replaces the
            # answers that account saved: anyone can type someone else's
            # address, so the click only fills answers the account lacks.
            save_answers(user, intent.entrance, now)
        _apply_newsletter(user, intent, handler, proven=proven, now=now)
        result = handler.complete(user, intent)
        run_partner_hooks(user, intent)
        intent.user = user
        intent.completed_at = now
        intent.verified_at = now if proven else None
        intent.result_url = result.url[:500]
        intent.result_message = result.message[:500]
        intent.entrance = {}
        intent.answers = {}
        intent.save(
            update_fields=[
                "user",
                "completed_at",
                "verified_at",
                "result_url",
                "result_message",
                "entrance",
                "answers",
            ]
        )
        if result.followup:
            _send_followup(intent, user, handler)
    logger.info(
        "onboarding_intent_completed",
        extra={"intent_id": intent.pk, "action": intent.action, "user_id": user.pk},
    )
    return Completion(intent, user, created, False)
