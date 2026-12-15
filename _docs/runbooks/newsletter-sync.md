# Newsletter sync to Relay (Weekly list)

The Weekly list belongs to Relay audience `dtc`, client `dtc-newsletter`.

1. **Live consent.** The site pushes confirmed signup decisions through
   `courses.services.registration_contacts`, `event_registrants.newsletter_contacts`
   and `accounts.services.newsletter_relay`. A linked account needs a confirmed
   newsletter opt-in. Historical Mailchimp course imports establish enrollment
   history only, even when the source file says subscribed.
2. **Daily report.** At 04:30 UTC, `accounts.newsletter-reconcile` compares
   site consent with the Relay export. Each `NewsletterReconcileRun` stores
   aggregate counts. An erased contact can look identical to a failed signup
   because erasure also removes opt-outs. Never backfill these gaps from an old
   registration or account. Require a fresh confirmed signup. The former
   apply setting has no effect and the command rejects `--apply`.
3. **Ops alert** (`accounts.newsletter-sync-health` schedule, every 15 min;
   `accounts.services.newsletter_sync_health`). Mails the `ops-alert` purpose
   only to `OPS_ALERT_EMAIL` (default `dev@dtcdev.click`, the shared ops bot
   mailbox that also gets Relay's ops alerts; a person's operator address is
   refused) when a newsletter push job is failed or pending for over 30
   minutes, when the latest reconciliation left opted-in addresses older than
   24 hours off the list, or when no reconciliation finished in 26 hours.

**Where the schedules run.** Production and staging do not host the site's
schedules on Relay (`RELAY_SYNC_SCHEDULES=false`; the prod `dtc-website`
Relay client has no webhook origin). There the worker (`manage.py
jobs_worker`, `core.worker_schedules`) fires the schedules listed in
`WORKER_LOCAL_SCHEDULES` (default: the two above) once per fire time,
catching up a fire missed within 60 minutes. Other registered schedules stay
off until the owner activates them. The production worker is the Coolify
service `website-production-worker`, pinned to an image tag: the web
follower does not update it, so move its image to web's after a release that
changes job code.

**Pacing and halting.** The Relay edge (CloudFront WAF) answers a bare
HTTP 403 to any one IP above 300 requests per 5 minutes (Relay
`docs/admin-api.md`). The site's web and worker share that address with live
consent pushes and transactional mail, so a reconcile run takes at most a
third of it: one Relay call every 3 s (100 per window, the export included;
`NEWSLETTER_RECONCILE_CALL_INTERVAL` overrides), with at least 3.2 s between
preference batches for Relay's 20-batch-per-minute limit. Each run logs its
`relay_calls`. Transient errors use 2/4/8 s backoff. A 429 cools down for
20 s, 40 s, then 8 s, or longer if the batch response requires it via
`Retry-After`. The run halts (counts `halted=1`, rest `deferred`) on a 403, a
429 that cannot be retried within the run, an unavailable or invalid
preference batch. An edge 403/429 on the export marks the run failed
and halted. The next daily report starts from a fresh export. Old queued
continuations also run a single report.

**Opt-out checks.** The report reads `POST /api/contacts/preferences/batch`
in groups of up to 100. It excludes global, audience and client unsubscribes,
hard bounces, complaints and newsletter category opt-outs. Invalid addresses
are counted without sending them to Relay.

## Commands (counts only, never addresses)

```bash
python manage.py newsletter_reconcile --report-only   # count gaps, push nothing
python manage.py newsletter_sync_health               # check and alert ops
python manage.py newsletter_sync_health --test-alert  # marked test alert to ops only
```

Run them on production in a one-off container (`deploy/oneoff.sh`), never
inside the web container.

## Review earlier reconciliation pushes

Use the historical `newsletter-reconcile-<day>` tags to find candidates.
Check subsequent consent and suppressions before selecting subscription IDs
for Relay’s audited `undo_subscriptions` dry run. Preserve existing opt-outs
and contact history. A later confirmed signup may still carry an old tag.
