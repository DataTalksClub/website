"""Course and community emails: the signup-onboarding double opt-in.

Owner rule (2026-11-26, final): the onboarding step after signup says plainly
that the member will receive emails about their course and the DataTalks.Club
community (the weekly newsletter) and can unsubscribe anytime, with a
pre-ticked box.  Receiving them starts only after the member **confirms by
clicking an emailed link** -- everyone, social signups included:

* an email + password signup has already clicked its account verification
  email before it can sign in and reach onboarding; that one click confirms
  both, so the subscription is active at once;
* a social (Google/GitHub/Slack) signup gets one short "Confirm to get course
  and community emails" message (``newsletter-confirm``); until the link is
  clicked the subscription is pending.

On confirmation the consent is recorded: the notice version, the confirmation
time and the source ``signup onboarding``.  Unticking means no subscription and
no email.  The account settings page shows pending/active and unsubscribes.
The design note is ``_docs/design/specs/signed-in-home.md`` §7.3a.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from allauth.socialaccount.models import SocialAccount
from django.conf import settings
from django.core import signing
from django.urls import reverse
from django.utils import timezone

SIGNUP_ONBOARDING_SOURCE = "signup onboarding"
CONFIRM_PURPOSE = "newsletter-confirm"
CONFIRM_SALT = "accounts.newsletter-confirm"
CONFIRM_MAX_AGE_SECONDS = 7 * 24 * 3600
CONFIRM_MAIL_HANDLER = "accounts.newsletter_confirm_mail"
CONFIRM_MAIL_MAX_ATTEMPTS = 10

STATE_ACTIVE = "active"
STATE_PENDING = "pending"
STATE_OFF = "off"

_FIELDS = (
    "newsletter_subscribed",
    "newsletter_confirmation_sent_at",
    "newsletter_consent_version",
    "newsletter_consent_source",
    "newsletter_consented_at",
)


def newsletter_state(user) -> str:
    if user.newsletter_subscribed:
        return STATE_ACTIVE
    if user.newsletter_confirmation_sent_at is not None:
        return STATE_PENDING
    return STATE_OFF


def user_needs_email_confirmation(user) -> bool:
    """Whether ``user`` is a signed-in member with a pending email confirmation.

    Uses only columns already loaded on ``User`` (zero extra SQL queries).
    """

    if (
        user is None
        or not getattr(user, "is_authenticated", False)
        or not getattr(user, "pk", None)
    ):
        return False
    if not (getattr(user, "email", "") or "").strip():
        return False
    return newsletter_state(user) == STATE_PENDING


def email_signup_already_confirmed(user) -> bool:
    """An email + password account whose verification link was clicked."""

    from allauth.account.utils import has_verified_email

    if not user.has_usable_password():
        # A social-only account confirms through the newsletter link instead;
        # the cheapest check (no query) decides that first.
        return False
    if SocialAccount.objects.filter(user=user).exists():
        return False
    return bool(has_verified_email(user, user.email))


ACCOUNT_SETTINGS_SOURCE = "account settings"


def _activate(user, now, source=None) -> None:
    user.newsletter_subscribed = True
    user.newsletter_confirmation_sent_at = None
    user.newsletter_consent_version = settings.SIGNUP_NEWSLETTER_CONSENT_VERSION
    user.newsletter_consent_source = (
        source or user.newsletter_consent_source or SIGNUP_ONBOARDING_SOURCE
    )
    user.newsletter_consented_at = now


def unsubscribe(user) -> None:
    """The member's own account-page opt-out; Relay is told after commit.

    This is the only "no" the site pushes as an unsubscribe: an unticked
    onboarding or event box is not one (email-audience-merge.md rule 6).
    """

    from accounts.services.newsletter_relay import queue_account_opt_out

    user.newsletter_subscribed = False
    user.newsletter_confirmation_sent_at = None
    user.save(update_fields=["newsletter_subscribed", "newsletter_confirmation_sent_at"])
    queue_account_opt_out(user)


def confirmation_token(user) -> str:
    return signing.dumps({"u": user.pk, "e": (user.email or "").lower()}, salt=CONFIRM_SALT)


def _send_confirmation(user, *, nonce: str = "") -> None:
    from course_management.package_mail import mail_idempotency_key, send_package_mail

    site = str(settings.COMMUNITY_BASE["SITE_URL"]).rstrip("/")
    token = confirmation_token(user)
    confirm_url = f"{site}{reverse('newsletter_confirm')}?{urlencode({'token': token})}"
    key_parts = [CONFIRM_PURPOSE, str(user.pk), token[-24:]]
    if nonce:
        key_parts.append(nonce)
    send_package_mail(
        purpose=CONFIRM_PURPOSE,
        to=user.email,
        context={"confirm_url": confirm_url},
        idempotency_key=mail_idempotency_key(*key_parts),
        category="account",
        user=user,
        extra=({"reply_to": settings.SITE_CONTACT_EMAIL} if settings.SITE_CONTACT_EMAIL else None),
    )


def resend_signup_confirmation(user, *, now=None) -> bool:
    """Resend the pending ``newsletter-confirm`` email for ``user``."""

    import uuid

    if newsletter_state(user) != STATE_PENDING or not user.email:
        return False
    now = now or timezone.now()
    user.newsletter_confirmation_sent_at = now
    user.save(update_fields=["newsletter_confirmation_sent_at"])
    _send_confirmation(user, nonce=uuid.uuid4().hex[:12])
    return True


def _queue_confirmation_mail(user, now) -> None:
    """Queue ``newsletter-confirm`` as one durable job inside the caller's transaction.

    Inline ``send_package_mail`` spends ~10 primary statements (delivery check,
    template publication, operational settings, savepoint-wrapped job intent
    and delivery insert); deferring it to a single ``INSERT ... ON CONFLICT``
    job keeps the welcome POST lean and submits the email off-request.
    """

    from courses.services.registration_flow import insert_job_intent_once

    key = f"newsletter-confirm-mail:{user.pk}:{int(now.timestamp() * 1_000_000)}"
    insert_job_intent_once(
        CONFIRM_MAIL_HANDLER,
        key,
        {"user_id": user.pk},
        max_attempts=CONFIRM_MAIL_MAX_ATTEMPTS,
    )


def send_pending_signup_confirmation(user_id: int) -> str:
    """Job handler body: send the pending ``newsletter-confirm`` email off-request."""

    from accounts.models import User

    user = User.objects.filter(pk=user_id).first()
    if user is None or newsletter_state(user) != STATE_PENDING or not (user.email or "").strip():
        return "skipped"
    _send_confirmation(user)
    return "sent"


def record_signup_email_choice(
    user,
    *,
    subscribe: bool,
    now=None,
    source: str = SIGNUP_ONBOARDING_SOURCE,
    already_confirmed: bool | None = None,
    defer_confirmation_mail: bool = False,
) -> str:
    """Apply the onboarding (or settings) box; return the resulting state.

    The pending state remembers its source so the confirmation records where
    the consent was asked.

    ``already_confirmed`` reuses a caller's pre-write
    :func:`email_signup_already_confirmed` read, so a form that must ask can
    check before its first write (standby) instead of after it (primary);
    ``None`` computes it here, as before.

    ``defer_confirmation_mail`` queues ``newsletter-confirm`` through one
    durable job in the same transaction as ``user.save()`` so the request
    avoids inline package-mail primary round trips.
    """

    now = now or timezone.now()
    if not subscribe:
        if (
            not user.newsletter_subscribed
            and user.newsletter_confirmation_sent_at is None
            and user.newsletter_consent_version == ""
            and user.newsletter_consent_source == ""
            and user.newsletter_consented_at is None
        ):
            return STATE_OFF
        user.newsletter_subscribed = False
        user.newsletter_confirmation_sent_at = None
        user.newsletter_consent_version = ""
        user.newsletter_consent_source = ""
        user.newsletter_consented_at = None
    else:
        if already_confirmed is None:
            already_confirmed = email_signup_already_confirmed(user)
        if already_confirmed:
            _activate(user, now, source)
        else:
            if newsletter_state(user) == STATE_PENDING and user.newsletter_consent_source == source:
                return STATE_PENDING
            user.newsletter_subscribed = False
            user.newsletter_confirmation_sent_at = now
            user.newsletter_consent_source = source
            user.newsletter_consent_version = ""
            user.newsletter_consented_at = None
            if defer_confirmation_mail:
                from django.db import transaction

                with transaction.atomic():
                    user.save(update_fields=list(_FIELDS))
                    _queue_confirmation_mail(user, now)
                return newsletter_state(user)
            _send_confirmation(user)
    user.save(update_fields=list(_FIELDS))
    # Only an active (confirmed) consent reaches Relay; pending never does.
    _push_if_active(user)
    return newsletter_state(user)


def record_confirmed_consent(user, *, source: str, now=None) -> None:
    """Activate a subscription whose address an emailed click just proved.

    Used when the click that confirms a course registration also confirms
    the newsletter box ticked on the same form.
    """

    _activate(user, now or timezone.now(), source)
    user.save(update_fields=list(_FIELDS))
    _push_if_active(user)


def activate_signup_consent(user, *, source: str, now=None) -> bool:
    """Activate a signup form's explicit newsletter box; push it unless Relay opted out.

    The onboarding engine's consent (issue #670): the account records the
    decision now, and the push after commit first checks Relay for an
    unsubscribe, bounce or complaint, which always wins over a form's box
    (``newsletter_relay.queue_account_consent_checked``).  An already-active
    subscription is left as it is.  Returns whether anything changed.
    """

    if user.newsletter_subscribed:
        return False
    _activate(user, now or timezone.now(), source)
    user.save(update_fields=list(_FIELDS))
    _push_if_active(user)
    return True


def record_list_signup(user, *, source: str, now=None) -> bool:
    """Record a confirmed signup that the newsletter's own Relay pipeline delivers.

    The newsletter form's signup goes to Relay through its one queued list
    call (``core.newsletter.queue_newsletter_subscription``); the account only
    remembers the decision so later forms do not ask again.  Nothing is
    pushed from here: a second push would be a second pipeline.  An
    already-active subscription is left as it is.  Returns whether anything
    changed.
    """

    if user.newsletter_subscribed:
        return False
    _activate(user, now or timezone.now(), source)
    user.save(update_fields=list(_FIELDS))
    return True


def _push_if_active(user) -> None:
    """Push an active consent after commit.

    A box ticked on a signup or registration form never overrides an
    unsubscribe, bounce or complaint Relay already holds (#670): its push
    checks first.  Only the member's own choice on the account page pushes
    directly, so turning the newsletter back on there still works.
    """

    from accounts.services.newsletter_relay import (
        queue_account_consent,
        queue_account_consent_checked,
    )

    if newsletter_state(user) != STATE_ACTIVE:
        return
    if user.newsletter_consent_source == ACCOUNT_SETTINGS_SOURCE:
        queue_account_consent(user)
    else:
        queue_account_consent_checked(user)


class NewsletterConfirmError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _queue_confirmed_registration_contacts(registration_ids: list[int]) -> None:
    """Queue ``registration-contacts`` jobs for confirmed registrations in one transaction.

    Uses ``insert_job_intent_once`` (one ``INSERT ... ON CONFLICT`` per
    registration in a single transaction) instead of calling
    ``queue_registration_contacts`` in a loop (which spent six primary
    statements and its own transaction per registration).
    """

    from django.db import transaction

    from courses.services.registration_contacts import (
        HANDLER,
        MAX_ATTEMPTS,
        report_contacts_failure,
    )
    from courses.services.registration_flow import insert_job_intent_once

    try:
        with transaction.atomic():
            for registration_id in registration_ids:
                key = f"registration-contacts:{registration_id}:newsletter-confirmed"
                insert_job_intent_once(
                    HANDLER,
                    key,
                    {"registration_id": registration_id},
                    max_attempts=MAX_ATTEMPTS,
                )
    except Exception as error:
        for registration_id in registration_ids:
            report_contacts_failure(registration_id, error)


def confirm_from_token(token: str, now=None):
    """Activate the subscription a confirm link names; return the user."""

    from accounts.models import User

    try:
        payload = signing.loads(token or "", salt=CONFIRM_SALT, max_age=CONFIRM_MAX_AGE_SECONDS)
    except signing.SignatureExpired as error:
        raise NewsletterConfirmError("expired") from error
    except signing.BadSignature as error:
        raise NewsletterConfirmError("invalid") from error
    user = User.objects.filter(pk=payload.get("u")).first()
    if user is None or (user.email or "").lower() != payload.get("e"):
        raise NewsletterConfirmError("invalid")
    if not user.newsletter_subscribed:
        from courses.models.cohort import CourseRegistration

        # Pure read before the first write: on GET /accounts/newsletter/confirm/
        # this rides the local standby instead of adding a primary round trip
        # after ``user.save()``.
        registration_ids = list(
            CourseRegistration.objects.filter(user=user, email_confirmed=True).values_list(
                "pk", flat=True
            )
        )
        _activate(user, now or timezone.now())
        user.save(update_fields=list(_FIELDS))
        _push_if_active(user)
        if registration_ids:
            _queue_confirmed_registration_contacts(registration_ids)
    return user


# The one switch for a member with no recorded newsletter decision: whether a
# course or event registration must tick the newsletter box.  Owner ruling
# 2026-09-02 (signed-in-home.md §8.4 / §13-Q1) keeps it required; spec 04
# ("marketing consent is never required") says optional.  Flip to False to
# make the box optional for undecided members.
UNDECIDED_REGISTRATION_CONSENT_REQUIRED = True


def _request_registrations_usable() -> bool:
    """Whether the request's memoized registration snapshot is current."""

    from core.db_router import request_has_written
    from core.request_cache import current_memo

    return current_memo() is not None and not request_has_written()


def has_newsletter_decision(user) -> bool:
    """Whether this account already answered the newsletter question.

    Owner direction (2026-12-06): a member who is already subscribed -- or who
    already said no -- is not asked again when registering for a course or an
    event, and registering never changes that answer.  An account has a
    decision when it is subscribed or a confirmation is pending, when it
    changed the preference itself (``newsletter_preference_changed_at``), or
    when an earlier course or event registration of its ticked the box.

    Known gap: an unsubscribe applied by the Mailchimp import (``bulk_update``,
    no stamp) on an account with no ticked registration is indistinguishable
    from "never asked", so that member still sees the box.
    """

    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if newsletter_state(user) != STATE_OFF:
        return True
    if user.newsletter_preference_changed_at is not None:
        return True
    from community_base.events.models import EventRegistration
    from django.db.models import Q

    from courses.models.cohort import CourseRegistration

    email = (user.email or "").strip().lower()
    if _request_registrations_usable():
        # The course page already loaded the reader's registrations (same
        # owner filter) once for this request; reuse them instead of a second
        # round trip (intake 8b1768de).
        from courses.services.learner_state import built_learner_state, learner_value_active

        if learner_value_active():
            from courses.services import viewer_state as _viewer_state

            built = built_learner_state(user)
            rows: Any = (
                built.registrations
                if built is not None
                else _viewer_state.viewer_registrations(user)
            )
            if any(row.accepted_newsletter for row in rows):
                return True
        else:
            from courses.services.viewer_state import viewer_registrations

            if any(row.accepted_newsletter for row in viewer_registrations(user)):
                return True
    else:
        identity = Q(user=user)
        if email:
            identity |= Q(email_normalized=email)
        if CourseRegistration.objects.filter(identity, accepted_newsletter=True).exists():
            return True
    event_identity = Q(user=user)
    if email:
        event_identity |= Q(normalized_email=email)
    return EventRegistration.objects.filter(event_identity, newsletter_consent=True).exists()


def registration_asks_newsletter(user) -> bool:
    """Whether a registration form shows the newsletter box to this visitor."""

    return not has_newsletter_decision(user)


def request_consent_in_flow_mail(user, *, source: str, now=None) -> str:
    """A ticked box whose confirm link travels in the flow's own email.

    For a flow that already sends the member one email (the survey's "your
    tree" email) and must not send a second ``newsletter-confirm`` message:
    an email + password account that already clicked its verification link
    is active at once, exactly as :func:`record_signup_email_choice`; anyone
    else is left pending and the caller puts :func:`confirm_url` in its mail.
    Returns the resulting state.
    """

    now = now or timezone.now()
    if email_signup_already_confirmed(user):
        _activate(user, now, source)
    else:
        user.newsletter_subscribed = False
        user.newsletter_confirmation_sent_at = now
        user.newsletter_consent_source = source
        user.newsletter_consent_version = ""
        user.newsletter_consented_at = None
    user.save(update_fields=list(_FIELDS))
    _push_if_active(user)
    return newsletter_state(user)


def confirm_url(user) -> str:
    """The ``newsletter_confirm`` link for ``user`` (absolute, signed, 7 days)."""

    site = str(settings.COMMUNITY_BASE["SITE_URL"]).rstrip("/")
    return f"{site}{reverse('newsletter_confirm')}?{urlencode({'token': confirmation_token(user)})}"


def activate_confirmed_consent(user, *, source: str, now=None) -> bool:
    """Activate a consent the caller's own confirmation click just proved.

    The click on a link we emailed to ``user.email`` is the double opt-in
    (email-verification-and-list-quality.md): the subscription is active and
    pushed to Relay.  An already-active subscription is left as it is, so a
    newsletter-only subscriber is never subscribed twice.  Returns whether
    anything changed.
    """

    if user.newsletter_subscribed:
        return False
    _activate(user, now or timezone.now(), source)
    user.save(update_fields=list(_FIELDS))
    _push_if_active(user)
    return True
