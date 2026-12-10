# Review Slack applications with dtc

Install the CLI from the website repository using the same distribution path
as the event CLI. The Slack commands first appeared in dtc 0.3.0.

```sh
uv tool install --reinstall 'git+https://github.com/DataTalksClub/website#subdirectory=dtc_cli'
dtc --version
```

Use an existing authorized reviewer credential at the intended site origin.
The API requires the reviewer's `slack_access.review_applications` permission
and checks the exact bearer scope for each operation:

| Commands | Bearer scope |
| --- | --- |
| `list`, `show` | `slack.applications.list` |
| `review` | `slack.applications.review` |
| `linkedin-verify`, `linkedin-correct` | `slack.applications.linkedin_review` |

Use the approved credential provider to supply `DTC_TOKEN` and set `DTC_URL`
to the intended site origin. If the existing credential also has
`studio.home.read`, you can pipe it into `dtc login --token-stdin --url <origin>`
using a separate profile. Both login and `dtc whoami` check that additional
scope through the health endpoint. The current CLI device approval flow issues
event and course scopes. Keep credentials, queue results and evidence in the
authorized operator session.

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
the exact applicant's approved state, and independent queue readback. Record
only aggregate outcomes and the CLI revision in shared evidence.
