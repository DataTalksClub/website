"""Alert when opened invites stop ending in Slack joins.

The DTC invite hands the applicant to one shared upstream Slack link. When
that link is deactivated, exhausted or expired in Slack, every applicant lands
on "This link is no longer active": the website cannot see that page, only its
effect, which is a run of opened invites with no ``team_join`` (intake
62522b65: the link was dead for a day before anyone looked). Three in a row is
the signal; one notice per destination and UTC day asks an operator to check
the link and rotate it in Studio.
"""

import logging
from datetime import datetime, timedelta

from django.utils import timezone

from core.operator_alerts import OperatorAlertError, queue_ops_alert

from .models import Application, InviteDestination

logger = logging.getLogger(__name__)

#: Opened invites in a row, without a join, that raise the notice.
STREAK = 3
#: A join normally follows the opening within minutes; wait this long first.
SETTLE = timedelta(minutes=30)
#: A join later than this was not the invite working (e.g. a manual addition).
JOIN_WINDOW = timedelta(hours=2)
#: Older openings say nothing about the destination as it is now.
LOOKBACK = timedelta(hours=48)


def alert_if_invites_not_joining(*, now: datetime | None = None) -> bool:
    """Queue the notice when the latest settled openings all failed to join."""

    now = now or timezone.now()
    rotated_at = (
        InviteDestination.objects.using("default")
        .filter(key="slack-invite")
        .values_list("rotated_at", flat=True)
        .first()
    )
    since = now - LOOKBACK
    if rotated_at is not None and rotated_at > since:
        since = rotated_at
    latest = list(
        Application.objects.using("default")
        .filter(redirect_consumed_at__gt=since, redirect_consumed_at__lte=now - SETTLE)
        .order_by("-redirect_consumed_at")
        .values_list("redirect_consumed_at", "joined_at")[:STREAK]
    )
    if len(latest) < STREAK or any(
        opened_at is not None and joined_at is not None and joined_at <= opened_at + JOIN_WINDOW
        for opened_at, joined_at in latest
    ):
        return False
    context = {
        "alert_kind": "Slack invites are not ending in joins",
        "alert_summary": (
            f"The last {STREAK} approved applicants who opened their Slack invitation "
            "did not join the workspace. The shared Slack invite link is probably no "
            "longer active. Open it from Slack in a private window; if Slack says the "
            "link is no longer active, create a new invite link in Slack and save it at "
            "/studio/slack/destination/. Applicants can then open their invitation again."
        ),
    }
    destination = int(rotated_at.timestamp()) if rotated_at else "environment"
    key = f"slack-invite-join-gap:{destination}:{now:%Y%m%d}"
    try:
        queue_ops_alert(f"{key}:ops", context)
        queue_ops_alert(f"{key}:owner", context, recipient="alexey@datatalks.club")
    except OperatorAlertError as error:
        logger.warning("slack_invite_join_alert_failed", extra={"code": error.code})
    return True
