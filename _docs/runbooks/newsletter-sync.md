# Newsletter sync to Relay (Weekly list)

The site pushes every confirmed newsletter consent to Relay audience `dtc`,
client `dtc-newsletter` (the Weekly list). Three parts keep it whole:

1. **Push on the event** (`courses.services.registration_contacts`,
   `event_registrants.newsletter_contacts`, `accounts.services.newsletter_relay`).
   A course or event registration with the newsletter box ticked and a
   confirmed address is consent and is pushed even when the linked account's
   own newsletter confirmation is still pending (owner rule t4284u,
   2026-12-07). An unconfirmed registration is pushed by its confirmation
   click. A later site opt-out by the same member outranks the box.
2. **Daily reconciliation** (`accounts.newsletter-reconcile` schedule, 04:30
   UTC; `accounts.services.newsletter_reconcile`). Compares every opted-in,
   confirmed address (course registrations, event registrations, accounts
   subscribed on the site) with Relay's full `dtc-newsletter` export and
   pushes each gap with tags `consent-site`, `consent-<source>`,
   `consent-date-<YYYY-MM-DD>` and `newsletter-reconcile-<run day>`. It pushes
   by default (owner go-ahead t4288u, 2026-12-07); `NEWSLETTER_RECONCILE_APPLY=0`
   makes it report counts only.
   Each run is a `NewsletterReconcileRun` row (counts only).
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

**Pacing and halting.** Relay calls in a reconcile run are paced (~1 call/s,
`NEWSLETTER_RECONCILE_CALL_INTERVAL`), retried with 2/4/8 s backoff on 5xx/timeout (a 429 cools down 20 s, 40 s, then 8 s)
or timeout, and the run halts (counts `halted=1`, rest `deferred`) on an
edge/Relay 403, a 429 that survives backoff, or 5 consecutive failed
candidates. The continuation job is delayed 15 min after a halt (30 s
otherwise; up to 80 parts). Pushed addresses are on the list by the next run,
so the list itself is the checkpoint. The first unpaced run (2026-12-08 04:30
UTC, >1,100 calls in ~3 min) drew an edge HTTP 403; do not add network or
CloudFront exceptions for it.

**Opt-outs are never overridden.** Before every push the site reads
`GET /api/contacts/preferences` as `dtc-newsletter` and skips the address on a
global unsubscribe, audience unsubscribe, client unsubscribe, hard bounce or
complaint. A Relay that does not report these flags is treated as unknown
(the job retries), never as "no opt-out".

## Commands (counts only, never addresses)

```bash
python manage.py newsletter_reconcile --report-only   # count gaps, push nothing
python manage.py newsletter_reconcile --apply         # push the gaps now
python manage.py newsletter_sync_health               # check and alert ops
python manage.py newsletter_sync_health --test-alert  # marked test alert to ops only
```

Run them on production in a one-off container (`deploy/oneoff.sh`), never
inside the web container.

## Undo a push

Every reconciliation push carries `newsletter-reconcile-<run day>`. On Relay:

```bash
python manage.py undo_subscriptions --audience dtc --client dtc-newsletter \
  --tag newsletter-reconcile-<day> --operator <you> --reason "<why>" --dry-run
# then --confirm
```

The undo deletes what the push created and writes an operator audit entry;
it never marks anyone unsubscribed (Relay `docs/runbooks/subscription-undo.md`).
