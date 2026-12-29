# Review Slack applications with dtc

Install the current CLI from the website repository using the same distribution
path as the event CLI.

```sh
uv tool install --reinstall 'git+https://github.com/DataTalksClub/website#subdirectory=dtc_cli'
dtc --version
```

## Sign in once

Run device sign-in on the operator's machine. Approve the device in the
operator's own Studio session.

```sh
dtc login --url https://datatalks.club
dtc slack whoami
dtc slack recover whoami
dtc slack reconcile preview --limit 1
```

The account must be active staff with explicit `core.access_studio` and
`slack_access.review_applications`. Each API operation also checks its own
bearer scope.

| Commands | Bearer scope |
| --- | --- |
| `applications list`, `applications show` | `slack.applications.list` |
| `applications review` | `slack.applications.review` |
| `applications linkedin-verify`, `applications linkedin-correct` | `slack.applications.linkedin_review` |
| `applications linkedin-verify-batch` | `slack.applications.linkedin_verify_batch` |
| `applications approve-batch` | `slack.applications.approve_batch` |
| `recover preview`, `recover apply` | `slack.invite_recovery.preview`, `slack.invite_recovery.apply` |
| `reconcile preview`, `reconcile apply` | `slack.reconciliation.preview`, `slack.reconciliation.apply` |

If the combined scopes exceed the 64-scope credential limit, the same browser
approval issues a Slack credential alongside the ordinary credential. The CLI
saves both in its default private profile and uses the Slack credential
automatically. `dtc slack login` and `dtc slack recover login` remain available
for operators deliberately choosing standalone credentials. A newer
standalone sign-in takes precedence for its workflow. An explicit
`DTC_TOKEN` overrides saved credentials. A saved credential applies only to
its own origin. `dtc logout` removes the saved profiles.

Staff approval of a sponsored request requires the verified owner or an active,
verified staff account holding the explicit
`slack_access.approve_on_staff_grounds` permission. For a delegated approver,
ordinary device sign-in also adds `slack.applications.staff_approve`. Approve
from the operator's own session. For verified LinkedIn requests, use the
evidence flow described below.

Keep credentials, queue results and evidence in the authorized operator session.

## When a command answers permission_denied

`dtc login` and `dtc whoami` check only `/api/v1/admin/health`, which needs
`studio.home.read`. An event or course credential passes both and has no Slack
scope, so its first Slack command is refused. The command keeps the server's
answer as its first line, then names the credential it used, the scope the
command needed and the sign-in for that scope:

```text
Error: permission_denied: Permission is denied. [request_id=<request id>]
Used <profile> (default profile) at https://datatalks.club.
This command needs the credential scope slack.applications.list, and the account must hold slack_access.review_applications. The server does not say which of the two is missing.
To refresh your Slack access: dtc login --url https://datatalks.club
The CLI cannot grant access. If that sign-in is refused, the account is not allowed to review Slack applications: an owner must grant it that permission.
```

Run the sign-in the message names. When the device approval answers `approver
needs Slack review access`, the account is not a Slack reviewer: an owner must
give it that access. The CLI cannot grant it, and nothing is saved.

The server gives the same `permission_denied` for a credential without the
scope and for an account without the permission. A refused command is therefore
not retried with another profile, and a permission revoked after sign-in takes
effect on the next request.

The CLI connects directly to `https://datatalks.club` by default, including
during device sign-in.
Set `DTC_USE_ENV_PROXY=1` if your network requires an
environment-configured proxy. If the proxy itself speaks plain HTTP, use an
`http://` proxy URL even for HTTPS destinations. `DTC_FORCE_IPV4=1` forces
a direct IPv4 connection. For profiles targeting a retired host, set
`DTC_URL` to the intended origin or sign in again with `--url`.

With `DTC_USE_ENV_PROXY=1`, the CLI keeps that proxy configuration after
CloudFront errors. For proxy access, leave `DTC_FORCE_IPV4` unset and keep
`datatalks.club` out of `NO_PROXY` and `no_proxy`.

Domain refusals such as missing verified evidence display the reason from the
API.

## Read and review the queue

```sh
dtc slack applications list
dtc slack applications list --after <next_after>
dtc slack applications show <application-uuid>
```

The list prints summaries with the application UUID, DTC user ID, state,
sponsor membership UUID, approval source, applicant `email` and
`application_code`. Either lookup field is null when absent. `show` searches
all states by default and prints the identifiers and review details for the
exact UUID. Use `--state approved` to search just the approved queue.
Verify the target and evidence before acting.

For the daily review, read the pending queue with the same detail as `show`
for every application, including LinkedIn post and profile URLs, evidence
status and the sponsor membership UUID.

```sh
dtc slack applications list --state pending --with-evidence --limit 100
dtc slack applications list --state pending --with-evidence --limit 100 --after <next_after>
```

Pass each response's `next_after` into the next call. Stop when it is null.
Each page uses one request and one read unit from the management API budget.

For submitted LinkedIn evidence, [follow the same daily review checklist as
Studio](../../slack_access/README.md#linkedin-ownership-route-670). Set each flag only after
checking that item yourself.

```sh
dtc slack applications linkedin-verify <application-uuid> \
  --post-public --author-matches --identity-verified --template-and-code-match
dtc slack applications linkedin-correct <application-uuid> private
dtc slack applications show <application-uuid>
```

Correction reasons are `missing`, `private`, `mismatched` and `unverified`.
Use `unverified` when the post is public and matches but the author's profile
shows no LinkedIn identity verification, including when it only shows a
work-email verification. The applicant is told to complete LinkedIn identity
verification and submit again, or ask a member to vouch. Saving a correction
emails the applicant the reason and a link to resubmit on the same request.
See the [Slack moderator decisions runbook](slack-moderator-decisions.md).

```sh
dtc slack applications linkedin-correct <application-uuid> unverified
dtc slack applications show <application-uuid>
```

Reinstall the CLI from `main` after a reason is added; an older `dtc` does not
accept the new value.

```sh
dtc slack applications review <application-uuid> approve
dtc slack applications show <application-uuid> --state approved
dtc slack applications review <application-uuid> reject \
  --reason "We couldn't verify the original vouch for your renewal request."
```

`review` accepts `approve` or `reject`. The API guards the current state and
the evidence required for approval. Use `--state rejected` to read back a
rejection. A `joined` request is in the corresponding separate queue. If
retrying a decision after an uncertain response, read the current state and
reuse the same `--idempotency-key` you supplied for the first attempt.

### Verify and approve a batch

Reinstall the CLI and run `dtc login --url https://datatalks.club` again to get
both batch scopes. Save 1–100 reviewed application UUIDs, one per line, in
`reviewed-ids.txt`. Include only applications whose evidence passed all four
checks. Keep the files in the authorized operator session.

```sh
review_batch_id=$(date -u +%Y%m%dT%H%M%SZ)
dtc slack applications linkedin-verify-batch --ids-file reviewed-ids.txt \
  --post-public --author-matches --identity-verified --template-and-code-match \
  --idempotency-key "linkedin-verify-${review_batch_id}" > verified.json
```

Inspect `verified.json` before proceeding. Each outcome is in input order and
contains an `application_id` and either a `result` or an `error` with its code
and message. Both commands print every outcome and exit with status 1 if any
item fails. To approve the successful verifications:

```sh
jq -r '.results[] | select(.result.linkedin_status == "verified") | .application_id' verified.json \
  | dtc slack applications approve-batch --ids-file - \
      --idempotency-key "approve-${review_batch_id}" > approved.json
```

You can also repeat `--id UUID` for either command. Use a fresh idempotency key
for a new batch or a corrected subset. After an interrupted response, retry
with the same key and the same ordered UUIDs to recover completed outcomes and
continue processing. A full verify-and-approve pair costs 10 write units for
100 applications. The 30-unit budget permits up to three full pairs per minute
per principal when no other writes use that budget.

For a deployed test, use a controlled applicant, an existing authorized
reviewer credential, and a credential without review scope. Verify refusal,
the exact applicant's approved state, and independent queue readback. To check
access without reading the queue, run `dtc slack whoami`: it prints the
credential in use and whether it can list applications. Record only aggregate
outcomes and the CLI revision in shared evidence.
