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
from django.db import DEFAULT_DB_ALIAS, router, transaction
from django.db.models import Exists, OuterRef, Q, Subquery
from django.urls import reverse
from django.utils import timezone

from accounts.services import newsletter_consent
from accounts.services.confirmed_accounts import account_for_confirmed_email
from accounts.services.email_verification import is_account_email_verified
from course_management.package_mail import mail_idempotency_key

from .jobs import queue_mail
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


@dataclass(frozen=True)
class StartResult:
    intent: PendingIntent
    confirmation_queued: bool = False


def normalized(email: str) -> str:
    return (email or "").strip().lower()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def site_url() -> str:
    return str(settings.COMMUNITY_BASE["SITE_URL"]).rstrip("/")


def slack_request_url() -> str:
    """The DTC Slack request page; never a Slack URL."""

    return f"{site_url()}{reverse('slack-access:application')}"


def slack_join_url() -> str:
    """The Join Slack section of /slack, where a person without a request starts."""

    from .slack_join import join_url  # it reads this module's intent services

    return f"{site_url()}{join_url()}"


# ---- the questionnaire ----------------------------------------------------


def answers_for(user: Any) -> EntranceAnswers | None:
    if user is None or not getattr(user, "pk", None):
        return None
    return EntranceAnswers.objects.filter(user=user).first()


@dataclass(frozen=True)
class MemberState:
    """What the questionnaire and a submit ask about a signed-in member, in one read."""

    answers: EntranceAnswers | None
    email_verified: bool
    address_confirmed: bool

    @property
    def can_reuse(self) -> bool:
        return self.answers is not None and self.email_verified


_MEMBER_STATE_ATTR = "_onboarding_member_state"
_NO_MEMBER = MemberState(answers=None, email_verified=False, address_confirmed=False)


def member_state(user: Any) -> MemberState:
    """The member's saved answers, verified account address and confirmed address.

    One read for the questionnaire's ``member_can_reuse``, ``answers_for``,
    ``member_email_verified`` and the first-touch ``is_confirmed`` (they were
    four round trips on every submit, intake 3ce11420).  Kept on the user
    object for the rest of the request; ``save_answers`` drops it.
    """

    if user is None or not getattr(user, "pk", None) or not (user.email or "").strip():
        return _NO_MEMBER
    cached = getattr(user, _MEMBER_STATE_ATTR, None)
    if isinstance(cached, MemberState):
        return cached
    from django.contrib.auth import get_user_model

    from courses.models.email_verification import EmailVerification

    email = user.email.strip()
    row = (
        get_user_model()
        .objects.filter(pk=user.pk)
        .select_related("entrance_answers")
        .annotate(
            _ob_verified=Exists(
                EmailAddress.objects.filter(
                    user_id=OuterRef("pk"), email__iexact=email, verified=True
                )
            ),
            _ob_confirmed=Exists(
                EmailVerification.objects.filter(
                    email_normalized=normalized(email), confirmed_at__isnull=False
                )
            ),
        )
        .first()
    )
    if row is None:
        return _NO_MEMBER
    try:
        answers = row.entrance_answers
    except EntranceAnswers.DoesNotExist:
        answers = None
    state = MemberState(
        answers=answers,
        email_verified=bool(row._ob_verified),
        address_confirmed=bool(row._ob_confirmed),
    )
    setattr(user, _MEMBER_STATE_ATTR, state)
    return state


def forget_member_state(user: Any) -> None:
    if user is not None and hasattr(user, _MEMBER_STATE_ATTR):
        delattr(user, _MEMBER_STATE_ATTR)


def member_email_verified(user: Any) -> bool:
    if user is None or not user.email:
        return False
    if isinstance(getattr(user, _MEMBER_STATE_ATTR, None), MemberState):
        return member_state(user).email_verified
    return is_account_email_verified(user, user.email)


def member_can_reuse(user: Any) -> bool:
    """A signed-in member with answers and a verified address skips both steps.

    One read (``member_state``): every event, course, worksheet and newsletter
    POST asks it, so it stays a single indexed lookup on the hot path.
    """

    return member_state(user).can_reuse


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

    if user is None:
        return False
    state = member_state(user)
    if not state.email_verified:
        return False
    return state.address_confirmed or not handler.requires_confirmed_address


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
    """Store the person's one current answer set (the latest submitted wins).

    One ``INSERT ... ON CONFLICT (user_id) DO UPDATE`` instead of
    ``update_or_create``'s savepoint, read, savepoint, write and two releases
    (intake 3ce11420).  The saved row is cached on the user, so a handler
    that reads the answers next (the Slack request) does not read them again.
    """

    from django.db import connection

    now = now or timezone.now()
    values = {key: entrance.get(key) for key in ENTRANCE_KEYS}
    answers = EntranceAnswers(
        user=user,
        who=str(values["who"] or "")[:500],
        what=str(values["what"] or "")[:2000],
        work=str(values["work"] or "")[:500],
        not_working=values["not_working"] is True,
        answered_at=now,
        updated_at=now,
    )
    ops = connection.ops
    table = ops.quote_name(EntranceAnswers._meta.db_table)
    stamp = ops.adapt_datetimefield_value(now)
    upsert = (
        f"INSERT INTO {table} "
        "(user_id, who, what, work, not_working, answered_at, updated_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s) "
        "ON CONFLICT (user_id) DO UPDATE SET who = excluded.who, what = excluded.what, "
        "work = excluded.work, not_working = excluded.not_working, "
        "answered_at = excluded.answered_at, updated_at = excluded.updated_at "
        "RETURNING id"
    )
    params = [
        user.pk,
        answers.who,
        answers.what,
        answers.work,
        answers.not_working,
        stamp,
        stamp,
    ]
    with connection.cursor() as cursor:
        cursor.execute(upsert, params)
        (answers.pk,) = cursor.fetchone()
    answers._state.adding = False
    answers._state.db = DEFAULT_DB_ALIAS
    EntranceAnswers.user.field.remote_field.set_cached_value(user, answers)
    forget_member_state(user)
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


def _send_verify_mail(intent: PendingIntent, token: str) -> bool:
    from community_base.mail.models import EmailDelivery

    delivery = queue_mail(
        purpose=VERIFY_PURPOSE,
        to=intent.email_normalized,
        context={"action_title": action_title(intent), "confirm_url": _confirm_url(token)},
        idempotency_key=mail_idempotency_key(
            VERIFY_PURPOSE, str(intent.pk), _token_hash(token)[:24]
        ),
        category="account",
        user=intent.user,
        extra=({"reply_to": settings.SITE_CONTACT_EMAIL} if settings.SITE_CONTACT_EMAIL else None),
    )
    return delivery.state == EmailDelivery.State.PENDING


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
) -> StartResult:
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
    # Read before the transaction (the standby until the first write): the
    # member state is one read, and expired intents are purged by the
    # worker's daily schedule, not here (intake 3ce11420).
    at_once = _completes_at_once(handler, user)
    if not at_once:
        from core.mail_templates import published_version
        from core.runtime_config import get_bool_setting

        # Prime the package's mail resolvers while these configuration reads
        # can still use the standby. The enqueue uses the same cached policy.
        published_version(VERIFY_PURPOSE)
        get_bool_setting("relay.transactional_dry_run")
    with transaction.atomic():
        if at_once:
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
            # Created in this transaction: nobody else can see or lock it.
            return StartResult(_complete(intent, handler, proven=False, now=now).intent)
        existing, recent = _existing_and_recent(
            action, email_normalized, user, cleaned_context, now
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
        if (
            intent.pk is not None and intent.send_count >= MAX_SENDS
        ) or recent >= DAILY_ADDRESS_INTENTS:
            if intent.pk is None:
                # Kept without mailing: an explicit resend can still send it.
                intent.token_hash = _token_hash(secrets.token_urlsafe(32))
                intent.expires_at = now + INTENT_TTL
            intent.save()
            return StartResult(intent)
        token = _issue_token(intent, now)
        intent.save()
        confirmation_queued = _send_verify_mail(intent, token)
    return StartResult(intent, confirmation_queued=confirmation_queued)


def _existing_and_recent(
    action: str,
    email_normalized: str,
    user: Any,
    context: dict[str, Any],
    now: datetime,
) -> tuple[PendingIntent | None, int]:
    """The open intent this submit reuses, and the address's other sends today.

    One locked read for what were two statements (the reusable intent and the
    daily-budget count): every intent of the address that is either open or
    mailed in the last day.  The reusable one is the first open intent for
    the same action, starter and context; the budget counts the others mailed
    in the window, as ``_address_budget_left`` does.
    """

    user_id = user.pk if user is not None else None
    since = now - timedelta(days=1)
    rows = list(
        PendingIntent.objects.select_for_update()
        .filter(email_normalized=email_normalized)
        .filter(
            Q(last_sent_at__gte=since)
            | Q(action=action, user_id=user_id, completed_at__isnull=True, expires_at__gt=now)
        )
        .order_by("pk")
    )
    existing = next(
        (
            row
            for row in rows
            if row.action == action
            and row.user_id == user_id
            and row.completed_at is None
            and row.expires_at > now
            and row.context == context
        ),
        None,
    )
    recent = sum(
        1
        for row in rows
        if row.last_sent_at is not None
        and row.last_sent_at >= since
        and (existing is None or row.pk != existing.pk)
    )
    return existing, recent


def purge_expired(now: datetime | None = None) -> int:
    """Delete unconfirmed intents whose link expired ``PURGE_AFTER`` ago.

    Run by the worker's daily ``onboarding.purge-expired`` schedule; a submit
    no longer pays for it (intake 3ce11420).
    """

    now = now or timezone.now()
    with transaction.atomic():
        # A resend can extend the expiration while the worker is running.
        # Keep the rows locked from selection through Django's delete.
        stale = list(
            PendingIntent.objects.select_for_update()
            .filter(completed_at__isnull=True, expires_at__lt=now - PURGE_AFTER)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        deleted, _ = PendingIntent.objects.filter(pk__in=stale).delete()
    return deleted


def _address_budget_left(email_normalized: str, now: datetime, *, exclude_pk: int | None) -> bool:
    recent = PendingIntent.objects.filter(
        email_normalized=email_normalized, last_sent_at__gte=now - timedelta(days=1)
    )
    if exclude_pk is not None:
        recent = recent.exclude(pk=exclude_pk)
    return recent.count() < DAILY_ADDRESS_INTENTS


def resend(intent: PendingIntent, now: datetime | None = None, *, from_link: bool = False) -> str:
    """Send a fresh link; return ``sent``, ``cooldown``, ``limit`` or ``done``."""

    now = now or timezone.now()
    with transaction.atomic():
        if from_link:
            intent = _locked_link_intent(intent)
        else:
            current = PendingIntent.objects.select_for_update().filter(pk=intent.pk).first()
            if current is None:
                raise IntentError("invalid")
            intent = current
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
        intent = _locked_link_intent(intent)
        if intent.completed_at is not None:
            return False
        intent.delete()
    return True


def intent_for_token(token: str) -> PendingIntent | None:
    """The intent an emailed link names.

    The confirm route reads the standby until its first write
    (``DB_REPLICA_UNTIL_WRITE_URL_NAMES``); a link clicked before the standby
    replayed the submit that issued it is looked up again on the primary
    before the page says the link is unknown (intake 3ce11420).
    """

    if not token:
        return None
    token_hash = _token_hash(token)
    intent = PendingIntent.objects.filter(token_hash=token_hash).first()
    if intent is None and _reads_standby():
        intent = PendingIntent.objects.using(DEFAULT_DB_ALIAS).filter(token_hash=token_hash).first()
    return intent


def _reads_standby() -> bool:
    """Whether this request's reads go to the standby right now."""

    return router.db_for_read(PendingIntent) != DEFAULT_DB_ALIAS


def _locked_link_intent(intent: PendingIntent) -> PendingIntent:
    # A standby lookup can still see a token replaced by a resend, or a row
    # removed by a decline or purge. Only the current link can mutate it.
    locked = (
        PendingIntent.objects.select_for_update(of=("self",))
        .select_related("user")
        .filter(pk=intent.pk, token_hash=intent.token_hash)
        .first()
    )
    if locked is None:
        raise IntentError("invalid")
    return locked


def is_usable(intent: PendingIntent | None, now: datetime | None = None) -> bool:
    now = now or timezone.now()
    return bool(intent is not None and intent.completed_at is None and intent.expires_at > now)


# ---- completing an intent -------------------------------------------------


def _mark_member_address_verified(user: Any, email: str) -> None:
    """One conditional ``UPDATE``; only an account without the address row adds it."""

    matching = EmailAddress.objects.filter(user=user, email__iexact=email).order_by("pk")
    if EmailAddress.objects.filter(pk=Subquery(matching.values("pk")[:1])).update(verified=True):
        return
    has_primary = EmailAddress.objects.filter(user=user, primary=True).exists()
    EmailAddress.objects.create(user=user, email=email, verified=True, primary=not has_primary)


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


def _send_followup(intent: PendingIntent) -> None:
    """Queue the one follow-up email as one job row, written with the intent.

    The worker builds and records it (``send_followup_mail``), so a Slack
    completion holds the Slack graph lock across one INSERT, not across the
    delivery's reads and writes (intake 3ce11420).
    """

    from .jobs import queue_followup

    queue_followup(intent.pk)


def send_followup_mail(intent_id: int) -> str:
    """The worker half of ``_send_followup``: record the follow-up delivery.

    Keyed per intent (``onboarding-completed:<intent>``), so a retried job
    replays the first delivery and never sends twice.
    """

    intent = (
        PendingIntent.objects.select_related("user")
        .filter(pk=intent_id, completed_at__isnull=False)
        .first()
    )
    if intent is None:
        return "skipped"
    handler = get_handler(intent.action)
    if handler is None:
        return "skipped"
    result_url = intent.result_url
    if result_url.startswith("/"):
        result_url = f"{site_url()}{result_url}"
    if handler.kind == "slack":
        # The Join button opens the request itself: it is the only link.
        result_url = ""
        slack_url = slack_request_url()
    else:
        # Any other action's Join button opens the Join Slack section of
        # /slack, where the person completes their profile to request access.
        slack_url = slack_join_url()
    with transaction.atomic():
        queue_mail(
            purpose=FOLLOWUP_PURPOSE,
            to=intent.email_normalized,
            context={
                "result_message": intent.result_message,
                "result_url": result_url,
                "result_label": handler.result_label or "See it on DataTalks.Club",
                "slack_url": slack_url,
                # Block-tag-only flag: the Slack request's own wording.
                "slack_request": handler.kind == "slack",
            },
            idempotency_key=mail_idempotency_key(FOLLOWUP_PURPOSE, str(intent.pk)),
            category="account",
            user=intent.user,
        )
    return "sent"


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
    handler = _handler(intent.action)
    # What the handler reads before it writes (a course's campaign and page)
    # is read here, on the standby, before the transaction (intake 3ce11420).
    handler.prepare(intent)
    with transaction.atomic():
        intent = _locked_link_intent(intent)
        if intent.completed_at is not None:
            return Completion(intent, intent.user, False, True)
        if intent.expires_at <= now:
            raise IntentError("expired")
        completion = _complete(intent, handler, proven=proven, now=now)
    return completion


def _complete(
    intent: PendingIntent, handler: ActionHandler, *, proven: bool, now: datetime
) -> Completion:
    """Complete an intent this transaction holds (locked, or created in it)."""

    user, created = _resolve_account(intent, proven=proven)
    if proven:
        _confirm_address(intent, now)
        # The address row is locked by this transaction now; the handler
        # does not lock it again.
        intent.verified_at = now
    else:
        intent.verified_at = None
    if intent.entrance and (created or intent.user_id is not None or answers_for(user) is None):
        # A signed-out start for an existing account never replaces the
        # answers that account saved: anyone can type someone else's
        # address, so the click only fills answers the account lacks.
        save_answers(user, intent.entrance, now)
    if created:
        _note_new_account(user)
    _apply_newsletter(user, intent, handler, proven=proven, now=now)
    result = handler.complete(user, intent)
    run_partner_hooks(user, intent)
    intent.user = user
    intent.completed_at = now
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
        _send_followup(intent)
    transaction.on_commit(
        lambda: logger.info(
            "onboarding_intent_completed",
            extra={"intent_id": intent.pk, "action": intent.action, "user_id": user.pk},
        ),
        robust=True,
    )
    return Completion(intent, user, created, False)


def _note_new_account(user: Any) -> None:
    """An account made in this transaction has no learner profile row yet.

    Cached as absent, so a handler that fills the profile writes it with one
    ``INSERT`` instead of reading for it first.
    """

    from courses.models.learner_profile import LearnerProfile

    LearnerProfile.user.field.remote_field.set_cached_value(user, None)
    # Nor entrance answers, unless the engine just saved them (and cached them).
    answers = EntranceAnswers.user.field.remote_field
    if not answers.is_cached(user):
        answers.set_cached_value(user, None)
