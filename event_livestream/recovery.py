"""Reconcile the bound ingest independently of the attendee announcement."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from django.db import transaction

from core.operator_alerts import OperatorAlertError, queue_ops_alert
from course_management.package_mail import mail_idempotency_key

from . import dapier
from .models import EventLivestream, LivestreamRehearsal

logger = logging.getLogger(__name__)
Broadcast = EventLivestream | LivestreamRehearsal

NO_INGEST_GRACE = timedelta(seconds=60)
RETRY_DELAY = timedelta(minutes=2)
MAX_RESTARTS = 3
REJOIN_GRACE = timedelta(minutes=15)
STOP_REASONS = {
    "meeting_inactive": (
        "Ask the host to rejoin Zoom. If the meeting is over, finish the YouTube broadcast."
    ),
    "broadcast_complete": (
        "YouTube ended the original broadcast. Decide whether to continue and share any "
        "replacement manually."
    ),
    "recovery_ineligible": (
        "Check the original Zoom meeting, YouTube broadcast and stream binding before "
        "attempting a manual restart."
    ),
    "restart_rejected": (
        "Zoom rejected the restart. Check the host's custom livestream controls and use "
        "the original stream if it is still live."
    ),
    "retries_exhausted": (
        "Check that Zoom is sending to the original YouTube stream and restart the custom "
        "livestream manually if needed."
    ),
    "finish_failed": (
        "Verify whether YouTube completed the broadcast and retry the intentional finish if needed."
    ),
}


def provider_payload(row: Broadcast, ref: str) -> dict[str, str]:
    return {
        "event_ref": ref,
        "broadcast_id": row.broadcast_id,
        "stream_id": row.stream_id,
        "zoom_meeting_id": row.zoom_meeting_id,
        "privacy": row.privacy,
    }


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def status(row: Broadcast) -> dict[str, Any]:
    return {
        "managed": row.managed_recovery,
        "feed_missing_since": _iso(row.feed_missing_since),
        "interruption_alerted_at": _iso(row.interruption_alerted_at),
        "attempts": row.recovery_attempts,
        "stopped_reason": row.recovery_stopped_reason or None,
        "feed_restored_at": _iso(row.ingest_restored_at),
        "finish_requested_at": _iso(row.finish_requested_at),
        "finish_confirmed_at": _iso(row.finish_confirmed_at),
    }


def _alert(row: Broadcast, ref: str, now: datetime, reason: str) -> bool:
    # Rehearsals exercise the state machine without sending production mail.
    if isinstance(row, LivestreamRehearsal):
        return True
    when = row.feed_missing_since or row.finish_requested_at or now
    key = mail_idempotency_key("livestream", ref, f"{reason}:{when.isoformat()}")
    action = STOP_REASONS.get(
        reason,
        "Tell the Zoom host now. Check the original YouTube watch link. "
        "Automatic recovery will try the same stream while the meeting is active.",
    )
    try:
        queue_ops_alert(
            key,
            {
                "alert_kind": f"Livestream {reason.replace('_', ' ')}",
                "alert_summary": f"Event {row.event.public_id or ref}\n{row.watch_url}\n{action}",
            },
        )
    except OperatorAlertError:
        logger.warning("livestream_recovery_alert_queue_failed", extra={"event_ref": ref})
        return False
    return True


def _escalate(row: Broadcast, ref: str, now: datetime, reason: str) -> None:
    if row.recovery_stopped_reason != reason:
        row.recovery_escalated_at = None
    row.recovery_stopped_reason = reason
    if row.recovery_escalated_at is None and _alert(row, ref, now, reason):
        row.recovery_escalated_at = now


def request_finish(row: Broadcast, now: datetime) -> None:
    """Persist the intent under the same lock as start and restart."""
    if row.finish_requested_at is None:
        row.finish_requested_at = now
        row.recovery_retry_at = None
        row.save(update_fields=("finish_requested_at", "recovery_retry_at", "updated_at"))


def _mark_finished(row: Broadcast, now: datetime, *, confirmed: bool) -> None:
    if confirmed:
        row.finish_confirmed_at = row.finish_confirmed_at or now
    row.state = type(row).State.FINISHED
    if isinstance(row, LivestreamRehearsal):
        row.finished_at = row.finished_at or now


def finish(row: Broadcast, ref: str, now: datetime) -> None:
    """Complete the original broadcast and preserve the replay and its binding."""
    if row.recovery_retry_at and now < row.recovery_retry_at:
        return
    try:
        result = dapier.call("finish", provider_payload(row, ref))
    except dapier.DapierError as error:
        if error.code == "privacy_mismatch" and isinstance(row, LivestreamRehearsal):
            row.provider_ready = False
            row.provider_privacy = ""
        if not error.retryable or now - (row.finish_requested_at or now) >= RETRY_DELAY:
            _escalate(row, ref, now, "finish_failed")
    else:
        if result.get("finished") is True:
            _mark_finished(row, now, confirmed=True)
            row.recovery_retry_at = None
            if row.recovery_stopped_reason == "finish_failed":
                row.recovery_stopped_reason = ""
            row.save()
            return
        if result.get("life_cycle_status") in {"created", "ready"} and not row.started_at:
            _mark_finished(row, now, confirmed=False)
            row.save()
            return
        if now - (row.finish_requested_at or now) >= RETRY_DELAY:
            _escalate(row, ref, now, "finish_failed")
    row.recovery_retry_at = now + RETRY_DELAY
    row.save()


def _has_ingest(observation: dict[str, Any]) -> bool:
    return (
        observation.get("stream_status") == "active"
        and observation.get("health_status") != "noData"
    )


def _missing_ingest(observation: dict[str, Any]) -> bool:
    return observation.get("stream_status") in {"ready", "inactive"} or (
        observation.get("stream_status") == "active"
        and observation.get("health_status") == "noData"
    )


def _clear_outage(row: Broadcast, now: datetime) -> None:
    if row.interruption_alerted_at or row.recovery_attempts or row.recovery_stopped_reason:
        row.ingest_restored_at = now
    row.feed_missing_since = None
    row.interruption_alerted_at = None
    row.recovery_attempts = 0
    row.recovery_retry_at = None
    row.recovery_stopped_reason = ""
    row.recovery_escalated_at = None


def _restart_committed(row: Broadcast, ref: str, now: datetime) -> None:
    """Reserve each attempt durably before any provider mutation."""
    row.recovery_attempts += 1
    row.recovery_retry_at = now + RETRY_DELAY
    row.save()
    model, pk, expected_attempt = type(row), row.pk, row.recovery_attempts
    expected_episode = row.feed_missing_since

    def restart():
        with transaction.atomic():
            current = model.objects.select_for_update().filter(pk=str(pk)).first()
            if (
                current is None
                or current.finish_requested_at
                or current.state not in {"live", "sent"}
                or current.feed_missing_since != expected_episode
                or current.recovery_attempts != expected_attempt
                or current.recovery_stopped_reason
                or (
                    isinstance(current, EventLivestream)
                    and current.mode != EventLivestream.Mode.AUTO
                )
                or provider_payload(current, ref) != provider_payload(row, ref)
            ):
                return
            try:
                # The broker revalidates the same binding, lifecycle, ingest and meeting.
                dapier.call("recover", provider_payload(current, ref))
            except dapier.DapierError as error:
                if not error.retryable:
                    reason = (
                        error.code if error.code == "restart_rejected" else "recovery_ineligible"
                    )
                    _escalate(current, ref, now, reason)
                    current.save()

    transaction.on_commit(restart)


def _handle_outage(row: Broadcast, ref: str, now: datetime, observation: dict[str, Any]) -> None:
    row.feed_missing_since = row.feed_missing_since or now
    if now - row.feed_missing_since < NO_INGEST_GRACE:
        return
    meeting = observation.get("meeting_status")
    if row.recovery_stopped_reason not in {"", "meeting_inactive"}:
        _escalate(row, ref, now, row.recovery_stopped_reason)
        return
    if meeting in {"waiting", "ended", "finished", "missing"}:
        _escalate(row, ref, now, "meeting_inactive")
        if row.recovery_escalated_at and not row.interruption_alerted_at:
            row.interruption_alerted_at = row.recovery_escalated_at
        return
    if (
        row.recovery_stopped_reason == "meeting_inactive"
        and meeting == "started"
        and now - row.feed_missing_since <= REJOIN_GRACE
    ):
        row.recovery_stopped_reason = ""
        row.recovery_escalated_at = None
    if row.recovery_stopped_reason:
        _escalate(row, ref, now, row.recovery_stopped_reason)
        return
    if row.interruption_alerted_at is None and _alert(row, ref, now, "interrupted"):
        row.interruption_alerted_at = now
    if meeting != "started" or (row.recovery_retry_at and now < row.recovery_retry_at):
        return
    if row.recovery_attempts >= MAX_RESTARTS:
        _escalate(row, ref, now, "retries_exhausted")
        return
    _restart_committed(row, ref, now)


def monitor(row: Broadcast, ref: str, now: datetime) -> None:
    """Observe the original live broadcast under its row lock."""
    if row.finish_requested_at:
        finish(row, ref, now)
        return
    try:
        observation = dapier.call("recovery-check", provider_payload(row, ref))
    except dapier.DapierError as error:
        if not error.retryable:
            row.feed_missing_since = row.feed_missing_since or now
            _escalate(row, ref, now, "recovery_ineligible")
            row.save()
        elif row.feed_missing_since and not (
            row.interruption_alerted_at or row.recovery_attempts or row.recovery_stopped_reason
        ):
            # A failed sample is not evidence that a new outage is sustained.
            row.feed_missing_since = None
            row.save()
        return
    state = observation.get("life_cycle_status")
    if state in {"complete", "revoked"}:
        row.feed_missing_since = row.feed_missing_since or now
        _escalate(row, ref, now, "broadcast_complete")
        if row.recovery_escalated_at is None:
            row.save()
            return
        _mark_finished(row, now, confirmed=state == "complete")
    elif state == "live" and _has_ingest(observation):
        if not row.feed_missing_since:
            return
        _clear_outage(row, now)
    elif state == "live" and _missing_ingest(observation):
        _handle_outage(row, ref, now, observation)
    else:
        return
    row.save()
