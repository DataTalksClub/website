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
   only when `NEWSLETTER_RECONCILE_APPLY=1`; otherwise it reports counts.
   Each run is a `NewsletterReconcileRun` row (counts only).
3. **Ops alert** (`accounts.newsletter-sync-health` schedule, every 15 min;
   `accounts.services.newsletter_sync_health`). Mails the `ops-alert` purpose
   only to `OPS_ALERT_EMAIL` (default `dev@dtcdev.click`, the shared ops bot
   mailbox that also gets Relay's ops alerts; a person's operator address is
   refused) when a newsletter push job is failed or pending for over 30
   minutes, when the latest reconciliation left opted-in addresses older than
   24 hours off the list, or when no reconciliation finished in 26 hours.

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
