# Review Slack applications with dtc

Install the CLI from the website repository using the same distribution path
as the event CLI. The Slack commands first appeared in dtc 0.3.0, and
`dtc slack login` and `dtc slack whoami` in dtc 0.6.0.

```sh
uv tool install --reinstall 'git+https://github.com/DataTalksClub/website#subdirectory=dtc_cli'
dtc --version
```

## Sign in as a Slack reviewer

The API requires the reviewer's `slack_access.review_applications` permission
and checks the exact bearer scope for each operation:

| Commands | Bearer scope |
| --- | --- |
| `list`, `show` | `slack.applications.list` |
| `review` | `slack.applications.review` |
| `linkedin-verify`, `linkedin-correct` | `slack.applications.linkedin_review` |

```sh
dtc slack login --url https://datatalks.club
dtc slack whoami
```

`dtc slack login` runs the same browser device approval as `dtc login`, under
the device label `DTC Slack application reviewer`. The approving account must
be active staff with explicit Studio access (`core.access_studio`) and
`slack_access.review_applications`; the `site_admin` Studio role carries both.
For that device label the server issues a credential with only the four Slack
review scopes (`studio.home.read` and the three above), even when the account
also manages courses or events.

When the approval page answers `Only admins can approve a device login`, the
signed-in account is not allowed to approve: an owner must give it the two
permissions above. The page then offers no approve control, so cancel the
command (`Ctrl+C`) instead of waiting for the code to expire.

Before it saves anything, the CLI reads one row of the pending list with the
new credential. That proves the `slack.applications.list` scope; the row is
not printed. When that read is refused, nothing is saved and the command prints
the refusal described below.

The credential goes to its own profile, `credentials-slack-reviewer.json`
beside the default profile (beside the file `DTC_PROFILE_PATH` names). `dtc
slack login` never replaces the default profile, and the other commands keep
using it. A file already at that path which `dtc slack login` did not write is
left as it is. Each `dtc slack applications` command and `dtc slack whoami`
takes its credential from the first of these that fits the origin:

1. `DTC_TOKEN`, when it is set.
2. The Slack reviewer profile.
3. The default profile.

The origin is `--url` on `login` and `whoami`, then `DTC_URL`, then the default
profile's origin, then the Slack reviewer profile's, then
`https://datatalks.club`. A reviewer profile signed in to another origin is
never sent to this one; a refusal names it with the `DTC_URL` that selects it.
`dtc slack whoami` repeats the list-scope proof and prints which credential is
in use.

`dtc slack recover` and `dtc slack reconcile` are not reviewer commands: they
keep the credential of the other `dtc` commands (`DTC_TOKEN`, else the
`DTC_PROFILE_PATH` profile). `dtc logout` removes the default profile and the
Slack reviewer profile.

An existing authorized reviewer credential takes the same path without the
browser:

```sh
<approved credential provider> | dtc slack login --token-stdin --url https://datatalks.club
```

Keep credentials, queue results and evidence in the authorized operator
session.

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
To sign in as a Slack reviewer: dtc slack login --url https://datatalks.club
The CLI cannot grant access. If that sign-in is refused, the account is not allowed to review Slack applications: an owner must grant it that permission.
```

Run the sign-in the message names. When the device approval answers `approver
needs Slack review access`, the account is not a Slack reviewer: an owner must
give it that access. The CLI cannot grant it, and nothing is saved.

The server gives the same `permission_denied` for a credential without the
scope and for an account without the permission. A refused command is therefore
not retried with another profile, and a permission revoked after sign-in takes
effect on the next request.

A network failure or a CloudFront/WAF block is not an authorization decision.
The command says so and offers no sign-in; retry it. When a profile points at a
retired host, set `DTC_URL` to the right origin or sign in again with `--url`.

`dtc slack recover` and `dtc slack reconcile` use the default profile, and a
refusal names the sign-in for each:

- `recover` uses the separately approved recovery device: set `DTC_PROFILE_PATH`
  to a new file, run `dtc login --label "DTC Slack invite recovery"` and approve
  that device.
- `reconcile` has no device login. Use a credential issued with
  `slack.reconciliation.preview` and `slack.reconciliation.apply`.

Keep `DTC_PROFILE_PATH` on that file for those commands.

## Read and review the queue

```sh
dtc slack applications list
dtc slack applications list --after <next_after>
dtc slack applications show <application-uuid>
```

The list prints summaries with the application UUID, DTC user ID, state,
sponsor membership UUID and approval source. `show` looks for the exact UUID
in the selected state, paging as needed, and prints its private questionnaire
and LinkedIn evidence. Verify the target and evidence before acting.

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

For a deployed test, use a controlled applicant, an existing authorized
reviewer credential, and a credential without review scope. Verify refusal,
the exact applicant's approved state, and independent queue readback. To check
access without reading the queue, run `dtc slack whoami`: it prints the
credential in use and whether it can list applications. Record only aggregate
outcomes and the CLI revision in shared evidence.
