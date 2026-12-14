"""Appeals of join-flow suspensions (#670 W4b).

Only a suspension recorded by join enforcement (``Suspension.JOIN_FLOW``) can be
appealed here; an abuse ban follows the moderation policy. The appeal uses the
account's own Slack request and the same two evidence routes as a new request:

- a member vouch through the request's vouch link (``services.vouch``), where a
  suspended or deactivated member cannot vouch (``services.active_member``);
- LinkedIn ownership evidence with the request's one-time code, reviewed against
  the daily-review checklist (``services.submit_linkedin`` and
  ``services.review_linkedin``).

Staff approve or decline. Approval restores the website membership and request,
records the voucher edge, and asks Moderator to reactivate the same Slack
account (``enforcement.dispatch_reinstatement``); the approval email follows the
confirmed reactivation. A decline is emailed at once.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import uuid4

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from . import enforcement, graph, services
from .models import (
    Application,
    Decision,
    JoinFlowAppeal,
    LinkedInEvidence,
    MemberJoinEvent,
    Membership,
    RosterMember,
    Suspension,
)


class AppealUnavailable(PermissionDenied):
    """The appeal is not open, or the suspension is not a join-flow suspension."""


@dataclass(frozen=True)
class AppealStatus:
    appeal: JoinFlowAppeal | None
    #: ``none``, ``moderation``, ``open``, ``approved``, ``declined``.
    state: str
    application: Application | None = None
    member: Membership | None = None


def _member(appeal: JoinFlowAppeal) -> Membership | None:
    return Membership.objects.filter(slack_user_id=appeal.join.slack_user_id).first()


def status(user) -> AppealStatus:
    """What the signed-in person's appeal page shows. Reads only."""

    appeal = (
        JoinFlowAppeal.objects.filter(join__matched_user=user)
        .select_related("join", "application")
        .order_by("-pk")
        .first()
    )
    own_ban = Membership.objects.filter(user=user, banned_at__isnull=False).first()
    if appeal is None:
        return AppealStatus(None, "moderation" if own_ban is not None else "none")
    member = _member(appeal)
    if appeal.state != JoinFlowAppeal.State.OPEN:
        return AppealStatus(appeal, appeal.state, appeal.application, member)
    if member is None or member.suspension != Suspension.JOIN_FLOW:
        return AppealStatus(appeal, "moderation", appeal.application, member)
    return AppealStatus(appeal, "open", appeal.application, member)


def _open_appeal(user) -> JoinFlowAppeal:
    appeal = (
        JoinFlowAppeal.objects.select_related("join")
        .filter(join__matched_user=user)
        .order_by("-pk")
        .first()
    )
    if appeal is None or appeal.state != JoinFlowAppeal.State.OPEN:
        raise AppealUnavailable("There is no open appeal for this account.")
    member = _member(appeal)
    if member is None or member.suspension != Suspension.JOIN_FLOW:
        raise AppealUnavailable("This suspension follows the moderation policy.")
    return appeal


@transaction.atomic
def start(user):
    """Give an appeal without a Slack request its request.

    The request carries no questionnaire: the applicant's bio and links live
    on their own profile (``request_details``) and staff review reads them
    from there. The request starts suspended with the join-flow label, so only
    the appeal's evidence routes apply to it; it never enters the ordinary
    pending queue.
    """

    services._lock()
    services._verified(user)
    appeal = _open_appeal(user)
    application = Application.objects.filter(user=user).first()
    if application is None:
        application = Application.objects.create(
            user=user,
            state=Application.State.BANNED,
            suspension=Suspension.JOIN_FLOW,
        )
        Decision.objects.create(application=application, actor=user, action="appeal_apply")
        services._evidence(application, new=True)
    if appeal.application_id is None:
        appeal.application = application
        appeal.save(update_fields=["application"])
    if (
        application.vouch_key is None
        and application.sponsor_id is None
        and services.appealing(application)
    ):
        application.vouch_key = uuid4()
        application.save(update_fields=["vouch_key"])
    return appeal


def _sponsor_suspended_in_slack(sponsor: Membership) -> bool:
    if "roster_account" in sponsor._state.fields_cache:
        roster = sponsor._state.fields_cache["roster_account"]
        return roster is not None and roster.slack_state == RosterMember.SlackState.DEACTIVATED
    return services._suspended_in_slack(sponsor.pk)


def _has_verified_linkedin(application: Application) -> bool:
    if "linkedin_evidence" in application._state.fields_cache:
        evidence = application._state.fields_cache["linkedin_evidence"]
        return evidence is not None and evidence.status == LinkedInEvidence.Status.VERIFIED
    return LinkedInEvidence.objects.filter(
        application=application, status=LinkedInEvidence.Status.VERIFIED
    ).exists()


def _route(application: Application | None) -> str:
    """``vouch`` or ``linkedin`` when the evidence supports approval, else ``""``."""

    if application is None:
        return ""
    sponsor = application.sponsor
    if (
        sponsor is not None
        and sponsor.banned_at is None
        and sponsor.present
        and not _sponsor_suspended_in_slack(sponsor)
    ):
        return "vouch"
    if _has_verified_linkedin(application):
        return "linkedin"
    return ""


def evidence_route(appeal: JoinFlowAppeal) -> str:
    return _route(appeal.application)


@transaction.atomic
def decide(actor, appeal_id: int, *, approve: bool) -> JoinFlowAppeal:
    """Staff decision on one open appeal; each appeal is decided exactly once."""

    services._lock()
    services.reviewer(actor)
    appeal = (
        JoinFlowAppeal.objects.select_related("join", "application").filter(pk=appeal_id).first()
    )
    if appeal is None:
        raise AppealUnavailable("The appeal was not found.")
    join = MemberJoinEvent.objects.get(pk=appeal.join_id)
    member = Membership.objects.filter(slack_user_id=join.slack_user_id).first()
    if (
        appeal.state != JoinFlowAppeal.State.OPEN
        or join.suspension != MemberJoinEvent.Suspension.SUSPENDED
        or member is None
        or member.suspension != Suspension.JOIN_FLOW
    ):
        raise AppealUnavailable("This appeal is not open or not a join-flow suspension.")
    now = timezone.now()
    who = services._actor_user(actor)
    application = (
        Application.objects.filter(pk=appeal.application_id).first()
        if appeal.application_id
        else None
    )
    if not approve:
        appeal.state = JoinFlowAppeal.State.DECLINED
        appeal.decided_by = who
        appeal.decided_at = now
        appeal.save(update_fields=["state", "decided_by", "decided_at"])
        if application is not None:
            application.vouch_key = None
            application.save(update_fields=["vouch_key"])
            Decision.objects.create(application=application, actor=who, action="appeal_decline")
        enforcement.notify_appeal_outcome(appeal, now)
        return appeal

    route = _route(application)
    if not route or application is None:
        raise PermissionDenied("A member vouch or verified LinkedIn evidence is required.")
    # Website state first: the membership and the request are restored.
    member.banned_at = None
    member.suspension = Suspension.NONE
    if route == "vouch" and member.sponsor_id is None:
        member.sponsor = application.sponsor
    member.save(update_fields=["banned_at", "suspension", "sponsor"])
    application.state = Application.State.JOINED
    application.suspension = Suspension.NONE
    application.approval_source = "appeal"
    application.approved_by = who
    application.approved_at = now
    application.joined_at = application.joined_at or join.event_time
    application.redirect_digest = ""
    application.vouch_key = None
    application.save()
    Decision.objects.create(application=application, actor=who, action=f"appeal_approve_{route}")
    if route == "vouch":
        # The real inviter-to-invitee relationship; never for a LinkedIn approval.
        graph.record_confirmed_vouch(member, application)
    appeal.state = JoinFlowAppeal.State.APPROVED
    appeal.route = route
    appeal.decided_by = who
    appeal.decided_at = now
    appeal.save(update_fields=["state", "route", "decided_by", "decided_at"])
    join.suspension = MemberJoinEvent.Suspension.REINSTATING
    join.save(update_fields=["suspension"])
    # Moderator reactivates the same Slack account; the network call runs after commit.
    enforcement.dispatch_reinstatement(appeal)
    return appeal
