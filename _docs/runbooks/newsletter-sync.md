# Newsletter sync to Relay (Weekly list)

The Weekly list belongs to Relay audience `dtc`, client `dtc-newsletter`.

1. **Live consent.** The site pushes confirmed signup decisions through
   `courses.services.registration_contacts`, `event_registrants.newsletter_contacts`
   and `accounts.services.newsletter_relay`. A linked account needs a confirmed
   newsletter opt-in. Historical Mailchimp course imports establish enrollment
   history only, even when the source file says subscribed.
2. **Job health.** The worker runs `accounts.newsletter-sync-health` every
   15 minutes. A failed or pending push older than 30 minutes alerts the ops
   mailbox. Alerts contain counts only and repeat at most hourly.

There is no reconciliation job or command. Erasure in Relay can remove the
record of an opt-out. Never infer consent from a missing subscription.
`NewsletterReconcileRun` retains aggregate counts from past runs.

## Commands (counts only, never addresses)

```bash
uv run python manage.py newsletter_sync_health               # check and alert ops
uv run python manage.py newsletter_sync_health --test-alert  # marked test alert to ops only
```

Run them on production in a one-off container (`deploy/oneoff.sh`), never
inside the web container.

## Review earlier reconciliation pushes

Use the historical `newsletter-reconcile-<day>` tags to find candidates.
Check subsequent consent and suppressions before selecting subscription IDs
for Relay’s audited `undo_subscriptions` dry run. Preserve existing opt-outs
and contact history. A later confirmed signup may still carry an old tag.
