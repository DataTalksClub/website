"""Detect repeated Google account-link denials in the existing identity audit."""

from datetime import timedelta

from community_base.jobs import schedule
from community_base.jobs.registry import JobContext, JobPayload, register_handler
from django.utils import timezone

from core.models import AuditEvent
from core.operator_alerts import notify_operator_alert
from course_management.observability import record_event

HANDLER = "accounts.monitor-google-link-conflicts"
ACTION = "accounts.identity.link_conflict"
ALERT = "google_account_link_conflicts"
LOOKBACK = timedelta(hours=1)
ALERT_THRESHOLD = 2


@register_handler(HANDLER)
def monitor_google_link_conflicts(context: JobContext, payload: JobPayload) -> None:
    del context, payload
    now = timezone.now()
    conflicts = AuditEvent.objects.filter(
        action=ACTION,
        outcome=AuditEvent.Outcome.DENIED,
        metadata__provider="google",
        created_at__gt=now - LOOKBACK,
        created_at__lte=now,
    ).order_by("created_at", "id")
    count = conflicts.count()
    record_event("auth.google_link_conflict_window", properties={"count": count})
    if count >= ALERT_THRESHOLD:
        audit_event_id = conflicts.values_list("id", flat=True).first()
        if audit_event_id is not None:
            notify_operator_alert(ALERT, {"audit_event_id": audit_event_id}, now=now)


schedule(HANDLER, cron="*/15 * * * *", payload={}, name=HANDLER)
