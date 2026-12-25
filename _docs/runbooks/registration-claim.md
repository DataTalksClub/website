# Registration claim: "I registered with another email"

A course registration belongs to the address it was made with. The approval
wall and every coursework gate compare the registration's address with the
signed-in account's address. A learner who registered with address A and
signs in with an account whose address is B (GitHub, Google or Slack with
another address, or a second account) sees "Apply" or "Application pending
review" although A is approved, and cannot submit homework.

Six learners reported this between 16 November and 14 December 2026. Each
case was fixed by the owner moving the registration by hand. The claim is the
self-service replacement.

## What the learner does

1. Signs in with the account they want to use (address B).
2. Opens "Registered with a different email? Find your registration". The
   link is on the approval wall (`courses/_registration_approval.html`: the
   cohort page, the course page, homework and project pages) and under
   "Course registrations" in account settings. The form is
   `/courses/register/claim/`.
3. Enters address A. When a registration exists under A, a link goes to A
   (mail purpose `course-registration-claim`).
4. Opens the link in the browser where they are signed in as B, sees the
   registrations that will move, and presses "Move to this account".

Each registration under A then carries B's address and B's account, so every
page finds it. Course emails go to B from then on.

## Ownership rules (decision, 25 December 2026)

- Proof first. Approval is never carried to another account without a click
  on the link that was sent to A. Asking for the link changes nothing.
- The link is bound to the account that asked. Another account that opens it
  gets "This link is for another account". Signed out, it leads to sign-in.
  Opening the link only shows the confirm page; the move needs the button
  (a mail scanner that follows the link changes nothing).
- The link works once, for 24 hours.
- A registration keeps its own review status: approved stays approved,
  pending stays pending, rejected stays rejected. The claim never approves.
- All registrations under A move, not only the one the learner came for.
- B is already registered for the same campaign: B's row stays and A's row
  stays under A. Only when A's row is approved and B's is not, B's row takes
  the approval and the cohort it is for (the learner applied a second time
  and was waiting on that; the decision made for the first application
  stands). Nothing is deleted.
- A has an account of its own.
  - It holds no homework or project submission and is not staff (typically
    the password-less account the registration link created): the
    registrations move and that account is left as it is, empty. Accounts are
    not merged or deleted.
  - It holds a homework or project submission, or is a staff account:
    refused, nothing moves. The page tells the learner to sign in with A
    ("Forgot password" on the sign-in page sets a password for it). Joining
    two accounts that both hold coursework stays a manual, owner-approved
    operation.
- No address disclosure. The answer to "send me the link" is the same whether
  or not a registration exists under A, and no email is sent to an address
  with no registration.

## Rate limits

- One account: 3 requests an hour and 6 a day, whatever addresses it names
  (HTTP 429 with "Too many requests").
- One address: 3 claim emails a day, whoever asks. Further requests get the
  usual answer and send nothing.

The ledger is the `courses.RegistrationClaim` table: one row per request with
the asking account, the address, a SHA-256 of the link token, the outcome
(`requested`, `not_sent`, `completed`, `refused`) and the ids of the
registrations it moved.

## Audit

Every step writes a `core.AuditEvent` with the account as actor and
`target_label` `registration-claim:<id>`. No address is stored in an event.

| Action | Outcome | Changes |
| --- | --- | --- |
| `courses.registration_claim.requested` | succeeded | `link_sent` |
| `courses.registration_claim.completed` | succeeded | moved, approval-carried and already-registered registration ids; other account ids |
| `courses.registration_claim.refused` | denied | `reason`, other account ids |

## What a claim does not do

- It does not merge accounts, move submissions, enrollments or certificates,
  or change a sign-in method.
- It does not mark address A as a confirmed address and does not confirm an
  unconfirmed registration; a moved unconfirmed registration shows its
  "Resend confirmation" button in account settings.
- It does not add a second address to an account (`/accounts/email/` stays
  disabled).

## How many registrations may be affected

`registration_claim_report` prints aggregate counts only and writes nothing:
approved registrations whose address matches no account, and those whose
address matches only accounts with no sign-in method (no linked provider and
no password). Whether one person holds two addresses is not knowable, so
these are upper bounds, not a list of affected learners.

```bash
deploy/oneoff.sh run --name registration-claim-report --session SESSION_ID --follow -- \
  /app/.venv/bin/python manage.py registration_claim_report
```

## Support

A learner who still cannot reach a registration after a claim:

1. Find the claim rows for their account id in `courses.RegistrationClaim`
   and the matching audit events.
2. `refused`: the address has an account with coursework. Ask them to sign in
   with it, or take the account join to the owner.
3. `not_sent` with a registration that should exist: the address they typed
   is not the one on the registration (a typo, or a third address).
4. `requested` and never completed: the email was not opened in the browser
   where they are signed in, or it expired; they can ask again.

Code: `courses/services/registration_claim.py`,
`courses/views/registration_claim.py`,
`courses/tests/test_registration_claim.py`.
