"""Recognise a person who is already in the community Slack (intake 2955fb98).

Read-only. The request entry points ask ``current_member(user)`` before they
render the questionnaire or accept a request: a current member sees an
"already in Slack" page with a link to the workspace instead, and no request,
queue item, invite or email is created.

Only the trusted roster decides. The match is the account's exact
``Membership.user`` link, which the roster import binds solely through one
uniquely matched verified email address (``roster.verified_identities``); this
module never matches by display name, by an unverified or ambiguous address,
or by a join timestamp. The predicate mirrors the reconciliation eligibility
check (intake 10858875):

* the membership is linked to this account, present, not website-banned and
  not suspended;
* its roster row is in the configured workspace, under the same Slack member
  ID, currently ``active`` and baseline-validated;
* the account itself is active, identity-eligible and has a verified address;
* no join event for that Slack member is identity-ambiguous or matched to a
  different account.

Anything else (deactivated or banned roster records, a suspension, an
unlinked or conflicting identity) returns ``None`` and the normal request flow
applies. Nothing here writes to graph history, identity grants or the roster.
"""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, Value

from .models import MemberJoinEvent, Membership, RosterMember

#: The community workspace's normal web address (no invite, no token).
WORKSPACE_URL = "https://datatalks-club.slack.com/"

#: Per-request memo of ``current_member`` on the user object. The Join Slack
#: POST asks twice per request (the panel's pre-check, then the application's
#: own check inside its transaction); the second answer must be free.
_CACHE_ATTR = "_slack_current_member"


def current_member(user: Any) -> Membership | None:
    """This account's current, trusted Slack membership, or ``None``."""

    if user is None or not getattr(user, "is_authenticated", False) or not user.pk:
        return None
    workspace = getattr(settings, "SLACK_WORKSPACE_ID", "")
    if not workspace:
        return None
    # Inside a transaction (the application's own check) always read fresh: a
    # membership committed after the request's earlier pre-check must be seen.
    # Outside one, the request's own checks share one answer.
    if not transaction.get_connection().in_atomic_block and hasattr(user, _CACHE_ATTR):
        return getattr(user, _CACHE_ATTR)
    from allauth.account.models import EmailAddress

    from accounts.identity_resolution import IDENTITY_ELIGIBLE_STATES
    from accounts.identity_values import normalize_account_email
    from accounts_ext.models import IdentityState

    # The verified-account tail of the predicate rides the membership lookup
    # as two EXISTS subqueries, so one statement replaces the membership
    # read plus the identity and address reads ``_verified`` did after it.
    # A missing identity row reads as eligible (the legacy default), exactly
    # like ``identity_state_of``; only a row outside the eligible states
    # disqualifies.
    email = normalize_account_email(getattr(user, "email", None))
    member = (
        Membership.objects.filter(
            user=user,
            present=True,
            banned_at__isnull=True,
            suspension="",
            roster_account__workspace_id=workspace,
            roster_account__slack_state=RosterMember.SlackState.ACTIVE,
            roster_account__baseline_validated=True,
        )
        .annotate(
            _email_ok=(
                Exists(
                    EmailAddress.objects.filter(user_id=user.pk, email__iexact=email, verified=True)
                )
                if email is not None
                else Value(False)
            ),
            _bad_state=Exists(
                IdentityState.objects.filter(user_id=user.pk).exclude(
                    identity_state__in=IDENTITY_ELIGIBLE_STATES
                )
            ),
            _conflicting_join=Exists(
                MemberJoinEvent.objects.filter(
                    workspace_id=workspace, slack_user_id=OuterRef("slack_user_id")
                ).filter(
                    Q(identity_ambiguous=True)
                    | (Q(matched_user__isnull=False) & ~Q(matched_user_id=user.pk))
                )
            ),
        )
        .select_related("roster_account")
        .first()
    )
    if (
        member is None
        or not user.is_active
        or not member._email_ok
        or member._bad_state
        or member._conflicting_join
        or member.roster_account.slack_user_id != member.slack_user_id
    ):
        member = None
    if not transaction.get_connection().in_atomic_block:
        setattr(user, _CACHE_ATTR, member)
    return member
