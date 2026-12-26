# Review Slack applications with dtc

Install the CLI from the website repository using the same distribution path
as the event CLI. The application reviewer sign-in requires dtc 0.6.0 or
later. Invite recovery has its own sign-in starting in 0.7.1.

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

The origin is `--url` on `login` and `whoami`, then `DTC_URL`, then the Slack
reviewer profile's origin, then the default profile's, then
`https://datatalks.club`. With `DTC_TOKEN`, origin selection skips the Slack
reviewer profile. A saved profile only supplies a credential for its own origin.
`dtc slack whoami` repeats the list-scope proof and prints which credential is
in use.

`dtc slack reconcile` uses `DTC_TOKEN` or the default profile. `dtc logout`
removes the default, Slack reviewer and Slack recovery profiles.

An existing authorized reviewer credential takes the same path without the
browser:

```sh
<approved credential provider> | dtc slack login --token-stdin --url https://datatalks.club
```

Keep credentials, queue results and evidence in the authorized operator session.

## Sign in for invite recovery

If the operator lacks access, a site owner must grant their active staff
account `core.access_studio` and `slack_access.review_applications`, directly
or through a group. The `site_admin` role includes both permissions.

On the operator's machine, run device login and approve the **DTC Slack
invite recovery** device in the browser while signed in to Studio as the
operator.

```sh
dtc slack recover login --url https://datatalks.club
```

The server issues the approving account a token with `studio.home.read`,
`slack.invite_recovery.preview`, and `slack.invite_recovery.apply`. The CLI
receives it and checks preview access before saving it in
`credentials-slack-recovery.json` beside the default profile. To import a
recovery token already issued to the operator, pipe it from secure storage
into the same login command with `--token-stdin`.

Unset `DTC_TOKEN` and run `dtc slack recover whoami`. The output should show
`profile_kind: recovery` and `preview_scope: ok`.

Recovery commands use `DTC_TOKEN` first, then the saved recovery profile and
then the default profile for the selected origin. With a saved recovery profile,
its origin takes precedence over the default profile unless you set `DTC_TOKEN`,
`DTC_URL` or pass `--url`. An existing recovery
credential managed through `DTC_PROFILE_PATH` still works. See the [operator
handoff](../../slack_access/README.md#operator-handoff-invite-recovery) for
destination rotation and per-applicant recovery.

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

For reconciliation, use a credential issued with
`slack.reconciliation.preview` and `slack.reconciliation.apply`.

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

For a deployed test, use a controlled applicant, an existing authorized
reviewer credential, and a credential without review scope. Verify refusal,
the exact applicant's approved state, and independent queue readback. To check
access without reading the queue, run `dtc slack whoami`: it prints the
credential in use and whether it can list applications. Record only aggregate
outcomes and the CLI revision in shared evidence.
