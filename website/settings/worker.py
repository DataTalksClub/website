"""Production domain-job runner; selected only by the Coolify worker service."""

import os

from .production import *  # noqa: F403

# jobs_run_due calls the existing fenced runner in this dedicated process.
# Never use this settings module for Gunicorn: sync runs handlers inline.
# Slow attendee/launch mail runs on the package ThreadPoolExecutor
# (``community_base.jobs.operations.run_due``) alongside the serial
# deadline ticks: marking a handler parallel also defers its inline
# ``on_commit`` submit, so the 5-minute reminder planner stays a fast
# DB-only claim and the per-minute livestream reconcile never waits
# behind a Relay mail batch (intake 9bc3b086; parent 9bd73a78).
COMMUNITY_BASE = {
    **COMMUNITY_BASE,  # noqa: F405
    "JOBS_BACKEND": "sync",
    "JOBS_PARALLEL_HANDLERS": (
        "accounts.course_interest_contacts",
        "accounts.newsletter_consent_checked_contacts",
        "accounts.newsletter_consent_contacts",
        "accounts.newsletter_opt_out_contacts",
        "courses.certificates-issue",
        "courses.registration_contacts",
        "coursework.deadline_action",
        "coursework.deadline_reminder",
        "event_registrants.newsletter_contacts",
        "event_registrants.send_reminder",
        "event_registrants.registration_confirmed",
        "event_registrants.seat_verification",
        "event_registrants.stream_calendar_update",
        "events.dtc_launch_mail_batch",
        "cb_mail.deliver",
    ),
}

# Relay hosts the site's schedules only where the boot step syncs them
# (entrypoint.sh, RELAY_SYNC_SCHEDULES).  Where it does not (production,
# staging), the worker fires the allowlisted schedules itself
# (core.worker_schedules).  Other registered schedules stay off until the
# owner activates them.  The daily operator registration digest is on
# (intake f47af4b3: it replaces CMP's digest now that registrations happen
# here).  The Slack rate-counter purge runs here, off the request path
# (intake 7e1c92f6).  The GenMedia nightly approve/reject decisions run here
# (intake 682ebc8d: CMP's legacy cron no longer decides them).
RELAY_SYNC_SCHEDULES = os.getenv("RELAY_SYNC_SCHEDULES", "true").strip() != "false"
WORKER_LOCAL_SCHEDULES = tuple(
    name.strip()
    for name in os.getenv(
        "WORKER_LOCAL_SCHEDULES",
        (
            "accounts.monitor-google-link-conflicts,"
            "accounts.expire-erasure-downloads,"
            "accounts.newsletter-sync-health,"
            "content.social-images-regenerate,"
            "content.media-variants-pregenerate,"
            "courses.registration-digest,"
            "courses.genmedia-nightly-approval,"
            # The stats page no longer writes a missing statistics row on a
            # GET; this stores them every 10 minutes (intake 5dc7f3e2).
            "courses.homework-statistics-backfill,"
            # Pages no longer create a learner's invite code on a GET; this
            # gives one to every confirmed registrant without (intake 8885c3d4).
            "courses.invite-codes-backfill,"
            "courses.project-repo-status,"
            # Daily ops notice for live coursework past its deadline that the
            # dated automation does not cover (intake 6811516a).
            "courses.overdue-coursework-check,"
            # Re-runs the idempotent certificate issue and notice for settled
            # cohorts, so a dead deadline follow-up heals itself.
            "courses.certificates-reconcile,"
            # Hourly large-payload mail canary through the Relay path; a no-op
            # unless MAIL_CANARY_ENABLED (production).
            "core.mail-canary,"
            # Event livestream automation: T-60 prepare, host-gated start,
            # live check, then the one launch batch (intake 9571d53a).
            "events.livestream-reconcile,"
            # Isolated rehearsals share the same T-60 prepare without any
            # Event, mail or public listing (intake 442901e1).
            "events.livestream-rehearsal-reconcile,"
            # Independent stall signal for the per-minute reconcile above:
            # its own schedule, so a break in the reconcile schedule entry
            # cannot silence it (intake 9bd73a78).
            "events.livestream-stall-check,"
            # Pins a mail body published with the Relay CLI for new DTC
            # deliveries without a release (intake 3aed1d2b).
            "core.mail-template-versions,"
            "coursework.close_due_deadlines,"
            "courses.open_scheduled_coursework,"
            "coursework.queue_deadline_reminders,"
            "slack_access.rate-limit-purge,"
            # Unconfirmed onboarding intents past their resend window
            # (intake 3ce11420); a submit no longer purges them.
            "onboarding.purge-expired,"
            # Retry queued bans and reconcile confirmed Slack deactivations.
            "slack_access.join-enforcement-sync,"
            "event_registrants.plan_host_reminders.every_minute,"
            # Unconfirmed event seats past their 24-hour window stop holding a
            # place.  The site's bounded schedule, never the package's
            # ``events.expire_registration_verifications``: it leaves the seats
            # that were overdue before 24 Dec 2026 to the owner
            # (``event_registrants.verification_expiry``).
            "event_registrants.expire_verifications.every_15_minutes,"
            # Attendee reminders through the shared community-base planner
            # (intake 5e92fca7); host and attendee rows dedupe per seat,
            # version and interval, so a reminder is sent once.
            "event_registrants.plan_reminders.every_5_minutes"
        ),
    ).split(",")
    if name.strip()
)
