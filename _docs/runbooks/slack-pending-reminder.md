# Slack pending request follow-up

Issue #670 authorizes one transactional follow-up to existing applicants who
still need access evidence: a pending request whose account is verified and
which has neither a vouch nor a submitted LinkedIn post. It is not newsletter
enrollment and it does not recur. The Website publishes the
`slack-pending-reminder` template through the normal deploy, and nothing sends
it until an operator runs `manage.py slack_pending_reminder --enqueue` with the
batch the owner approved. Deploying the release sends nothing.

## Read the audience and review the copy

From the exact production release, use the [one-off
runner](coolify-production-deployments.md) with the Hub session label and run
the following command in its container. Use the same timestamp for the preview
and the approved batch, and choose it at or before the campaign snapshot.

```bash
python manage.py slack_pending_reminder --cutoff <ISO-8601-UTC-timestamp>
```

Without `--enqueue` the command is read-only. It prints the aggregate
eligibility count, an opaque batch digest, the copy checksum and the pinned
Relay version, and nothing about any applicant: no identifier, address or link.
A missing template version prevents enqueue.

The digest binds the audience to the cutoff, the template copy, the published
template version and the request-page link. Render the published version with
Relay's transactional template preview endpoint using synthetic context, review
both text and HTML, and have the owner approve that preview together with the
batch digest. The audience, the copy or the version changing afterwards
invalidates the approval.

## Explicit operator execution

In a separate one-off invocation, inject the digest from the owner's approval
into this process only. Leave it out of the service and deployment
environment. The production operator owns this action. Confirm that the site's
transactional delivery dry-run setting is off before enqueueing; while it is on,
the command stops and records nothing.

```bash
env SLACK_PENDING_REMINDER_OWNER_APPROVED_BATCH=<approved-batch-digest> \
  python manage.py slack_pending_reminder --cutoff <same-timestamp> --enqueue
```

The command submits the whole batch to Relay in one request,
`POST /api/transient-recipient-lists/transactional-send`, as the Relay client
contract requires (bots-management `docs/architecture/relay-client-contract.md`,
t3309u–t3310u). It never loops over recipients calling a send, and the site
keeps no delivery rows for the campaign: Relay owns delivery, suppression,
retries and status.

Before anything reaches Relay, under the Slack graph lock, the command refuses
the whole batch, and submits nothing, when any of these holds:

- the batch no longer hashes to the approved digest (a request that became
  eligible or ineligible since the dry run means a fresh dry run and approval);
- Relay's newest published version of `slack-pending-reminder` is not the
  approved one (the transient endpoint renders the latest published version and
  takes no version pin);
- any approved request, rechecked under row locks, is no longer pending with a
  verified active account, an eligible identity, no active or banned Slack
  membership, no vouch and no submitted or verified LinkedIn post;
- the site's transactional dry-run setting is on.

The request carries one Relay list and idempotency key bound to the approved
batch (`slack-pending-reminder-<first 32 hex of the digest>`); Relay expands it
per member (`application-<public id>`), so rerunning the same approved batch is
an idempotent replay, not a second message. Each member carries only the
account address; the shared context is the request-page link and the site name.
No category tag is sent, as for the site's other single transactional mail, and
Relay creates no marketing subscription: it only suppresses addresses that are
bounced, complained or globally unsubscribed, and reports them as skipped.

## Read the result back

The command prints Relay's acknowledgement as counts: batch key, members,
created, enqueued, skipped and idempotent replays, with nothing per recipient.
Every message is pinned to the approved template version (`template_version`
in the request); the command fails if Relay's receipt does not confirm it.

Later status comes from Relay, keyed by the batch, as aggregate counts only
(status counts, pending, skip reasons, template versions):

```bash
env SLACK_PENDING_REMINDER_OWNER_APPROVED_BATCH=<approved-batch-digest> \
  python manage.py slack_pending_reminder --readback
```

Record the release, template version, cutoff, digest and those counts. Keep
recipient addresses, vouch URLs and invitation URLs out of logs and reports.

## Withdraw the batch before delivery

```bash
env SLACK_PENDING_REMINDER_OWNER_APPROVED_BATCH=<approved-batch-digest> \
  python manage.py slack_pending_reminder --cancel
```

Relay withdraws every message of the batch it has not started sending (they
become skipped with reason `batch_cancelled` and are never handed to the
provider). Messages already sending or sent are reported as
`not_cancellable_count`. Repeating the cancel changes nothing.

## Relay support

The pin, the batch readback (`GET /api/transient-recipient-lists/batches/<key>`)
and the cancel (`POST .../batches/<key>/cancel`) need the Relay release that
adds transient batch controls. Against an older Relay, the submission is still
guarded by the newest-published-version check above, the receipt check fails
after Relay accepted the batch, and readback and cancel return an error.
