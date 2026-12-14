"""Detect Slack roster additions that the team_join callback did not report."""

import logging
from datetime import datetime, timedelta

from django.conf import settings
from django.db.models import Exists, OuterRef
from django.utils import timezone

from accounts.services.newsletter_sync_health import PURPOSE_OPS_ALERT
from core.operator_alerts import safe_error_fields
from course_management.package_mail import mail_idempotency_key, send_package_mail

from .models import JoinObservation, MemberJoinEvent, RosterMember

logger = logging.getLogger(__name__)


def alert_if_join_feed_silent(workspace_id: str, baseline_at: datetime, *, now=None) -> None:
    """After a successful poll, alert once per gap in callback delivery."""
    now = now or timezone.now()
    window = timedelta(minutes=settings.SLACK_JOIN_FEED_SILENCE_MINUTES)
    callbacks = MemberJoinEvent.objects.using("default").filter(workspace_id=workspace_id)
    last = callbacks.order_by("-received_at", "-pk").values_list("pk", "received_at").first()
    last_received = max(last[1], baseline_at) if last else baseline_at
    cutoff = now - window
    if last_received >= cutoff:
        return
    # The monitor only discovers new observations from a complete, verified active roster.
    # Wait through the delivery window after that first sighting so a racing callback can land.
    baseline_members = RosterMember.objects.filter(
        workspace_id=workspace_id, slack_user_id=OuterRef("slack_user_id"), baseline_validated=True
    )
    missed = (
        JoinObservation.objects.using("default")
        .filter(observed_at__gt=last_received, observed_at__lte=cutoff)
        .exclude(classification="historical")
        .filter(~Exists(baseline_members))
        .filter(~Exists(callbacks.filter(slack_user_id=OuterRef("slack_user_id"))))
        .exists()
    )
    if not missed:
        return
    gap = str(last[0]) if last else f"baseline-{int(baseline_at.timestamp())}"
    for slot, recipient in enumerate(("dev@dtcdev.click", "alexey@datatalks.club")):
        try:
            send_package_mail(
                purpose=PURPOSE_OPS_ALERT,
                to=recipient,
                context={
                    "alert_kind": "slack_join_feed_silent",
                    "alert_summary": (
                        f"The active Slack roster gained a member in {workspace_id}. "
                        "The website received no team_join callback for the configured window. "
                        "Check the Slack event subscription and Dapier workflow."
                    ),
                },
                idempotency_key=mail_idempotency_key(
                    "slack-join-feed", workspace_id, gap, str(slot)
                ),
                sender=settings.OPS_ALERT_RELAY_SENDER_ID,
            )
        except Exception as error:
            # Keep completed poll results and let the next poll retry the same delivery key.
            logger.error("slack_join_feed_alert_queue_failed", extra=safe_error_fields(error))
