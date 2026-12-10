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
from django.core.exceptions import PermissionDenied
from django.db.models import Q

from .models import MemberJoinEvent, Membership, RosterMember

#: The community workspace's normal web address (no invite, no token).
WORKSPACE_URL = "https://datatalks-club.slack.com/"


def current_member(user: Any) -> Membership | None:
    """This account's current, trusted Slack membership, or ``None``."""

    if user is None or not getattr(user, "is_authenticated", False) or not user.pk:
        return None
    workspace = getattr(settings, "SLACK_WORKSPACE_ID", "")
    if not workspace:
        return None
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
        .select_related("roster_account")
        .first()
    )
    if member is None or member.roster_account.slack_user_id != member.slack_user_id:
        return None
    conflicting = MemberJoinEvent.objects.filter(
        workspace_id=workspace, slack_user_id=member.slack_user_id
    ).filter(Q(identity_ambiguous=True) | (Q(matched_user__isnull=False) & ~Q(matched_user=user)))
    if conflicting.exists():
        return None
    from .services import _verified

    try:
        _verified(user)
    except PermissionDenied:
        return None
    return member
