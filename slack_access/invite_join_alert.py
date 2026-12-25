"""Alert when confirmed applicants still need an operator to send a Slack invitation."""

import logging
from datetime import datetime, timedelta

from django.utils import timezone

from core.operator_alerts import OperatorAlertError, queue_ops_alert

from .models import Application
from .review_requests import INVITED, current_requests

logger = logging.getLogger(__name__)

#: How long a request may wait for its Slack invitation.
WAIT = timedelta(hours=24)
#: Older requests were answered or abandoned; they are not today's queue.
LOOKBACK = timedelta(days=14)


def waiting_requests(*, now: datetime | None = None) -> int:
    """Requests older than ``WAIT`` that still need a Slack invitation."""

    now = now or timezone.now()
    return (
        current_requests(Application.objects.using("default"))
        .filter(review_requested_at__gt=now - LOOKBACK, review_requested_at__lte=now - WAIT)
        .exclude(INVITED)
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
            f"{int(WAIT.total_seconds() // 3600)} hours ago and are still waiting for it. Slack "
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
