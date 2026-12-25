"""Alert when requested Slack invitations wait too long.

An approved applicant who confirms their invitation is queued for a Slack
invitation that an operator sends by hand to the account's email address (the
Free plan has no API for it; ``services._consume``). Nothing else moves that
queue, so a request older than ``WAIT`` means approved people are locked out
until someone works it: one notice per UTC day says how many are waiting.
"""

import logging
from datetime import datetime, timedelta

from django.db.models import Exists, OuterRef
from django.utils import timezone

from core.operator_alerts import OperatorAlertError, queue_ops_alert

from .models import Application, Decision, Membership

logger = logging.getLogger(__name__)

#: How long a request may wait for its Slack invitation and the join.
WAIT = timedelta(hours=24)
#: Older requests were answered or abandoned; they are not today's queue.
LOOKBACK = timedelta(days=14)


def waiting_requests(*, now: datetime | None = None) -> int:
    """Open invitation requests older than ``WAIT`` (approved, asked, not joined)."""

    now = now or timezone.now()
    asked = Decision.objects.using("default").filter(
        application_id=OuterRef("pk"),
        action="request_invite_review",
        created_at__gte=OuterRef("redirect_consumed_at"),
        created_at__gt=now - LOOKBACK,
    )
    still_fresh = asked.filter(created_at__gt=now - WAIT)
    return (
        Application.objects.using("default")
        .filter(
            state=Application.State.APPROVED,
            joined_at__isnull=True,
            redirect_consumed_at__isnull=False,
        )
        .filter(Exists(asked))
        .exclude(Exists(still_fresh))
        .exclude(Exists(Membership.objects.filter(user_id=OuterRef("user_id"), present=True)))
        .count()
    )


def alert_if_invites_not_joining(*, now: datetime | None = None) -> bool:
    """Queue the notice when requests have waited longer than ``WAIT``."""

    now = now or timezone.now()
    waiting = waiting_requests(now=now)
    if not waiting:
        return False
    context = {
        "alert_kind": "Slack invitations are waiting to be sent",
        "alert_summary": (
            f"{waiting} approved applicants asked for their Slack invitation more than "
            f"{int(WAIT.total_seconds() // 3600)} hours ago and have not joined. Slack "
            "invitations are sent by hand: list the open requests with "
            "`dtc slack recover preview` and invite each listed email address in Slack "
            "(Invite people, by email; never a shared invite link)."
        ),
    }
    key = f"slack-invite-waiting:{now:%Y%m%d}"
    try:
        queue_ops_alert(f"{key}:ops", context)
        queue_ops_alert(f"{key}:owner", context, recipient="alexey@datatalks.club")
    except OperatorAlertError as error:
        logger.warning("slack_invite_join_alert_failed", extra={"code": error.code})
    return True
