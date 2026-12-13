"""Safe reset of allowlisted test accounts for repeatable login/signup testing."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterable
from typing import Any

from allauth.account.models import EmailAddress
from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.db import transaction
from django.db.models import Q

from accounts.identity_values import normalize_account_email
from accounts.models import UserSession
from management_auth.models import APIPrincipal

logger = logging.getLogger(__name__)

#: Default exact emails that may be wiped via the test-account reset endpoint.
#: Bare ``orin@datatalks.club`` and ``alexey@datatalks.club`` are deliberately excluded.
DEFAULT_TEST_ACCOUNT_RESET_ALLOWLIST: frozenset[str] = frozenset({"orin.vale.ops@gmail.com"})

#: Pattern for ``+test`` subaddressed aliases on internal test mailboxes.
#: Never matches bare ``orin@datatalks.club`` or ``alexey@datatalks.club``.
_TEST_ALIAS_PATTERN = re.compile(
    r"^((orin|alexey)\+test[a-z0-9._-]*@datatalks\.club"
    r"|orin\.vale\.ops\+test[a-z0-9._-]*@gmail\.com)$"
)


class TestAccountResetError(Exception):
    """Refusal raised when a test-account reset request violates safety rules."""

    def __init__(self, message: str, *, code: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def _configured_allowlist() -> frozenset[str]:
    entries: set[str] = set(DEFAULT_TEST_ACCOUNT_RESET_ALLOWLIST)
    raw_setting: Any = getattr(settings, "TEST_ACCOUNT_RESET_ALLOWLIST", ())
    if isinstance(raw_setting, str):
        raw_items: Iterable[object] = raw_setting.split(",")
    elif isinstance(raw_setting, Iterable):
        raw_items = raw_setting
    else:
        raw_items = ()
    for item in raw_items:
        normalized = normalize_account_email(item)
        if normalized is not None:
            entries.add(normalized)
    raw_env = os.environ.get("TEST_ACCOUNT_RESET_ALLOWLIST", "")
    if raw_env:
        for part in raw_env.split(","):
            normalized = normalize_account_email(part)
            if normalized is not None:
                entries.add(normalized)
    return frozenset(entries)


def is_allowlisted_test_email(email: object) -> bool:
    """Return True only when ``email`` is explicitly allowlisted for test resets."""

    normalized = normalize_account_email(email)
    if normalized is None or "@" not in normalized:
        return False
    if normalized in _configured_allowlist():
        return True
    return _TEST_ALIAS_PATTERN.fullmatch(normalized) is not None


def _merge_counts(target: dict[str, int], extra: dict[str, int]) -> None:
    for label, count in extra.items():
        if count > 0:
            target[label] = target.get(label, 0) + count


def _delete_queryset(queryset: Any, counts: dict[str, int]) -> int:
    deleted_total, per_model = queryset.delete()
    _merge_counts(counts, per_model)
    return int(deleted_total)


def reset_test_user(*, email: object) -> dict[str, Any]:
    """Delete an allowlisted test account and its related auth/test records.

    Idempotent: when no user and no stray email-keyed test records exist,
    returns ``deleted: False, reason: "not_found"``.

    Refuses non-allowlisted emails, staff/superuser accounts, and accounts
    linked to a ``management_auth.APIPrincipal``.
    """

    normalized = normalize_account_email(email)
    if normalized is None or "@" not in normalized:
        raise TestAccountResetError(
            "A valid email address is required.",
            code="invalid_email",
            status=400,
        )
    if not is_allowlisted_test_email(normalized):
        raise TestAccountResetError(
            "Email is not on the test-account reset allowlist.",
            code="email_not_allowlisted",
            status=403,
        )

    User = get_user_model()
    email_user_ids = list(
        EmailAddress.objects.filter(email__iexact=normalized).values_list("user_id", flat=True)
    )
    users = list(User.objects.filter(Q(email__iexact=normalized) | Q(pk__in=email_user_ids)))
    user_ids = [int(user.pk) for user in users]

    for user in users:
        if user.is_staff or user.is_superuser:
            raise TestAccountResetError(
                "Staff and superuser accounts cannot be reset.",
                code="protected_account",
                status=403,
            )

    if user_ids and APIPrincipal.objects.filter(user_id__in=user_ids).exists():
        raise TestAccountResetError(
            "Accounts linked to an API principal cannot be reset.",
            code="protected_account",
            status=403,
        )

    EventRegistration = apps.get_model("events", "EventRegistration")
    EventReminder = apps.get_model("events", "EventReminder")
    EventFeedback = apps.get_model("events", "EventFeedback")
    CourseRegistration = apps.get_model("courses", "CourseRegistration")
    CbCourseRegistration = apps.get_model("cb_coursework", "CourseRegistration")
    PendingIntent = apps.get_model("onboarding", "PendingIntent")
    SlackMembership = apps.get_model("slack_access", "Membership")
    SlackMemberJoinEvent = apps.get_model("slack_access", "MemberJoinEvent")
    SurveyResponse = apps.get_model("surveys", "SurveyResponse")
    PartnerRedemption = apps.get_model("partners", "PartnerRedemption")
    EventRegistrantIdentity = apps.get_model("event_registrants", "EventRegistrantIdentity")
    EventRegistrantRegistration = apps.get_model("event_registrants", "EventRegistration")
    EventRegistrantInterestSignal = apps.get_model(
        "event_registrants", "EventRegistrantInterestSignal"
    )
    AccountIdentityAlias = apps.get_model("accounts_ext", "AccountIdentityAlias")

    counts: dict[str, int] = {}
    unlinked_counts: dict[str, int] = {}

    with transaction.atomic():
        if user_ids:
            # 1. Revoke active Django sessions for these users.
            session_keys = list(
                UserSession.objects.filter(user_id__in=user_ids).values_list(
                    "session_key", flat=True
                )
            )
            if session_keys:
                _delete_queryset(Session.objects.filter(session_key__in=session_keys), counts)

            # 2. Clear PROTECT / SET_NULL relations before deleting the user.
            unlinked_memberships = SlackMembership.objects.filter(user_id__in=user_ids).update(
                user=None
            )
            if unlinked_memberships:
                # The queryset ``update()`` sends no signal: the unlinked
                # learners' shared values drop their Slack flag now.
                from courses.services.learner_state import bump_learner_state

                bump_learner_state(user_ids=user_ids)
                unlinked_counts["slack_access.Membership"] = unlinked_memberships

            _delete_queryset(
                AccountIdentityAlias.objects.filter(survivor_id__in=user_ids),
                counts,
            )
            _delete_queryset(
                SlackMemberJoinEvent.objects.filter(matched_user_id__in=user_ids),
                counts,
            )
            _delete_queryset(SurveyResponse.objects.filter(user_id__in=user_ids), counts)
            _delete_queryset(PartnerRedemption.objects.filter(user_id__in=user_ids), counts)

        registrant_identity_q = Q(normalized_email=normalized)
        if user_ids:
            registrant_identity_q |= Q(account_id__in=user_ids)
        registrant_identity_ids = list(
            EventRegistrantIdentity.objects.filter(registrant_identity_q).values_list(
                "pk", flat=True
            )
        )
        if registrant_identity_ids:
            _delete_queryset(
                EventRegistrantInterestSignal.objects.filter(
                    identity_id__in=registrant_identity_ids
                ),
                counts,
            )
            _delete_queryset(
                EventRegistrantRegistration.objects.filter(identity_id__in=registrant_identity_ids),
                counts,
            )
            _delete_queryset(
                EventRegistrantIdentity.objects.filter(pk__in=registrant_identity_ids),
                counts,
            )

        # 3. Delete SET_NULL and email-keyed test/registration/onboarding records.
        event_reg_q = Q(normalized_email=normalized)
        if user_ids:
            event_reg_q |= Q(user_id__in=user_ids)
        event_reg_ids = list(
            EventRegistration.objects.filter(event_reg_q).values_list("pk", flat=True)
        )
        if event_reg_ids:
            _delete_queryset(
                EventReminder.objects.filter(registration_id__in=event_reg_ids),
                counts,
            )
            _delete_queryset(
                EventFeedback.objects.filter(registration_id__in=event_reg_ids),
                counts,
            )
            _delete_queryset(EventRegistration.objects.filter(pk__in=event_reg_ids), counts)

        course_reg_q = Q(email_normalized=normalized)
        if user_ids:
            course_reg_q |= Q(user_id__in=user_ids)
        _delete_queryset(CourseRegistration.objects.filter(course_reg_q), counts)
        _delete_queryset(CbCourseRegistration.objects.filter(course_reg_q), counts)

        pending_q = Q(email_normalized=normalized)
        if user_ids:
            pending_q |= Q(user_id__in=user_ids)
        _delete_queryset(PendingIntent.objects.filter(pending_q), counts)

        # 4. Delete matched Users (cascades EmailAddress, EmailConfirmation,
        # SocialAccount, SocialToken, UserSession, Token, ResourceDownload,
        # IdentityState, LearnerProfile, Enrollment,
        # slack_access.Application, SeriesRegistration, etc.).
        for user in users:
            _delete_queryset(User.objects.filter(pk=user.pk), counts)

        # Safety net: remove any remaining allauth EmailAddress rows for this email.
        _delete_queryset(EmailAddress.objects.filter(email__iexact=normalized), counts)

    if not user_ids and not counts and not unlinked_counts:
        return {
            "email": normalized,
            "deleted": False,
            "reason": "not_found",
            "deleted_user_ids": [],
            "deleted_counts": {},
            "unlinked_counts": {},
        }

    logger.info("test_account_reset_completed user_ids=%s", user_ids)
    return {
        "email": normalized,
        "deleted": True,
        "reason": "deleted",
        "deleted_user_ids": user_ids,
        "deleted_counts": dict(sorted(counts.items())),
        "unlinked_counts": dict(sorted(unlinked_counts.items())),
    }
