"""Slack member joins reported by Dapier: validation, classification and recording.

Policy (#670 "Join checks"), evaluated in this order for the reported
workspace and Slack member ID at the Slack ``event_time``:

1. ``outside_flow`` / ``banned_member``: the Slack member's website membership is
   suspended, or its Slack account is recorded as deactivated.
2. ``baseline`` / ``baseline_member``: the member is baseline-validated in the
   roster baseline and the join is not later than the baseline capture. A
   baseline member reported as joining after the capture is ``review`` /
   ``baseline_after_cutover``.
3. Identity. Candidates are the accounts holding the reported email as a
   *verified* address plus the account already bound to this Slack member.
   - more than one candidate: ``review`` / ``ambiguous_identity``;
   - the candidate is bound to a different Slack member: ``review`` /
     ``identity_bound_elsewhere``;
   - the candidate is inactive or quarantined: ``review`` / ``ineligible_account``;
   - no candidate and no email: ``review`` / ``missing_email``;
   - no candidate, but the email exists only unverified: ``review`` /
     ``unverified_identity``;
   - no candidate and no DTC address at all: ``outside_flow`` / ``no_dtc_identity``.
4. Approval for the unique verified account:
   - website-suspended account or banned application: ``outside_flow`` /
     ``banned_account``;
   - application approved (or joined) with ``approved_at <= event_time``:
     ``website_approved`` / ``approved_before_join``;
   - approved only after the join: ``review`` / ``approved_after_join``;
   - approved or joined with no recorded approval date: ``review`` /
     ``approval_date_missing``;
   - a pending or declined renewal still has a previous approval:
     ``review`` / ``previous_approval``;
   - anything else (none, pending, rejected): ``outside_flow`` /
     ``no_effective_approval``.

Intended action: ``none`` for baseline and website-approved joins, ``review``
for review, ``moderator_ban`` for outside-flow joins. A website-approved join
goes through ``services.observe_join`` (marks the application joined, binds the
membership, records the vouch edge).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from accounts.identity_resolution import identity_state_eligible

from . import enforcement, services
from .models import Application, MemberJoinEvent, Membership, RosterMember

MAX_BODY_BYTES = 4096
FIELDS = frozenset({"workspace_id", "slack_user_id", "event_id", "event_time", "email"})
_WORKSPACE = re.compile(r"^[TE][A-Z0-9]{2,31}$")
_SLACK_USER = re.compile(r"^[UW][A-Z0-9]{2,31}$")
_EVENT_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_EPOCH = re.compile(r"^[0-9]{1,12}(\.[0-9]{1,9})?$")
# Slack launched in 2013; no real join predates it.
_EARLIEST = datetime(2013, 1, 1, tzinfo=UTC)
_CLOCK_SKEW = timedelta(hours=1)

Classification = MemberJoinEvent.Classification
Action = MemberJoinEvent.IntendedAction
Enforcement = MemberJoinEvent.Enforcement

INTENDED_ACTION = {
    Classification.BASELINE: Action.NONE,
    Classification.WEBSITE_APPROVED: Action.NONE,
    Classification.REVIEW: Action.REVIEW,
    Classification.OUTSIDE_FLOW: Action.MODERATOR_BAN,
}


#: Readable Studio labels for the reason codes above (the API keeps the codes).
REASON_LABELS = {
    "banned_member": "Slack member already suspended",
    "baseline_member": "Member at the roster baseline",
    "baseline_after_cutover": "Baseline member reported after the baseline",
    "ambiguous_identity": "More than one matching account",
    "identity_bound_elsewhere": "Account bound to another Slack member",
    "ineligible_account": "Account inactive or restricted",
    "missing_email": "No email in the report",
    "unverified_identity": "Email not verified on the site",
    "no_dtc_identity": "No DataTalks.Club account",
    "banned_account": "Account's Slack access revoked",
    "approved_before_join": "Approved before joining",
    "approved_after_join": "Approved only after joining",
    "approval_date_missing": "Approval date unavailable",
    "previous_approval": "Previously approved",
    "no_effective_approval": "No approval when joining",
}


def reason_label(reason: str) -> str:
    return REASON_LABELS.get(reason, reason.replace("_", " ").capitalize())


class InvalidJoinReport(ValueError):
    """The body does not match the callback contract. The message is code-owned."""


@dataclass(frozen=True)
class JoinReport:
    workspace_id: str
    slack_user_id: str
    event_id: str
    event_time: datetime
    # Transient: used for matching only and never stored or logged.
    email: str | None

    def __repr__(self) -> str:  # Never let the address reach a traceback or log.
        return f"JoinReport(event_id={self.event_id!r}, slack_user_id={self.slack_user_id!r})"


def _event_time(value: Any, *, now: datetime) -> datetime:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise InvalidJoinReport("event_time must be Slack epoch seconds")
    text = str(value) if not isinstance(value, float) else repr(value)
    if not _EPOCH.fullmatch(text):
        raise InvalidJoinReport("event_time must be Slack epoch seconds")
    try:
        seconds = Decimal(text)
        moment = datetime.fromtimestamp(float(seconds), tz=UTC)
    except (InvalidOperation, OverflowError, OSError, ValueError):
        raise InvalidJoinReport("event_time must be Slack epoch seconds") from None
    if moment < _EARLIEST or moment > now + _CLOCK_SKEW:
        raise InvalidJoinReport("event_time is out of range")
    return moment


def _email(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidJoinReport("email must be a string or null")
    value = value.strip()
    local, at, domain = value.rpartition("@")
    if (
        not value
        or len(value) > 254
        or not at
        or not local
        or "@" in local
        or "." not in domain
        or any(character.isspace() or ord(character) < 32 for character in value)
    ):
        raise InvalidJoinReport("email must be one address or null")
    return value


def parse_report(payload: Any, *, now: datetime | None = None) -> JoinReport:
    """Strict schema: exactly the five documented fields, all present."""

    if not isinstance(payload, dict) or set(payload) != FIELDS:
        raise InvalidJoinReport("use exactly the documented fields")
    workspace_id = payload["workspace_id"]
    slack_user_id = payload["slack_user_id"]
    event_id = payload["event_id"]
    if not isinstance(workspace_id, str) or not _WORKSPACE.fullmatch(workspace_id):
        raise InvalidJoinReport("workspace_id is invalid")
    if not isinstance(slack_user_id, str) or not _SLACK_USER.fullmatch(slack_user_id):
        raise InvalidJoinReport("slack_user_id is invalid")
    if not isinstance(event_id, str) or not _EVENT_ID.fullmatch(event_id):
        raise InvalidJoinReport("event_id is invalid")
    return JoinReport(
        workspace_id=workspace_id,
        slack_user_id=slack_user_id,
        event_id=event_id,
        event_time=_event_time(payload["event_time"], now=now or timezone.now()),
        email=_email(payload["email"]),
    )


@dataclass(frozen=True)
class Verdict:
    classification: str
    reason: str
    user: Any = None
    application: Application | None = None
    identity_ambiguous: bool = False
    # A verified address of ``user``, passed on to ``observe_join`` only.
    match_email: str = ""


def classify(report: JoinReport) -> Verdict:
    """Apply the module policy. Reads only; never changes state."""

    member = Membership.objects.filter(slack_user_id=report.slack_user_id).first()
    roster = (
        RosterMember.objects.filter(
            workspace_id=report.workspace_id, slack_user_id=report.slack_user_id
        )
        .select_related("baseline_snapshot")
        .first()
    )
    if (member is not None and member.banned_at is not None) or (
        roster is not None and roster.slack_state == RosterMember.SlackState.DEACTIVATED
    ):
        return Verdict(Classification.OUTSIDE_FLOW, "banned_member")
    if roster is not None and roster.baseline_validated:
        captured = roster.baseline_snapshot.captured_at if roster.baseline_snapshot else None
        if captured is not None and report.event_time <= captured:
            return Verdict(Classification.BASELINE, "baseline_member")
        return Verdict(Classification.REVIEW, "baseline_after_cutover")

    addresses = (
        list(
            EmailAddress.objects.filter(email__iexact=report.email)
            .order_by("-verified", "pk")
            .values_list("user_id", "verified", "email")[:20]
        )
        if report.email
        else []
    )
    verified = {user_id: email for user_id, is_verified, email in addresses if is_verified}
    candidates = set(verified)
    if member is not None and member.user_id is not None:
        candidates.add(member.user_id)
    if len(candidates) > 1:
        return Verdict(Classification.REVIEW, "ambiguous_identity", identity_ambiguous=True)
    if not candidates:
        if not report.email:
            return Verdict(Classification.REVIEW, "missing_email")
        if addresses:
            return Verdict(Classification.REVIEW, "unverified_identity")
        return Verdict(Classification.OUTSIDE_FLOW, "no_dtc_identity")

    user = get_user_model().objects.get(pk=candidates.pop())
    if Membership.objects.filter(user=user).exclude(slack_user_id=report.slack_user_id).exists():
        return Verdict(
            Classification.REVIEW, "identity_bound_elsewhere", user=user, identity_ambiguous=True
        )
    if not user.is_active or not identity_state_eligible(user):
        return Verdict(Classification.REVIEW, "ineligible_account", user=user)
    match_email = verified.get(user.pk) or (
        EmailAddress.objects.filter(user=user, verified=True)
        .order_by("-primary", "pk")
        .values_list("email", flat=True)
        .first()
        or ""
    )
    application = Application.objects.filter(user=user).first()
    if Membership.objects.filter(user=user, banned_at__isnull=False).exists() or (
        application is not None and application.state == Application.State.BANNED
    ):
        return Verdict(Classification.OUTSIDE_FLOW, "banned_account", user, application)
    if application is not None and application.state in {
        Application.State.APPROVED,
        Application.State.JOINED,
    }:
        if application.approved_at is None:
            return Verdict(Classification.REVIEW, "approval_date_missing", user, application)
        if application.approved_at <= report.event_time:
            return Verdict(
                Classification.WEBSITE_APPROVED,
                "approved_before_join",
                user,
                application,
                match_email=match_email,
            )
        return Verdict(Classification.REVIEW, "approved_after_join", user, application)
    if application is not None and application.approved_at is not None:
        return Verdict(Classification.REVIEW, "previous_approval", user, application)
    return Verdict(Classification.OUTSIDE_FLOW, "no_effective_approval", user, application)


@dataclass(frozen=True)
class IngestResult:
    join: MemberJoinEvent
    created: bool


def _existing(report: JoinReport) -> MemberJoinEvent | None:
    return MemberJoinEvent.objects.filter(
        Q(event_id=report.event_id)
        | Q(workspace_id=report.workspace_id, slack_user_id=report.slack_user_id)
    ).first()


def _redelivered(join: MemberJoinEvent, report: JoinReport) -> MemberJoinEvent:
    join.redeliveries += 1
    join.last_redelivered_at = timezone.now()
    join.save(update_fields=["redeliveries", "last_redelivered_at"])
    if (
        join.event_id == report.event_id
        and join.workspace_id == report.workspace_id
        and join.slack_user_id == report.slack_user_id
        and join.event_time == report.event_time
        and join.intended_action == Action.MODERATOR_BAN
        and join.ban_status == Enforcement.NOT_REQUESTED
        and join.outcome != MemberJoinEvent.Outcome.LEGITIMATE
        and classify(report).classification == Classification.OUTSIDE_FLOW
    ):
        # A delivery to an older replica may have recorded the decision without a job.
        join.enforcement = Enforcement.ENQUEUED
        join.enforcement_requested_at = timezone.now()
        join.save(update_fields=["enforcement", "enforcement_requested_at"])
        enforcement.enqueue(join)
    return join


@transaction.atomic
def _record(report: JoinReport) -> IngestResult:
    services._lock()
    existing = _existing(report)
    if existing is not None:
        return IngestResult(_redelivered(existing, report), created=False)

    verdict = classify(report)
    intended = INTENDED_ACTION[Classification(verdict.classification)]
    state = Enforcement.ENQUEUED if intended == Action.MODERATOR_BAN else Enforcement.NOT_APPLICABLE
    join = MemberJoinEvent.objects.create(
        event_id=report.event_id,
        workspace_id=report.workspace_id,
        slack_user_id=report.slack_user_id,
        event_time=report.event_time,
        classification=verdict.classification,
        reason=verdict.reason,
        intended_action=intended,
        enforcement=state,
        enforcement_requested_at=timezone.now() if state == Enforcement.ENQUEUED else None,
        email_present=bool(report.email),
        identity_ambiguous=verdict.identity_ambiguous,
        matched_user=verdict.user,
        application=verdict.application,
    )
    if verdict.classification == Classification.WEBSITE_APPROVED:
        # The existing join path: application joined, membership bound, vouch edge.
        services.observe_join(
            report.slack_user_id, email=verdict.match_email, joined_at=report.event_time
        )
    if state == Enforcement.ENQUEUED:
        enforcement.enqueue(join)
    return IngestResult(join, created=True)


def ingest(report: JoinReport) -> IngestResult:
    """Record one join once. Concurrent duplicates resolve to the stored row."""

    try:
        return _record(report)
    except IntegrityError:
        with transaction.atomic():
            services._lock()
            existing = _existing(report)
            if existing is None:
                raise
            return IngestResult(_redelivered(existing, report), created=False)


def summary(result: IngestResult) -> dict[str, Any]:
    """Return the join decision without identity or email."""

    join = result.join
    return {
        "status": "recorded" if result.created else "duplicate",
        "join_id": join.pk,
        "classification": join.classification,
        "reason": join.reason,
        "intended_action": join.intended_action,
        "ban_status": join.ban_status,
    }
