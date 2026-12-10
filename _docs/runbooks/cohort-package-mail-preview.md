# Previewing and test-sending cohort registration and enrollment mail

Intake 07d53653. Operators check the mail a cohort sends (for example the
DE Zoomcamp 2027 registration welcome) without enrolling or contacting a
learner.

## What a registrant receives

| Purpose | When it is sent | Template |
| --- | --- | --- |
| `course-registration-confirmation` | Registration through a campaign page; the learner must click the confirmation link | `email_templates/course-registration-confirmation.md` |
| `enrollment-confirmation` | A live learner enrollment is committed | `email_templates/enrollment-confirmation.md` |
| `course-registered` | Registration without a confirmation step | `email_templates/course-registered.md` |
| `course-registration-pending` | Application-style campaign waiting for review | `email_templates/course-registration-pending.md` |

The registration confirmation carries the confirmation link (expires after 7
days), the start date when the cohort has one, a link to the course page, an
optional verify-email paragraph and optional course suggestions. It does not
link a Slack workspace, FAQ, support channel, learner dashboard or certificate
requirement. Those live on the course page the email links to, so check them
there. Enrollment confirmation carries the cohort name and the course page
link only.

Live versus self-paced: the cohort `start_date` drives the "course starts on"
sentence; the self-paced variant is `course-registered-self-paced`.

## Preview (no send, no database writes)

Needs a management credential with the `compatibility.course_operations`
scope (DataOps `dtc-website.course-ops`, field `token`). Never print it.

```bash
curl -s -X POST https://datatalks.club/api/courses/de-zoomcamp-2027/package-mail/preview/ \
  -H "Authorization: Bearer ${COURSE_OPS_TOKEN}" -H "Content-Type: application/json" \
  -d '{"purpose": "course-registration-confirmation", "recipient_name": "Orin"}'
```

The response has `subject`, `plain_text`, `html` and the resolved `context`.
The confirmation link in the preview uses a token that is not valid. Omitting
`purpose` previews the registration confirmation. Nothing is created: no
`EmailDelivery`, user, registration, pending registration or enrollment.

## Test send (one approved address, once)

```bash
curl -s -X POST https://datatalks.club/api/courses/de-zoomcamp-2027/package-mail/test-send/ \
  -H "Authorization: Bearer ${COURSE_OPS_TOKEN}" -H "Content-Type: application/json" \
  -d '{"purpose": "course-registration-confirmation", "recipient": "orin@datatalks.club", "confirm": true, "recipient_name": "Orin"}'
```

Guards:

- `confirm` must be the JSON value `true`.
- `recipient` must be exactly one address from `OPERATOR_TEST_RECIPIENTS` in
  `course_management/package_mail_preview.py` (currently only
  `orin@datatalks.club`). Any other address returns `recipient_not_allowed`.
  Adding an address is a reviewed code change.
- The idempotency key is derived from cohort, purpose and recipient, so a
  repeated call returns the original delivery (HTTP 202, same `delivery_id`)
  and never sends a second email.
- The delivery has no linked user, and no learner, registration or enrollment
  row is created or changed. The cohort and its audience are untouched.

Check delivery state in Studio mail deliveries (`delivery_id` in the response).

## Verifying receipt

The test-send response is `pending`; confirm delivery in Relay, not from the
API response:

```bash
relay operator messages list --offset <total-100> --limit 100 --json   # newest rows; find email orin@datatalks.club
relay api GET /api/admin/clients/1/transactional/messages/<relay message id> --json
```

`delivered_at` and an `email_event` of type `delivered` mean the mailbox
provider accepted the message. Orin's inbox can be read through the connected
`orin@datatalks.club` Gmail account.

Verified 2026-12-09 on `de-zoomcamp-2027`: both purposes delivered to Orin, and
the campaign registration total was unchanged around the first send.
