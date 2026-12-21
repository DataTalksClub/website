"""Poll latency-sensitive Relay jobs while the main worker runs maintenance."""

import logging
import threading
from time import monotonic

from community_base.jobs.models import JobIntent
from community_base.jobs.runner import run_intent
from django.db import DatabaseError, close_old_connections, connections
from django.utils import timezone

logger = logging.getLogger(__name__)
HANDOFF_POLL_SECONDS = 5
PRIMARY_SCAN_SECONDS = 60

# These are non-chunked Relay handlers. Keep the queue separate from scheduled
# maintenance so a media backfill cannot delay a registration email.
WORKER_HANDLERS = frozenset(
    {
        "accounts.course_interest_contacts",
        "accounts.newsletter_consent_checked_contacts",
        "accounts.newsletter_consent_contacts",
        "accounts.newsletter_confirm_mail",
        "accounts.newsletter_opt_out_contacts",
        "cb_mail.deliver",
        "courses.homework-submission-confirmation",
        "courses.registration_contacts",
        "courses.registration_created",
        "courses.registration_confirmation_send",
        "courses.registration_confirmed",
        "event_registrants.cohort_signup_events",
        "event_registrants.newsletter_contacts",
        "event_registrants.registration_confirmed",
        "event_registrants.seat_verification",
        "onboarding.send-followup",
    }
)

# Bulk Relay submissions: one request hands a whole cohort's score mails or
# deadline reminders to Relay and can take longer than Relay waits for a
# callback (30 seconds), so they never run inside the callback request. The
# callback is acknowledged as queued and the worker's main loop runs them
# (``jobs_run_due`` claims every due intent; ``website.settings.worker`` runs
# these on its thread pool). They stay out of the poller below: it is one
# serial thread, and a minute-long batch there would hold a registration mail.
WORKER_BULK_HANDLERS = frozenset(
    {
        "coursework.deadline_action",
        "coursework.deadline_reminder",
    }
)
# Every handler whose Relay callback is a receipt, not the place it runs.
WORKER_OWNED_HANDLERS = WORKER_HANDLERS | WORKER_BULK_HANDLERS


def run_ready_handoffs(stop: threading.Event, *, using: str = "replica") -> None:
    # Discovery may see a stale row. The runner must acquire the primary lease.
    ready = list(
        JobIntent.objects.using(using)
        .filter(
            handler__in=WORKER_HANDLERS,
            status__in=JobIntent.CLAIMABLE_STATUSES,
            available_at__lte=timezone.now(),
            lease_token__isnull=True,
        )
        .exclude(external_id="")
        .order_by("available_at", "created_at", "id")
        .values_list("pk", flat=True)[:50]
    )
    for intent_id in ready:
        if stop.is_set():
            return
        run_intent(intent_id, worker_id="relay-handoff")


def poll_handoffs(stop: threading.Event) -> None:
    in_error = False
    has_replica = "replica" in connections
    primary_scan_at = 0.0
    try:
        while not stop.is_set():
            now = monotonic()
            # Scan the writer periodically so acknowledged jobs still run if
            # the standby stops replaying or becomes unavailable.
            using = "replica" if has_replica and now < primary_scan_at else "default"
            if using == "default":
                primary_scan_at = now + PRIMARY_SCAN_SECONDS
            try:
                close_old_connections()
                run_ready_handoffs(stop, using=using)
            except DatabaseError as error:
                if using == "replica":
                    primary_scan_at = 0.0
                if not in_error:
                    logger.warning(
                        "relay_handoff_poll_failed",
                        extra={"exception_type": type(error).__name__},
                    )
                in_error = True
            else:
                in_error = False
            stop.wait(HANDOFF_POLL_SECONDS)
    finally:
        connections.close_all()
