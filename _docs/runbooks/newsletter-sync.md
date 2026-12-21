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

## `transactional_mail_dead` alert

The same health job also sends `transactional_mail_dead`
(`accounts.services.newsletter_sync_health.check_and_alert_transactional`).
It sends one alert for a burst and one recovery when the burst ends. Its counts
mean:

- `dead_deliveries`: `EmailDelivery` rows in state `dead` with reason
  `relay_http_error` or `relay_mail_rejected` in the last 60 minutes.
- `failed_jobs`: transactional or contact jobs that are not `succeeded` and whose
  `last_error` is a Relay or submit code in the last 60 minutes. Most of these
  are pending jobs whose `/api/tasks` submit failed, and they get resubmitted.
  A count here does not mean a job is dead.

Triage, read-only and ids only:

1. Find `durable_job_submit_failed` and `relay_request_failed` in the web and
   worker logs. `core.RelayRequestFailure` keeps the HTTP status and the edge
   body. Then check the current `status` of each `job_intent_id`.
2. Deliveries in state `ambiguous` (`relay_ack_unknown`) are not counted here.
   Their `cb_mail.deliver` job goes dead with `mail_delivery_ambiguous`, and the
   dead-work alert reports them. Compare them with Relay before you do anything:
   match `configured_client().messages_since(<window start>)` to
   `EmailDelivery.idempotency_key` by `client_reference`. That call is a GET and
   changes nothing. A row Relay lists as `sent` or `delivered` was sent, so do
   not resend it.
3. Resend only rows that Relay does not list, and only with the owner's
   approval. Use the community-base audited resend. Never re-run the dead job.
