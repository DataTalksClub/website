# Review Slack requests and confirm delivery

Review the Studio Slack queue daily. For LinkedIn applications, check the
public post, its author, LinkedIn identity verification and the request code.
For manual addition after an expired invitation, check the original vouch and
the current request. The [Slack CLI runbook](slack-application-cli.md) covers
review commands and permission scopes.

| Saved outcome | What the applicant receives |
| --- | --- |
| Approved | The existing account-bound invitation, valid for 24 hours and available on the Slack request page |
| LinkedIn correction | The reason and steps to fix and resubmit the same pending request |
| Declined | The reason entered for the applicant and a link to contact the community team from the request page |
| Joined Slack | Confirmation that the applicant already has access, with no new invitation |

Studio and the CLI recheck recorded Slack membership when approval is saved.
For an applicant already in Slack, approval saves **Joined Slack** and clears
any outstanding invitation. Verifying LinkedIn evidence alone leaves the
request pending. Opening a request never queues mail. Administrative queue
reconciliation is a separate operation and queues no mail.

When declining, enter a short reason you would share directly with the
applicant. The email includes it as entered. A blank reason uses the standard
eligibility message.

The applicant's verified address receives one delivery per saved outcome.
If a review returns an uncertain result, read back the current request and
reuse the original command's idempotency key. For delivery failures, inspect
the existing delivery in Studio before taking any action. Job retries retain
the original delivery key.

Use synthetic accounts and a test transport for routine verification. Follow
the [transactional send policy](transactional-send-policy.md) for controlled
provider checks. Keep recipient details and invitation tokens out of issues
and shared reports.
