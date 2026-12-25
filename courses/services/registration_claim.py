"""Claim course registrations that were made under another email address.

The problem: a registration is found by the address it was made with
(``courses.registration_wall`` and every coursework gate compare the
registration's address with the account's).  A learner who registered with
address A and signs in with an account whose address is B therefore sees
"apply" or "pending review" although A is approved.

The claim, in two steps:

1. ``request_claim``: the signed-in account names address A.  When a
   registration exists under A, a link goes to A.  The answer to the learner
   is the same whether one exists or not, so the form never tells anybody
   which addresses are registered.
2. ``complete_claim``: the link is opened while signed in to the account that
   asked.  That click is the proof of control of A.  Every registration under
   A then moves to the account: its address becomes the account's and its
   ``user`` the account, so every existing reader finds it with no change.

Ownership rules (decision record: ``_docs/runbooks/registration-claim.md``):

* Approval is never carried without the click on the link sent to A, and the
  link works only for the account that asked for it.
* A registration keeps its own review state: an approved one arrives
  approved, a pending one pending, a rejected one rejected.
* The account is already registered for the same campaign: its row stays and
  A's row stays where it is.  Only when A's row is approved and the account's
  is not does the account's row take the approval (and the cohort it is for).
* Address A has an account of its own that holds coursework (a homework or
  project submission) or is a staff account: nothing moves.  Accounts are
  never merged here; the learner signs in to that account instead.
* An account that A's registration created and that holds no coursework is
  left as it is, without the registration.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from dataclasses import dataclass, field
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from course_management.mail_payloads import normalized_user_email
from courses.models.cohort import CourseRegistration
from courses.models.registration_claim import RegistrationClaim

logger = logging.getLogger(__name__)

CLAIM_PURPOSE = "course-registration-claim"
#: How long an emailed claim link works.
CLAIM_TTL = timedelta(hours=24)
#: Requests one account may make, whatever addresses it names.
ACCOUNT_HOURLY_LIMIT = 3
ACCOUNT_DAILY_LIMIT = 6
#: Claim emails one address may receive in a day, whoever asks.
ADDRESS_DAILY_LIMIT = 3

# request_claim results
ACCEPTED = "accepted"
OWN_ADDRESS = "own_address"
NO_ACCOUNT_EMAIL = "no_account_email"
RATE_LIMITED = "rate_limited"

# link states
INVALID = "invalid"
EXPIRED = "expired"
WRONG_ACCOUNT = "wrong_account"
READY = "ready"
COMPLETED = "completed"
REFUSED = "refused"


def normalized(email: str) -> str:
    return (email or "").strip().lower()


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def claim_url(token: str) -> str:
    site = str(settings.COMMUNITY_BASE["SITE_URL"]).rstrip("/")
    return f"{site}{reverse('registration_claim_confirm', args=[token])}"


def masked_email(email: str) -> str:
    """``al***@example.com``: enough for the owner to recognise their account."""

    local, _, domain = normalized(email).partition("@")
    if not local or not domain:
        return ""
    return f"{local[:2]}***@{domain}"


def _audit(action: str, user, claim: RegistrationClaim, outcome: str, changes: dict) -> None:
    from core.audit import AuditWriteContext, record_audit_event

    try:
        # Its own savepoint: an audit failure never undoes the claim.
        with transaction.atomic():
            record_audit_event(
                action=action,
                target_type="course_registration_claim",
                outcome=outcome,
                context=AuditWriteContext(actor_id=user.pk, actor_ref=f"user:{user.pk}"),
                target_label=f"registration-claim:{claim.pk}",
                changes=changes,
            )
    except Exception:
        logger.exception("registration_claim_audit_failed", extra={"claim_id": claim.pk})


def request_claim(user, email: str, now=None) -> str:
    """Record the request and, when a registration waits under ``email``, send the link.

    Returns ``ACCEPTED`` both when a link was sent and when nothing is
    registered under the address (no email goes out then).
    """

    from django.contrib.auth import get_user_model

    from core.models import AuditEvent

    now = now or timezone.now()
    email = normalized(email)
    own = normalized_user_email(user)
    if not own:
        return NO_ACCOUNT_EMAIL
    if email == own:
        return OWN_ADDRESS

    with transaction.atomic():
        # The account's row serialises its own requests, so two submissions
        # cannot both pass the limits.
        get_user_model().objects.select_for_update().filter(pk=user.pk).first()
        mine = RegistrationClaim.objects.filter(user=user)
        if (
            mine.filter(created_at__gt=now - timedelta(hours=1)).count() >= ACCOUNT_HOURLY_LIMIT
            or mine.filter(created_at__gt=now - timedelta(days=1)).count() >= ACCOUNT_DAILY_LIMIT
        ):
            return RATE_LIMITED

        token = secrets.token_urlsafe(32)
        has_registration = CourseRegistration.objects.filter(email_normalized=email).exists()
        mailed_today = (
            RegistrationClaim.objects.filter(
                email_normalized=email, created_at__gt=now - timedelta(days=1)
            )
            .exclude(outcome=RegistrationClaim.Outcome.NOT_SENT)
            .count()
        )
        # A full address keeps the generic answer: saying "that address got
        # too many emails" would confirm a registration exists under it.
        send = has_registration and mailed_today < ADDRESS_DAILY_LIMIT
        claim = RegistrationClaim.objects.create(
            user=user,
            email_normalized=email,
            token_hash=_token_hash(token),
            outcome=RegistrationClaim.Outcome.REQUESTED
            if send
            else RegistrationClaim.Outcome.NOT_SENT,
            expires_at=now + CLAIM_TTL,
        )
        if send:
            _send_claim_mail(claim, token, own)
        _audit(
            "courses.registration_claim.requested",
            user,
            claim,
            AuditEvent.Outcome.SUCCEEDED,
            {"link_sent": send},
        )
    return ACCEPTED


def _send_claim_mail(claim: RegistrationClaim, token: str, account_email: str) -> None:
    from course_management.package_mail import mail_idempotency_key, send_package_mail

    send_package_mail(
        purpose=CLAIM_PURPOSE,
        to=claim.email_normalized,
        context={
            "confirm_url": claim_url(token),
            "account_hint": masked_email(account_email),
        },
        idempotency_key=mail_idempotency_key(
            "course-registration-claim", str(claim.pk), claim.token_hash[:24]
        ),
        category="account",
    )


def claim_for_token(token: str) -> RegistrationClaim | None:
    token = (token or "").strip()
    if not token:
        return None
    return RegistrationClaim.objects.filter(token_hash=_token_hash(token)).first()


def link_state(claim: RegistrationClaim | None, user, now=None) -> str:
    """What the link can do for ``user`` right now."""

    now = now or timezone.now()
    if claim is None or claim.outcome == RegistrationClaim.Outcome.NOT_SENT:
        return INVALID
    if claim.user_id != user.pk:
        return WRONG_ACCOUNT
    if claim.outcome == RegistrationClaim.Outcome.COMPLETED:
        return COMPLETED
    if claim.outcome == RegistrationClaim.Outcome.REFUSED:
        return REFUSED
    if claim.expires_at <= now:
        return EXPIRED
    return READY


@dataclass(slots=True)
class ClaimResult:
    state: str
    #: Registrations now on the account: moved rows and rows that took an approval.
    registrations: list = field(default_factory=list)
    #: Campaign titles the account was already registered for, left unchanged.
    already_registered: list = field(default_factory=list)
    #: This call did the move; False when the link had been used before.
    just_completed: bool = False


def claimable_registrations(claim: RegistrationClaim):
    """The registrations under the claimed address, for the confirm page."""

    return list(
        CourseRegistration.objects.filter(email_normalized=claim.email_normalized)
        .select_related("campaign", "course")
        .order_by("campaign__title", "pk")
    )


def _has_coursework(user_ids: set[int]) -> bool:
    """One of these accounts submitted homework or a project, or is staff."""

    from django.apps import apps
    from django.contrib.auth import get_user_model

    if not user_ids:
        return False
    users = get_user_model().objects.filter(pk__in=user_ids)
    if users.filter(is_staff=True).exists() or users.filter(is_superuser=True).exists():
        return True
    for label in (
        "courses.Submission",
        "courses.ProjectSubmission",
        "cb_coursework.Submission",
        "cb_coursework.ProjectSubmission",
    ):
        try:
            model = apps.get_model(label)
        except LookupError:
            continue
        if model.objects.filter(student_id__in=user_ids).exists():
            return True
    return False


def _other_accounts(email: str, rows, user) -> set[int]:
    """Accounts other than ``user`` that own the address or one of its registrations."""

    from courses.services.registration_flow import _account_for_email

    ids = {row.user_id for row in rows if row.user_id is not None}
    account = _account_for_email(email)
    if account is not None:
        ids.add(account.pk)
    ids.discard(user.pk)
    return ids


def complete_claim(token: str, user, now=None) -> ClaimResult:
    """Move the claimed address's registrations to ``user``; the click is the proof."""

    from core.models import AuditEvent
    from core.ttl_cache import invalidate_ttl_caches_for_model
    from courses.services import email_verification
    from courses.services.learner_state import bump_learner_state
    from courses.services.member_home_cache import forget_member_home

    now = now or timezone.now()
    found = claim_for_token(token)
    state = link_state(found, user, now)
    if state != READY or found is None:
        return ClaimResult(state)

    approved = CourseRegistration.Status.APPROVED
    with transaction.atomic():
        # The address first, then its rows: the order every registration path uses.
        email_verification.lock_address(found.email_normalized)
        claim = RegistrationClaim.objects.select_for_update().get(pk=found.pk)
        state = link_state(claim, user, now)
        if state != READY:
            return ClaimResult(state)
        email = claim.email_normalized
        account_email = normalized_user_email(user)
        if not account_email or account_email == email:
            return ClaimResult(INVALID)

        rows = list(
            CourseRegistration.objects.select_for_update(of=("self",))
            .filter(email_normalized=email)
            .select_related("campaign", "course")
            .order_by("pk")
        )
        others = _other_accounts(email, rows, user)
        if _has_coursework(others):
            claim.outcome = RegistrationClaim.Outcome.REFUSED
            claim.completed_at = now
            claim.save(update_fields=["outcome", "completed_at"])
            _audit(
                "courses.registration_claim.refused",
                user,
                claim,
                AuditEvent.Outcome.DENIED,
                {"reason": "address_account_has_coursework", "other_user_ids": sorted(others)},
            )
            return ClaimResult(REFUSED)

        own_rows = {
            row.campaign_id: row
            for row in CourseRegistration.objects.select_for_update(of=("self",))
            .filter(email_normalized=account_email)
            .select_related("campaign", "course")
        }
        result = ClaimResult(COMPLETED, just_completed=True)
        moved: list[int] = []
        carried: list[int] = []
        kept: list[int] = []
        for row in rows:
            own = own_rows.get(row.campaign_id)
            if own is None:
                row.email = (user.email or "").strip()
                row.user = user
                row.save(update_fields=["email", "email_normalized", "user", "updated_at"])
                moved.append(row.pk)
                result.registrations.append(row)
                continue
            if row.status == approved and own.status != approved:
                # The account applied again and is waiting; the decision made
                # for the same person's first application stands.
                own.status = approved
                own.auto_approved_at = row.auto_approved_at
                update = ["status", "auto_approved_at", "updated_at"]
                if row.course_id is not None and own.course_id != row.course_id:
                    own.course = row.course
                    update.append("course")
                if own.user_id is None:
                    own.user = user
                    update.append("user")
                own.save(update_fields=update)
                carried.append(own.pk)
                result.registrations.append(own)
            else:
                kept.append(own.pk)
                result.already_registered.append(own.campaign.title)

        claim.outcome = RegistrationClaim.Outcome.COMPLETED
        claim.completed_at = now
        claim.moved_registration_ids = moved + carried
        claim.save(update_fields=["outcome", "completed_at", "moved_registration_ids"])

        affected = sorted({user.pk, *others})
        bump_learner_state(user_ids=affected, emails=[email, account_email])
        for user_id in affected:
            forget_member_home(user_id)
        _audit(
            "courses.registration_claim.completed",
            user,
            claim,
            AuditEvent.Outcome.SUCCEEDED,
            {
                "moved_registration_ids": moved,
                "approval_carried_to_registration_ids": carried,
                "already_registered_registration_ids": kept,
                "other_user_ids": sorted(others),
            },
        )
    if moved or carried:
        invalidate_ttl_caches_for_model(CourseRegistration)
    logger.info(
        "registration_claim_completed",
        extra={"claim_id": claim.pk, "user_id": user.pk, "moved": moved, "carried": carried},
    )
    return result
