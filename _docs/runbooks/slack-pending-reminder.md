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

The command refuses a batch that no longer hashes to the approved digest: a
request that became eligible or ineligible since the dry run means a fresh dry
run and approval. Inside the run, each request is checked once more in its own
transaction under the Slack graph lock, immediately before its delivery is
recorded: still pending, a verified active account with an eligible identity,
no active or banned Slack membership, no vouch, and no submitted or verified
LinkedIn post. A request that fails that check is skipped.

An interruption can leave part of the batch recorded. Rerunning the same
approved snapshot returns existing delivery records without duplicating them.
The command reports recorded, already recorded and no longer eligible counts.
Each application has one immutable campaign key, which Relay also receives, so
a delivery retry replays the same message instead of a second one. The regular
package jobs handle delivery and Relay retries.

## Read the result back

The same command reports the campaign's recorded deliveries as counts per
state, with nothing per recipient. Run it from the exact release before the
batch to confirm the count is zero, and after it to record the outcome.

```bash
python manage.py slack_pending_reminder --readback
```

Record the release, template version, cutoff, aggregate counts and delivery
states. Investigate unknown acknowledgments through the existing mail delivery
audit and Relay reconciliation flow. Keep recipient addresses, vouch URLs and
invitation URLs out of logs and reports.
