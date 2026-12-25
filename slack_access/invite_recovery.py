"""Operator recovery of an approved applicant's DTC Slack invite (intake f21bf1fc).

An approved applicant's DTC invite can run out (opened or not) before they
join. The applicant-initiated paths (``services.reissue`` and the vouch manual
renewal) refuse an opened one. This module lets an authorized operator send
exactly one fresh invite to exactly one such applicant, after a read-only
preview of that applicant. Since the join flow stopped redirecting to the
shared Slack link (``services._consume``), the preview's open requests are the
queue of approved people an operator invites in Slack by email address.

Eligible means all of: an ``approved`` request with no joined date; a verified,
active, eligible and unbanned account; no present linked membership and no
current active roster membership (``existing_member.current_member``; Slack
accounts that are only invited are never stored as active members); no active
DTC invite (an opened invite that is still inside its 24 hours is active: its
owner can open it again, so there is nothing to recover); and the original
approval still stands (a vouch sponsor that can still vouch, or verified
LinkedIn evidence). A ``used`` invite (opened, run out, never joined) is recoverable
either because the upstream destination was rotated in Studio after the invite
was consumed (the applicant was redirected to the failed destination), or, with
the destination unchanged, because the click-through spent the invite without a
Slack join, e.g. a Google sign-in on Slack's side (intake 62522b65). The latter
re-issues a fresh signed redirect to the same shared destination, at most
``MAX_SAME_DESTINATION_REISSUES`` times per application, counted from its
``invite_recovery`` decisions. The upstream destination must resolve before
anything is minted.

Effect, in one transaction under the graph lock: the old digest is replaced
(so the old token stops working) and its consumption cleared, one new
account-bound, single-use, 24-hour invite is minted, the existing ``slack-access``
invitation email is enqueued under a recovery idempotency key derived from
the replaced invite, one ``invite_recovery`` ``Decision`` row and one audit
event are written, and the result is read back before commit. The approval
source, approver, approval time and sponsor stay as recorded. No raw token
or destination leaves this module.

The preview lists current manual-review requests in two groups: those still
waiting on an operator and those with a confirmed pending Slack invitation.
Joining or recovering (which clears the consumption) removes the request.
"""

import hashlib
import json
import secrets

from community_base.kernel.services import ServiceContext
from community_base.mail.models import EmailDelivery
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Case, When

from . import moderator_decisions, services
from .existing_member import current_member
from .invitation_delivery import issue_invite
from .management_services import (
    SlackManagementError,
    _actor,
    _audit,
    _command,
    _page,
    _payload,
    _uuid,
)
from .models import Application, Decision, LinkedInEvidence, Membership
from .review_requests import DIRECTLY_ADDED, INVITED, current_requests

DECISION_ACTION = "invite_recovery"
#: Open review requests listed in one preview; the count is always complete.
MAX_REVIEW_REQUESTS = 100

#: Why an application is not recoverable. Aggregate counts only leave this module.
EXCLUSION_REASONS = (
    "not_approved",
    "banned",
    "identity_ineligible",
    "slack_active",
    "joined",
    "invite_active",
    "sponsor_revoked",
    "approval_unproven",
    # Kept for response-schema stability; consumed-but-not-joined applications
    # are re-issued now, capped by ``reissue_limit`` (intake 62522b65).
    "destination_unchanged",
    "reissue_limit",
)

#: Recoveries an application may already have before a consumed invite to an
#: unchanged destination stops being re-issued. Rotation recoveries are uncapped.
MAX_SAME_DESTINATION_REISSUES = 3


def _iso(value):
    return value.isoformat() if value else None


def _exclusion(application, destination):
    """The first rule the application fails, or ``None`` when it is recoverable."""

    if application.state != Application.State.APPROVED:
        return "not_approved"
    try:
        services._unbanned(application.user)
    except PermissionDenied:
        return "banned"
    try:
        services._verified(application.user)
    except PermissionDenied:
        return "identity_ineligible"
    if current_member(application.user) is not None:
        return "slack_active"
    if (
        application.joined_at
        or Membership.objects.filter(user_id=application.user_id, present=True).exists()
    ):
        return "joined"
    status = application.invite_status()
    if status == "active":
        return "invite_active"
    if application.sponsor_id:
        if (
            not moderator_decisions.confirmed_memberships()
            .filter(pk=application.sponsor_id)
            .exists()
        ):
            return "sponsor_revoked"
    elif not LinkedInEvidence.objects.filter(
        application=application, status=LinkedInEvidence.Status.VERIFIED
    ).exists():
        return "approval_unproven"
    if (
        status == "used"
        and (
            destination["rotated_at"] is None
            or destination["rotated_at"] <= application.redirect_consumed_at
        )
        and _recoveries(application) >= MAX_SAME_DESTINATION_REISSUES
    ):
        # Consumed but never joined, with the destination unchanged since: the
        # click-through spent the invite without a Slack join (intake 62522b65),
        # so a fresh redirect to the same shared destination is re-issued, capped.
        return "reissue_limit"
    return None


def _recoveries(application):
    return Decision.objects.filter(application=application, action=DECISION_ACTION).count()


def _destination():
    """Operator-visible destination facts; the value itself is never read out."""

    status = services.destination_status()
    try:
        services.destination()
        usable = True
    except ValueError:
        usable = False
    return {**status, "usable": usable}


def _scope_token(application, destination):
    fingerprint = [
        str(application.public_id),
        application.user_id,
        application.state,
        application.approval_source,
        _iso(application.approved_at),
        application.sponsor_id,
        bool(application.redirect_digest),
        _iso(application.redirect_issued_at),
        _iso(application.redirect_consumed_at),
        _iso(destination["rotated_at"]),
    ]
    return hashlib.sha256(
        json.dumps(fingerprint, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _row(application, destination):
    return {
        "id": str(application.public_id),
        "user_id": application.user_id,
        "approval_source": application.approval_source,
        "sponsor_id": str(application.sponsor.public_id) if application.sponsor else None,
        "approved_at": _iso(application.approved_at),
        "invite_status": application.invite_status(),
        "invite_issued_at": _iso(application.redirect_issued_at),
        "invite_consumed_at": _iso(application.redirect_consumed_at),
        "recovery_count": _recoveries(application),
        "scope_token": _scope_token(application, destination),
    }


def _review_request_groups(queryset, destination):
    """Count and sample both groups from the same queue read."""
    requests = (
        current_requests(queryset)
        .annotate(
            review_is_invited=Case(When(INVITED, then=True), default=False),
            review_is_directly_added=Case(When(DIRECTLY_ADDED, then=True), default=False),
        )
        .select_related("user", "sponsor")
        .order_by("review_requested_at", "pk")
    )
    counts = {False: 0, True: 0}
    groups: dict[bool, list[dict]] = {False: [], True: []}
    for application in requests.iterator():
        invited = application.review_is_invited
        counts[invited] += 1
        rows = groups[invited]
        if len(rows) < MAX_REVIEW_REQUESTS:
            rows.append(
                {
                    "id": str(application.public_id),
                    "user_id": application.user_id,
                    "email": application.user.email,
                    "requested_at": _iso(application.review_requested_at),
                    "invite_consumed_at": _iso(application.redirect_consumed_at),
                    "exclusion": _exclusion(application, destination),
                    "action_reason": (
                        "dapier_direct_addition"
                        if application.review_is_directly_added
                        else "slack_pending_invitation"
                        if invited
                        else None
                    ),
                }
            )
    return counts[False], groups[False], counts[True], groups[True]


def _destination_view(destination):
    return {
        "source": destination["source"],
        "usable": destination["usable"],
        "rotated_at": _iso(destination["rotated_at"]),
    }


def preview(payload, *, context: ServiceContext):
    """Read-only: who could get a fresh invite, who cannot and why.

    With ``application_id`` it reads exactly one application back, eligible or
    not; that is the per-applicant check before and after ``apply``.
    """

    actor = _actor(context)
    _payload(payload, {"after", "limit", "application_id"})
    after, limit = _page(payload)
    destination = _destination()
    queryset = Application.objects.select_related("user", "sponsor").order_by("pk")
    if "application_id" in payload:
        queryset = queryset.filter(public_id=_uuid(payload["application_id"]))
        if not queryset.exists():
            raise SlackManagementError(404, "not_found", "The application was not found.")
    else:
        queryset = queryset.filter(state=Application.State.APPROVED)
    excluded = dict.fromkeys(EXCLUSION_REASONS, 0)
    eligible = []
    for application in queryset:
        reason = _exclusion(application, destination)
        if reason is None:
            eligible.append(application)
        else:
            excluded[reason] += 1
    page = [application for application in eligible if application.pk > after][: limit + 1]
    review_count, review_requests, invited_count, invited_requests = _review_request_groups(
        queryset, destination
    )
    _audit(
        "slack.invite_recovery.preview",
        context,
        actor,
        metadata={
            "eligible_count": len(eligible),
            "excluded": excluded,
            "open_review_request_count": review_count,
            "invited_review_request_count": invited_count,
        },
    )
    return {
        "destination": _destination_view(destination),
        "eligible_count": len(eligible),
        "excluded": excluded,
        "applications": [_row(application, destination) for application in page[:limit]],
        "next_after": page[limit - 1].pk if len(page) > limit else None,
        "open_review_request_count": review_count,
        "open_review_requests": review_requests,
        "invited_review_request_count": invited_count,
        "invited_review_requests": invited_requests,
    }


def apply(payload, *, context: ServiceContext):
    """Send one fresh invite to exactly the previewed application, or refuse."""

    actor = _actor(context)
    _payload(payload, {"application_id", "confirmed", "scope_token"})
    identifier = _uuid(payload.get("application_id"))
    token = payload.get("scope_token")
    if (
        not isinstance(token, str)
        or len(token) != 64
        or any(char not in "0123456789abcdef" for char in token)
    ):
        raise SlackManagementError(400, "invalid_scope", "Preview the application first.")
    if payload.get("confirmed") is not True:
        raise SlackManagementError(400, "confirmation_required", "Confirm the previewed scope.")

    @transaction.atomic
    def effect():
        services._lock()
        # The graph lock serializes every invite decision; no row lock is needed.
        application = (
            Application.objects.select_related("user", "sponsor")
            .filter(public_id=identifier)
            .first()
        )
        if application is None:
            raise SlackManagementError(404, "not_found", "The application was not found.")
        destination = _destination()
        if not destination["usable"]:
            raise SlackManagementError(
                409, "destination_unavailable", "Set a working Slack destination first."
            )
        reason = _exclusion(application, destination)
        if reason is not None:
            raise SlackManagementError(
                409, "not_eligible", f"This application is not recoverable: {reason}."
            )
        if not secrets.compare_digest(_scope_token(application, destination), token):
            raise SlackManagementError(
                409, "scope_conflict", "The application changed; preview it again."
            )
        previous_status = application.invite_status()
        previous_digest = application.redirect_digest
        replaced = application.redirect_issued_at
        # Stable per replaced invite: a retry can never enqueue a second email.
        slot = f"recovery-{int(replaced.timestamp()) if replaced else 0}"
        application.redirect_consumed_at = None
        application.save(update_fields=["redirect_consumed_at"])
        delivery = issue_invite(application, delivery=slot)
        Decision.objects.create(
            application=application, actor=services._actor_user(actor), action=DECISION_ACTION
        )
        # Read back inside the transaction; any mismatch rolls the whole recovery back.
        application.refresh_from_db()
        if (
            application.invite_status() != "active"
            or application.redirect_digest == previous_digest
            or application.state != Application.State.APPROVED
            or EmailDelivery.objects.filter(idempotency_key=delivery.idempotency_key).count() != 1
        ):
            raise SlackManagementError(
                409, "readback_failed", "The recovery could not be verified."
            )
        return {
            "application_id": str(application.public_id),
            "approval_source": application.approval_source,
            "sponsor_id": str(application.sponsor.public_id) if application.sponsor else None,
            "previous_invite_status": previous_status,
            "invite_status": "active",
            "invite_issued_at": _iso(application.redirect_issued_at),
            "invite_expires_at": _iso(application.invite_expires_at),
            "delivery_id": str(delivery.pk),
            "delivery_state": delivery.state,
            "delivery_key": delivery.idempotency_key,
        }

    return _command("slack.invite_recovery.apply", payload, context, actor, effect)
