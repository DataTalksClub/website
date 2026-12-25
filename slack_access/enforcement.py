"""Enforcement of confirmed outside-flow Slack joins through Moderator (#670 W4b).

``joins.ingest`` immediately records one durable ban request for each confirmed
outside-flow join. From there:

1. ``enqueue`` writes one durable job inside the ingest transaction, keyed per
   (workspace, member); nothing touches the network before that transaction
   commits. The job creates the one Moderator join-flow item (Moderator itself
   is idempotent on the same key) and records its ID on the join row.
2. The website immediately notifies Orin of that Moderator request. Orin
   verifies the request and uses Slack admin to deactivate the account. The
   worker reads open items and checks Slack itself when Moderator has no
   deactivation result. Once ``slack_status`` is ``deactivated``, one transaction
   records the confirmed result on the join,
   suspends the website membership and Slack request with the ``join_flow``
   label (not the abuse cascade), opens the appeal, and only then records the
   single suspension email to the matched account's verified address. A join
   with no DTC identity gets no email, and the reason is recorded.
3. An approved appeal (``appeals.decide``) asks Moderator to reactivate the same
   account (one durable job per join); the sync records the reactivation once
   Moderator reports ``slack_status`` ``active`` (or the reinstatement as
   ``reactivated``) and then sends the appeal outcome email once.

"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from allauth.account.models import EmailAddress
from community_base.jobs import dispatch_after_commit, schedule
from community_base.jobs.registry import JobContext, JobPayload, register_handler
from community_base.jobs.runner import RetryableJobError
from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from accounts.services.email_verification import is_account_email_verified
from core.operator_alerts import OperatorAlertError, queue_ops_alert

from . import moderator, services
from .invite_join_alert import alert_if_invites_not_joining
from .models import (
    Application,
    Decision,
    JoinFlowAppeal,
    MemberJoinEvent,
    Membership,
    RosterMember,
    Suspension,
)
from .review_requests import reconcile_pending_invitations
from .roster import client_from_settings
from .slack_api import SlackReadError

if TYPE_CHECKING:
    from .moderator import ModeratorClient

logger = logging.getLogger(__name__)

ENQUEUE_HANDLER = "slack_access.join-flow-enqueue"
REINSTATE_HANDLER = "slack_access.join-flow-reinstate"
SYNC_HANDLER = "slack_access.join-enforcement-sync"
SYNC_SCHEDULE = "slack_access.join-enforcement-sync"
#: Items read back per sync run; each is one bounded Moderator call.
SYNC_BATCH = 50
#: The durable job owns the first attempt; the sync retries only after this.
RETRY_AFTER = timedelta(minutes=10)
BAN_ALERT_AFTER = timedelta(minutes=5)
#: Moderator refusals that a retry cannot fix.
PERMANENT_ERRORS = frozenset(
    {
        "protected_member",
        "approved_member",
        "rejected",
        "unauthorized",
        "not_found",
        "invalid_response",
        "dismissed",
    }
)

PURPOSE_SUSPENDED = "slack-join-suspended"
PURPOSE_ORIN_BAN_REQUEST = "slack-join-ban-request"
PURPOSE_APPEAL_APPROVED = "slack-appeal-approved"
PURPOSE_APPEAL_DECLINED = "slack-appeal-declined"

Enforcement = MemberJoinEvent.Enforcement
JoinSuspension = MemberJoinEvent.Suspension
Notice = MemberJoinEvent.Notice


def connected() -> bool:
    """Return whether the Moderator client has a URL and credential."""

    return moderator.configured()


# --- 1. One Moderator item per (workspace, member) ---------------------------


def enqueue(join: MemberJoinEvent) -> None:
    """Called inside the ingest transaction: one durable job, network after commit."""

    dispatch_after_commit(
        ENQUEUE_HANDLER,
        key=f"slack-join-flow:{join.workspace_id}:{join.slack_user_id}",
        payload={"join_id": join.pk},
    )


def _evidence(join: MemberJoinEvent) -> dict[str, Any]:
    """Flat facts for the Moderator item: IDs and classifications, no PII."""

    return {
        "website_join_id": join.pk,
        "classification": join.classification,
        "reason": join.reason,
        "event_time": join.event_time.astimezone(UTC).isoformat(),
        "dtc_account_matched": join.matched_user_id is not None,
    }


def _record_error(join_id: int, code: str) -> None:
    MemberJoinEvent.objects.filter(pk=join_id, moderator_id="").update(moderator_error=code)
    logger.warning("slack_join_flow_moderator_error", extra={"join_id": join_id, "code": code})


def _client(client: ModeratorClient | None) -> ModeratorClient | None:
    if client is not None:
        return client
    try:
        return moderator.ModeratorClient()
    except moderator.ModeratorNotConfigured:
        return None


def _approval_recorded(join: MemberJoinEvent) -> bool:
    if join.outcome == MemberJoinEvent.Outcome.LEGITIMATE:
        return True
    return (
        Application.objects.using("default")
        .filter(
            Q(user_id=join.matched_user_id)
            | Q(user__slack_membership__slack_user_id=join.slack_user_id),
            Q(state__in=[Application.State.APPROVED, Application.State.JOINED])
            | Q(approved_at__isnull=False),
        )
        .exclude(state=Application.State.BANNED)
        .exists()
    )


def request_item(join_id: int, *, client: ModeratorClient | None = None) -> str:
    """Create (or find) the join's Moderator item and record its ID once."""

    join = MemberJoinEvent.objects.using("default").filter(pk=join_id).first()
    if (
        join is None
        or join.enforcement != Enforcement.ENQUEUED
        or join.moderator_id
        or join.moderator_error in PERMANENT_ERRORS
    ):
        return "skipped"
    # Approval can arrive after ingestion, while the job is queued or retrying.
    if _approval_recorded(join):
        _record_error(join_id, "approved_member")
        return "approved_member"
    client = _client(client)
    if client is None:
        _record_error(join_id, "not_configured")
        return "not_configured"
    try:
        item = client.enqueue(
            workspace_id=join.workspace_id,
            slack_user_id=join.slack_user_id,
            website_ref=f"dtc-join-{join.pk}",
            evidence=_evidence(join),
        )
    except moderator.ModeratorRejected as error:
        _record_error(join_id, error.code)
        return error.code
    except moderator.ModeratorUnavailable:
        _record_error(join_id, "unavailable")
        raise
    with transaction.atomic():
        services._lock()
        join = MemberJoinEvent.objects.get(pk=join_id)
        if join.moderator_id:
            return "skipped"  # A concurrent run recorded it first.
        join.moderator_id = item["id"]
        join.moderator_recorded_at = timezone.now()
        join.moderator_error = ""
        join.suspension = JoinSuspension.REQUESTED
        join.save(
            update_fields=["moderator_id", "moderator_recorded_at", "moderator_error", "suspension"]
        )
        _apply(join, item)
        if (
            join.suspension == JoinSuspension.REQUESTED
            and item.get("state") == "pending"
            and not item.get("resolution")
            and not _approval_recorded(join)
        ):
            _mail(
                PURPOSE_ORIN_BAN_REQUEST,
                None,
                "orin@dtcdev.click",
                {"request_id": join.moderator_id},
                join.moderator_id,
                sender=settings.OPS_ALERT_RELAY_SENDER_ID,
            )
    logger.info(
        "slack_join_flow_enqueued",
        extra={"join_id": join_id, "item_created": bool(item.get("created"))},
    )
    return "recorded"


@register_handler(ENQUEUE_HANDLER)
def run_enqueue(context: JobContext, payload: JobPayload) -> None:
    del context
    join_id = payload.get("join_id")
    if not isinstance(join_id, int):
        return
    try:
        request_item(join_id)
    except moderator.ModeratorUnavailable:
        raise RetryableJobError("moderator_unavailable") from None


# --- 2. The confirmed Slack result, then one email ------------------------------


def _moment(value: Any) -> datetime | None:
    # Moderator stores Unix seconds. Some responses use ISO timestamps.
    if type(value) in (float, int):
        try:
            return datetime.fromtimestamp(value, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str):
        return None
    try:
        parsed = parse_datetime(value)
    except ValueError:
        return None
    if parsed is None:
        return None
    return parsed if timezone.is_aware(parsed) else parsed.replace(tzinfo=UTC)


def _site() -> str:
    return str(settings.COMMUNITY_BASE["SITE_URL"]).rstrip("/")


def verified_address(user) -> str:
    """The account's verified address: its own email if verified, else the primary one."""

    if user.email and is_account_email_verified(user, user.email):
        return user.email
    return (
        EmailAddress.objects.filter(user=user, verified=True)
        .order_by("-primary", "pk")
        .values_list("email", flat=True)
        .first()
        or ""
    )


def _mail(
    purpose: str, user, address: str, context: dict, *parts: str, sender: str | None = None
) -> None:
    from course_management.package_mail import mail_idempotency_key, send_package_mail

    send_package_mail(
        purpose=purpose,
        to=address,
        context=context,
        idempotency_key=mail_idempotency_key(purpose, *parts),
        category="account",
        user=user,
        sender=sender,
    )


def _membership(join: MemberJoinEvent) -> Membership:
    member, _ = Membership.objects.get_or_create(slack_user_id=join.slack_user_id)
    user = join.matched_user
    if (
        member.user_id is None
        and user is not None
        and not Membership.objects.filter(user=user).exclude(pk=member.pk).exists()
    ):
        member.user = user
        member.save(update_fields=["user"])
    return member


def _roster_state(join: MemberJoinEvent, member: Membership, state: str, now) -> None:
    account = RosterMember.objects.filter(membership=member).first() or RosterMember(
        workspace_id=join.workspace_id, slack_user_id=join.slack_user_id, membership=member
    )
    account.slack_state = state
    account.state_source = "moderator"
    account.state_recorded_at = now
    account.moderator_ref = join.moderator_id
    account.save()


def _suspend(join: MemberJoinEvent, now) -> None:
    """Record the confirmed deactivation and the website suspension, then email once."""

    join.suspension = JoinSuspension.SUSPENDED
    join.deactivation_confirmed_at = now
    member = _membership(join)
    if member.banned_at is None:
        member.banned_at = now
        member.suspension = Suspension.JOIN_FLOW
        member.save(update_fields=["banned_at", "suspension"])
    _roster_state(join, member, RosterMember.SlackState.DEACTIVATED, now)
    user = join.matched_user
    application = Application.objects.filter(user=user).first() if user else None
    if application is not None and application.state != Application.State.BANNED:
        application.state = Application.State.BANNED
        application.suspension = Suspension.JOIN_FLOW
        application.redirect_digest = ""
        if member.suspension != Suspension.JOIN_FLOW or application.sponsor_id is not None:
            application.vouch_key = None
        application.save(update_fields=["state", "suspension", "redirect_digest", "vouch_key"])
        Decision.objects.create(application=application, actor=None, action="join_flow_suspend")
    if user is not None and member.suspension == Suspension.JOIN_FLOW:
        _, opened = JoinFlowAppeal.objects.get_or_create(
            join=join, defaults={"application": application}
        )
        if (
            opened
            and application is not None
            and application.suspension == Suspension.JOIN_FLOW
            and application.sponsor_id is None
            and application.vouch_key is None
        ):
            application.vouch_key = uuid4()
            application.save(update_fields=["vouch_key"])
    join.save(update_fields=["suspension", "deactivation_confirmed_at"])
    # Only now, after the recorded result: the single suspension email.
    _suspension_notice(join, now)


def _suspension_notice(join: MemberJoinEvent, now) -> None:
    if join.notice:
        return
    user = join.matched_user
    address = verified_address(user) if user is not None else ""
    member = Membership.objects.filter(slack_user_id=join.slack_user_id).first()
    if user is None:
        join.notice = Notice.NO_IDENTITY
    elif member is not None and member.suspension != Suspension.JOIN_FLOW:
        # An abuse ban follows the moderation policy: no join-flow appeal to offer.
        join.notice = Notice.MODERATION_BAN
    elif not address:
        join.notice = Notice.NO_ADDRESS
    else:
        _mail(
            PURPOSE_SUSPENDED,
            user,
            address,
            {"appeal_url": f"{_site()}{reverse('slack-access:appeal')}"},
            str(join.pk),
        )
        join.notice = Notice.SENT
    join.notice_recorded_at = now
    join.save(update_fields=["notice", "notice_recorded_at"])
    logger.info("slack_join_flow_notice", extra={"join_id": join.pk, "notice": join.notice})


def _reinstated(join: MemberJoinEvent, now) -> None:
    join.suspension = JoinSuspension.REINSTATED
    join.reactivation_confirmed_at = now
    join.save(update_fields=["suspension", "reactivation_confirmed_at"])
    member = Membership.objects.filter(slack_user_id=join.slack_user_id).first()
    if member is not None:
        _roster_state(join, member, RosterMember.SlackState.ACTIVE, now)
    appeal = JoinFlowAppeal.objects.filter(join=join).first()
    if appeal is not None and appeal.outcome_notified_at is None:
        notify_appeal_outcome(appeal, now)


def notify_appeal_outcome(appeal: JoinFlowAppeal, now) -> None:
    """The appeal outcome email, once per appeal, to the verified address."""

    user = appeal.join.matched_user
    address = verified_address(user) if user is not None else ""
    if address:
        approved = appeal.state == JoinFlowAppeal.State.APPROVED
        _mail(
            PURPOSE_APPEAL_APPROVED if approved else PURPOSE_APPEAL_DECLINED,
            user,
            address,
            {"request_url": f"{_site()}{reverse('slack-access:appeal')}"},
            str(appeal.pk),
        )
    appeal.outcome_notified_at = now
    appeal.save(update_fields=["outcome_notified_at"])


def _apply(join: MemberJoinEvent, item: dict, *, poll_error: str = "") -> None:
    """Apply one Moderator read-back to a locked join row."""

    now = timezone.now()
    status = item.get("slack_status")
    checked_at = _moment(item.get("slack_checked_at"))
    if status in ("active", "deactivated") and (
        join.slack_checked_at is None or (checked_at and checked_at >= join.slack_checked_at)
    ):
        join.slack_status = status
        join.slack_checked_at = checked_at
    join.last_polled_at = now
    join.moderator_error = poll_error
    join.save(
        update_fields=["slack_status", "slack_checked_at", "last_polled_at", "moderator_error"]
    )
    reinstatement = item.get("reinstatement") or {}
    if join.suspension == JoinSuspension.REQUESTED:
        if item.get("resolution") == "dismissed":
            # A moderator withdrew the item: nothing was deactivated, nothing to send.
            join.suspension = JoinSuspension.NONE
            join.moderator_error = "dismissed"
            join.save(update_fields=["suspension", "moderator_error"])
        elif join.slack_status == "deactivated":
            _suspend(join, now)
    elif join.suspension == JoinSuspension.REINSTATING and (
        (isinstance(reinstatement, dict) and reinstatement.get("state") == "reactivated")
        or join.slack_status == "active"
    ):
        _reinstated(join, now)


def refresh(join_id: int, *, client: ModeratorClient) -> None:
    join = MemberJoinEvent.objects.using("default").filter(pk=join_id).first()
    if join is None or not join.moderator_id:
        return
    try:
        item = client.item(join.moderator_id)
    except moderator.ModeratorError as error:
        MemberJoinEvent.objects.filter(pk=join_id, suspension=join.suspension).update(
            moderator_error=error.code, last_polled_at=timezone.now()
        )
        raise
    poll_error = ""
    if (
        join.suspension == JoinSuspension.REQUESTED
        and item.get("resolution") != "dismissed"
        and item.get("slack_status") != "deactivated"
    ):
        # The Moderator GET reads its queue; it never queries Slack. Check
        # directly while waiting for an operator to record the result there.
        try:
            status = client_from_settings().member_status(join.workspace_id, join.slack_user_id)
        except SlackReadError as error:
            logger.warning(
                "slack_join_flow_status_check_failed",
                extra={"join_id": join_id, "code": str(error)},
            )
            poll_error = "slack_check_failed"
        else:
            item = {
                **item,
                "slack_status": status,
                "slack_checked_at": timezone.now().isoformat(),
            }
    with transaction.atomic():
        services._lock()
        current = MemberJoinEvent.objects.get(pk=join_id)
        if current.suspension == join.suspension and current.last_polled_at == join.last_polled_at:
            _apply(current, item, poll_error=poll_error)


# --- 3. Reinstatement after an approved appeal -------------------------------------


def dispatch_reinstatement(appeal: JoinFlowAppeal) -> None:
    """Inside the approval transaction: one durable reinstate job per join."""

    dispatch_after_commit(
        REINSTATE_HANDLER,
        key=f"slack-join-reinstate:{appeal.join_id}",
        payload={"appeal_id": appeal.pk},
    )


def request_reinstatement(appeal_id: int, *, client: ModeratorClient | None = None) -> str:
    appeal = JoinFlowAppeal.objects.select_related("join").filter(pk=appeal_id).first()
    if (
        appeal is None
        or appeal.state != JoinFlowAppeal.State.APPROVED
        or appeal.reinstatement_requested_at is not None
        or not appeal.join.moderator_id
    ):
        return "skipped"
    client = _client(client)
    if client is None:
        return "not_configured"
    try:
        item = client.reinstate(appeal.join.moderator_id, appeal_ref=f"dtc-appeal-{appeal.pk}")
    except moderator.ModeratorRejected as error:
        logger.warning(
            "slack_join_flow_reinstate_refused", extra={"appeal_id": appeal_id, "code": error.code}
        )
        return error.code
    with transaction.atomic():
        services._lock()
        appeal = JoinFlowAppeal.objects.get(pk=appeal_id)
        if appeal.reinstatement_requested_at is not None:
            return "skipped"
        appeal.reinstatement_requested_at = timezone.now()
        appeal.save(update_fields=["reinstatement_requested_at"])
        _apply(MemberJoinEvent.objects.get(pk=appeal.join_id), item)
    logger.info("slack_join_flow_reinstate_requested", extra={"appeal_id": appeal_id})
    return "requested"


@register_handler(REINSTATE_HANDLER)
def run_reinstate(context: JobContext, payload: JobPayload) -> None:
    del context
    appeal_id = payload.get("appeal_id")
    if not isinstance(appeal_id, int):
        return
    try:
        request_reinstatement(appeal_id)
    except moderator.ModeratorUnavailable:
        raise RetryableJobError("moderator_unavailable") from None


# --- The periodic read-back ------------------------------------------------------


def sync(*, client: ModeratorClient | None = None, now: datetime | None = None) -> dict[str, int]:
    """Retry stalled requests and read open items back; bounded per run."""

    counts = {"enqueued": 0, "polled": 0, "reinstated": 0, "unavailable": 0}
    if not connected():
        return counts
    client = _client(client)
    if client is None:
        return counts
    from django.conf import settings as django_settings
    from django.db import connections

    precheck_db = (
        "replica"
        if "replica" in django_settings.DATABASES and not connections["default"].in_atomic_block
        else "default"
    )
    now = now or timezone.now()
    stale = now - RETRY_AFTER
    pending = (
        MemberJoinEvent.objects.using(precheck_db)
        .filter(
            enforcement=Enforcement.ENQUEUED,
            moderator_id="",
            enforcement_requested_at__lte=stale,
        )
        .exclude(moderator_error__in=PERMANENT_ERRORS)
        .order_by("pk")
        .values_list("pk", flat=True)[:SYNC_BATCH]
    )
    approved = (
        JoinFlowAppeal.objects.using(precheck_db)
        .filter(
            state=JoinFlowAppeal.State.APPROVED,
            reinstatement_requested_at__isnull=True,
            decided_at__lte=stale,
        )
        .order_by("pk")
        .values_list("pk", flat=True)[:SYNC_BATCH]
    )
    open_items = (
        MemberJoinEvent.objects.using(precheck_db)
        .filter(suspension__in=[JoinSuspension.REQUESTED, JoinSuspension.REINSTATING])
        .exclude(moderator_id="")
        .order_by(F("last_polled_at").asc(nulls_first=True), "pk")
        .values_list("pk", flat=True)[:SYNC_BATCH]
    )
    try:
        for join_id in list(pending):
            if request_item(join_id, client=client) == "recorded":
                counts["enqueued"] += 1
        for appeal_id in list(approved):
            if request_reinstatement(appeal_id, client=client) == "requested":
                counts["reinstated"] += 1
        for join_id in list(open_items):
            try:
                refresh(join_id, client=client)
            except moderator.ModeratorRejected as error:
                logger.warning(
                    "slack_join_flow_poll_refused", extra={"join_id": join_id, "code": error.code}
                )
            counts["polled"] += 1
    except moderator.ModeratorUnavailable:
        # Leave everything as it is; the next run starts again.
        counts["unavailable"] += 1
    logger.info("slack_join_enforcement_sync", extra=counts)
    return counts


@register_handler(SYNC_HANDLER)
def run_sync(context: JobContext, payload: JobPayload) -> None:
    del context, payload
    try:
        sync()
    finally:
        alert_overdue_bans()
    reconcile_pending_invitations()
    alert_if_invites_not_joining()


def alert_overdue_bans(*, now: datetime | None = None) -> None:
    """Queue one notice per destination for each still-unconfirmed ban."""

    overdue = (
        MemberJoinEvent.objects.using("default")
        .filter(
            enforcement_requested_at__lt=(now or timezone.now()) - BAN_ALERT_AFTER,
            deactivation_confirmed_at__isnull=True,
        )
        .exclude(moderator_error="dismissed")
    )
    for join_id in overdue.values_list("pk", flat=True):
        try:
            with transaction.atomic():
                services._lock()  # Serialize the alert check with Moderator confirmation.
                join = overdue.filter(pk=join_id).first()
                if join is None or join.enforcement_requested_at is None:
                    continue
                queued_at = join.enforcement_requested_at.isoformat()
                if join.moderator_error:
                    progress = f"Last error: {join.moderator_error}."
                elif not join.moderator_id:
                    progress = "Moderator has not acknowledged the request."
                elif join.slack_checked_at is None:
                    progress = "No Slack status check has succeeded."
                else:
                    progress = (
                        f"Last Slack check: {join.slack_status} at "
                        f"{join.slack_checked_at.isoformat()}."
                    )
                context = {
                    "alert_kind": "Slack join ban overdue",
                    "alert_summary": (
                        f"Slack has yet to confirm deactivation for website join {join_id}. "
                        f"The website queued its ban at {queued_at}. {progress} "
                        "The policy requires banning anyone without approval in the Dapier DB "
                        "right away. Check the join and the Moderator queue."
                    ),
                }
                key = f"slack-join-ban-overdue:{join_id}"
                queue_ops_alert(f"{key}:ops", context)
                queue_ops_alert(f"{key}:owner", context, recipient="alexey@datatalks.club")
        except OperatorAlertError as error:
            logger.warning(
                "slack_join_ban_alert_failed", extra={"join_id": join_id, "code": error.code}
            )


# Every two minutes on the worker (``WORKER_LOCAL_SCHEDULES``), including alerts
# when the Moderator connection is unavailable.
schedule(SYNC_HANDLER, cron="*/2 * * * *", payload={}, name=SYNC_SCHEDULE)
