# Coolify website worker

Production runs the dedicated `website-production-worker` alongside the
rolling web applications. The Compose stack below is used for staging and
other Compose deployments. See
[`coolify-production-deployments.md`](coolify-production-deployments.md)
for the production release path.

Use the Docker Compose build pack with `/docker-compose.coolify.yaml`. Enable
Coolify's source-commit build variable so both services build and use the same
revision-tagged image. Coolify supplies `.env` to both services. Assign existing
website domains to `web` on port 8000 only. The readiness path is
`/health/ready`, without a trailing slash.

Compose starts web with `entrypoint.sh web-migrate`: it runs the new image's
`manage.py web_bootstrap --noinput`, which performs Django checks, runs the
database-role and catalog-ownership preflight, and applies migrations in one
process. Migrations receive a 120-second PostgreSQL statement timeout while
ordinary app connections retain their configured 30-second timeout. Preflight
and migration failures remain fatal (exit code 21); Relay schedule and
mail-template synchronization remain best effort and report failures to
stderr. Retry the named management command after Relay recovers.

Staging disables periodic Docker exec checks on both containers. Each Gunicorn
worker checks configuration, database availability and migrations before it
accepts traffic. Compose starts the job container after web starts. Its
`staging-worker` entrypoint resolves `web.<COOLIFY_RESOURCE_UUID>` on the
private Compose network. Coolify timestamps the containers independently.
The gate waits for a single web address and HTTP 200 on that container's
port 8000 at `/health/ready` with the exact source SHA and image digest. Only
then does it replace itself with the usual worker entrypoint. Invalid names or
release identities fail closed. After ten minutes without readiness it exits
and the restart policy retries. A running container alone does not prove that
jobs are executing. Check the external staging readiness and worker heartbeat
monitors on Hetzner, including after a redeploy.

The ordinary `web`
entrypoint stays available for controllers that run a separate migration task.
Run only one web service with this startup migration owner; scaling web requires
a separate serialized release task first. Review schema and data migrations
before deploying, including their compatibility with the previous worker.

The worker service selects `website.settings.worker`, which inherits production
database, security and Relay email settings but runs domain jobs through the
existing synchronous lease-fenced runner inside this dedicated process.
Gunicorn must keep production settings. The shared entrypoint preserves the
caller's settings, including development deployments.

`entrypoint.sh worker` executes `jobs_worker`, bootstrapping Django once for the
life of the container. The command calls `jobs_run_due` and `jobs_sweep` with
`limit=100` and `skip_checks=True`, then pauses ten seconds. It closes obsolete
database connections and updates `/tmp/jobs-worker.heartbeat` each tick. The
staging monitor reads this heartbeat externally. A missing file or one older
than 90 seconds signals a stalled worker. Command failures include redacted
traceback locations in structured logs and the loop continues to the next
poll.

Jobs run inline in that one loop, so a single long job delays the next
heartbeat touch. In production, `dtc-worker-state.socket` on contabo-c
serves the heartbeat on `10.100.0.4:18981`. It answers `ok` only while the
file is at most 90 seconds old and otherwise closes the connection, which
curl reports as rc=52. contabo-a's `content-website-worker` check polls it
every five minutes. On 21 December 2026 at 09:55 UTC a 98-second
`content_sync.ci.run` (dtc-content syncs take about 160 seconds at p50)
failed that check while the worker was healthy (intake 87c0ab49). The sync's
lock-heartbeat thread now also touches the worker heartbeat every 15 seconds
for up to ten minutes. A sync hung past that still lets the file go stale.
Before redeploying on this alert, read the worker logs for the gap between
`found=` lines and the slow job's `cb_jobs_jobintent` row. A fresh heartbeat
and an `ok` from contabo-a mean it was a long job, not a stall. A fresh
heartbeat does not prove the schedules fire: the loop touches it before it
queues the due schedule fires. A failure of that step, or of the launch
recovery before it, is stored as a dead job under `worker.schedule-dispatch`
or `worker.launch-recovery` and reported by the dead-work alert
(`_docs/runbooks/dead-work-alert.md`). The staging
worker has no public port or router, a 240 MiB memory
ceiling and a 0.50 CPU limit. Both services use the external `coolify`
network and the existing staging database.

This implements the per-application execution part of Option C for Compose
deployments. Relay remains
the mail transport. Production web's existing generic Relay wake-up and signed
ingress are migration residue; retiring that integration is separate work.
Do not enable generic Relay callbacks as part of activating the local worker.
The current package can execute work in the dedicated worker, but moving web
submission to a dispatch-only backend requires an upstream `community-base`
change and tests in both consuming projects.

Before draining, review aggregate handler/status counts and confirm handlers
are safe to replay. Let `jobs_run_due` claim and execute pending jobs normally;
never bulk-update statuses to succeeded. Check the same cohort's identities,
handler outcomes, attempts and lease release afterward. Q&A provisioning should
preserve its native sessions' lifecycle state; content invalidation currently
validates an intent without a network request.

Verify both command results, job progress, and a 30-minute soak: sample worker
memory below 250 MiB, confirm unchanged container identity/start time, zero
restart increase and no OOM, and check public homepage and readiness. A running
shell loop alone is insufficient because the entrypoint continues after
command errors. It has no HTTP listener, so do not attach the web healthcheck
to the worker.

Retain the previous image and application configuration on the host before
deployment. For rollback, stop the worker before restoring the previous web
release; preserve durable intent rows for reconciliation. No DNS/CDN changes
or secret deletion is needed.

The host schedule (`event_registrants.plan_host_reminders.every_minute`)
makes each `event_registrants.DefaultEventHost` a normal attendee of every
published upcoming event: it assigns `EventHost(role="host")`, gives the
host's verified account a confirmed seat (source `default-event-host`) with the
normal confirmation email, and then plans, claims and queues the attendee
reminders for the hosts' seats only, through the same
`event_registrants.send_reminder` jobs attendees use. A host who already holds
a seat keeps it. Provision each `DefaultEventHost` with the existing
`events.Host` and the account's verified work `account.EmailAddress`. Confirm
the worker has the schedule on its local allowlist when Relay schedule sync is
off. Check the host's `EventReminder` rows, send jobs and mail delivery states
using account IDs and job IDs only.
