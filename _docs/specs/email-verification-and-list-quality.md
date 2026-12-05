# Email verification and list quality

Status: owner plan of 2026-12-06, written up for grooming. Tracking issue:
#594. It amends [open decisions §21](open-decisions.md#21-email-preference-subscription-and-onboarding-semantics-resolved-by-227)
(see the dated amendment there) and builds on #472 (course registration and
signup confirmation) and #227 (preferences and newsletter audience).

## Goal

A smaller list of people who receive, open and act on our email beats a large
list that providers learn to route to spam. Every address we mail should be
confirmed by its owner once. People we can't get to confirm, and who show no
sign of reading, leave the newsletter.

## The owner's rules

1. New sign-ups confirm their email. Email + password accounts already must
   (`ACCOUNT_EMAIL_VERIFICATION = "mandatory"`); course registration already
   has its own double opt-in (#472).
2. Accounts imported from the course platform (CMP) whose address CMP had
   confirmed are not asked again.
3. Older contacts (Mailchimp audience, pre-CMP imports) stay sendable as
   "assumed verified" for now, but we ask them to confirm: on the website when
   they are signed in, and in every email we send them.
4. After a passive period, people still unconfirmed get a few explicit
   requests. Those who never confirm and show no engagement are removed from
   the newsletter.
5. The verification email and the course registration confirmation ask for
   three things: reply with a short phrase, move the email to Primary in
   Gmail, click the confirm button.

## States

State belongs to an address (the normalized email), not to a person.

| State | Meaning | Newsletter | Course and transactional mail | In-mail verify prompt |
| --- | --- | --- | --- | --- |
| `verified` | The owner proved control of the mailbox (see evidence below) | yes, if subscribed | yes | no |
| `assumed` | Imported with consent but no confirmation we can point to | yes, if subscribed, until the sunset step | yes | yes |
| `unconfirmed` | A new sign-up or registration whose link was not clicked yet | no | only the confirmation mail itself | n/a (the mail is the prompt) |
| `suppressed` | Hard bounce, complaint, unsubscribe, or removed by the sunset step | no | bounce/complaint: no; sunset or newsletter unsubscribe: course mail continues | no |

`suppressed` always carries a reason. Bounce and complaint are sticky and
apply to all mail (Relay already enforces this at send time). A sunset
removal applies to the newsletter audience only and is lifted when the person
confirms later.

"Assumed" replaces "legacy" as the state name: it describes what we believe
about the address now, not where it came from. The source stays in the
evidence record.

### What counts as verification evidence

- A click-through on our own confirmation link: allauth account confirmation,
  course registration confirmation, event registration confirmation, Relay
  newsletter double opt-in, or the new confirm page below.
- Social sign-in where the provider marks that exact address verified (the
  rule `ConsolidatingSocialAccountAdapter` already applies).
- CMP: an allauth `EmailAddress` row CMP had marked verified, or a CMP
  registration confirmed by a real click. The rule for CMP registrations is
  below.
- A click on a recipient-specific tokenized link in any email we sent
  (newsletter or course). The link proves the mail reached that mailbox.

### CMP contacts (owner decision 2026-12-06)

Every CMP registration has `email_confirmation_confirmed_at` set, but most of
those stamps come from CMP's 2026-10-24 backfill, which marked every
registration made before address confirmation existed. Counts from the
2026-12-05 CMP export (read-only):

| `email_confirmation_confirmed_at` | Registrations | Distinct addresses | State |
| --- | --- | --- | --- |
| 2026-10-24 18:52 (the backfill run) | 37,969 | ~34,100 | `assumed`, asked to confirm |
| after 2026-10-24 19:10 (real clicks) | 7,057 | ~5,031 | `verified` |

Rule: a CMP registration counts as verification only when its confirmation
time is after the backfill window (2026-10-24 18:52–19:10). A backfill stamp
is not evidence. An address with both kinds of row is `verified`. An address
that has only backfill-stamped rows is `assumed` unless other evidence above
applies (a social sign-in, for example). This includes the whole 2026-08-25
bulk import (19,862 addresses; see
[email audience merge](../architecture/email-audience-merge.md)).

Not evidence: a bare anonymous visit; a signed-in session alone when the
account's address is itself unverified; an open pixel (Apple Mail Privacy
Protection fetches pixels for everyone); a Mailchimp "subscribed" row on its
own.

### Transitions

- `unconfirmed -> verified`: confirmation click (existing flows).
- `assumed -> verified`, silently: any evidence above. No email is sent for
  this. This is the §21 rule, kept, and tightened so a signed-in session
  counts only when the account holds that address as verified.
- `assumed -> verified`, prompted: the person clicks the verify button in an
  in-mail prompt, on the site prompt, or in one of the explicit campaigns.
- `assumed -> suppressed (sunset)`: the sunset step below.
- `suppressed (sunset) -> verified`: the person confirms later through any
  flow, such as the newsletter form's double opt-in or a site sign-up. They
  are resubscribed.
- any -> `suppressed (bounce/complaint)`: Relay, at once. Never automatically
  reversed.

## Where the state lives

- **Relay is the send-time truth for every address**, including the ~157k
  newsletter-only contacts who have no site account. Today the merge import
  wrote `verified=true` on every subscribed row
  (`scripts/prod/import_email_audience_merge.py`), so Relay cannot tell
  `assumed` from `verified`. Phase 1 marks `assumed` contacts with a Relay tag
  `verify-assumed` in audience `dtc`, computed from the per-address evidence
  the merge already produces. `verified_at` keeps its meaning of "sendable".
  Campaigns can already target or exclude tags (`include_tags` and
  `exclude_tags`). If tags prove awkward, a later Relay change can add a
  proper `verification_basis` field on the contact.
- **The site owns account addresses**: allauth `EmailAddress.verified` stays
  the truth for an account. A site confirmation pushes `verified` to Relay
  and removes `verify-assumed`. One function answers "what state is this
  recipient in" for site-sent mail: verified account address, else the Relay
  tag, else `unconfirmed`.
- No parallel verification model on the site. If metrics need the method of
  each confirmation (prompt, campaign, silent), record it as an append-only
  event row keyed by `EmailAddress`, not a second status field.

## Prompt surfaces

### On the website (signed-in, address not verified)

- The first row of the member-home "Getting started" checklist, above
  course, Slack and profile. It is not a page-level banner, so the page keeps
  its one primary CTA.
- A one-line notice on account settings and on the Slack application page,
  since Slack access already requires a verified address.

Copy:

> **Confirm your email**
> Please take a few seconds to confirm your email address. We want to be sure
> our emails reach you.
> [Send confirmation email]

After the click: "Check your inbox at {address}. The email has a Confirm
button." with a rate-limited resend.

### In every email to an `assumed` recipient

Course mail, newsletters and transactional mail all get it. The confirmation
emails themselves, password reset and security mail do not.

A line at the top of the body:

> Your email address isn't confirmed with us yet. We're asking everyone on
> our list to confirm once, so our emails keep reaching you and not your spam
> folder. It takes one click.
> [Confirm my email]

The same link again in the footer, replacing the current unused slot text in
`templates/community_base/mail/email.html`:

> Your email isn't confirmed yet. [Confirm it here.]

The link is recipient-specific, opaque, purpose-scoped and expiring. It never
contains the raw address. It opens a confirm page with one button, and the
POST from that button confirms the address. A GET alone changes nothing, so
link scanners can't confirm on someone's behalf. This is the same pattern as
the account confirmation page.

### The verification email

The site prompt and the campaigns both send it. It carries no optional
unsubscribe, because it is a personal, requested message. Its copy is under
"Deliverability copy" below.

## Schedule

Week 0 is the day the in-mail prompt goes live in both site mail and Relay
campaigns.

| When | What | Audience |
| --- | --- | --- |
| Before week 0 | Tag `verify-assumed`; push site-verified addresses to Relay so they drop out of the tag | all |
| Weeks 0–8 | Passive: the in-mail prompt in every email, the site prompt, silent upgrades | `assumed` |
| Week 8 | Campaign 1: "Please confirm you still want our emails" | `assumed` |
| Week 10 | Campaign 2: shorter reminder | `assumed`, not confirmed after campaign 1 |
| Week 12 | Campaign 3, final notice: "This is the last newsletter you'll get unless you confirm by {date}" | `assumed` |
| Week 14 | Sunset tier 1: remove `assumed` addresses with no open and no click in the last 6 months | as stated |
| Week 26 | Sunset tier 2: remove the rest of the `assumed` addresses that have no click, reply or site sign-in in the last 6 months, after one more final notice | as stated |

Campaign rules:

- Campaigns 1–3 are bulk mail to newsletter subscribers. They carry the
  normal unsubscribe link and one-click `List-Unsubscribe` header. An
  unsubscribe there counts as an answer, not a failure.
- Send to the cold segment in daily batches (start around 20k a day,
  most-recently-engaged first) and not on the same day as the weekly
  newsletter.
- Pause the sequence if a send has a complaint rate above 0.1% or a hard
  bounce rate above 2%, or if Google Postmaster Tools domain reputation
  drops below "High". Resume only after a look at the cause.

### Removal criteria

An address is removed by the sunset step only when all of these hold:

- its state is still `assumed` (never confirmed);
- it received all three explicit campaigns (or the tier 2 final notice);
- tier 1: no tracked open and no click in the last 6 months; tier 2: no
  click, no reply and no site sign-in in the last 6 months;
- it is not registered for a cohort that is running or starting within 60
  days. Those people get course mail anyway, and the registration
  confirmation verifies them.

The two tiers stay the proposal for now. On 2026-12-06 the owner was offered
a simpler single rule instead: remove an address that never confirmed and has
no click in the last 6 months (opens don't count), with the same cohort
exemption, in one sunset step after the final notice. That choice is pending
(open question 1).

### What "removed" means

- In Relay: the `dtc` newsletter subscription becomes `unsubscribed` with the
  reason `unconfirmed_sunset`, plus a dated tag (`sunset-2027-03`, for
  example). The contact, its history, tags and evidence stay.
- Nothing is erased. Erasure follows the separate approved-scope SOP
  ("Delete Unsubscribed Contacts" in dataops-knowledge).
- On the site, `User.newsletter_subscribed` follows Relay's verdict through
  the existing Relay -> site opt-out path. Course mail is unaffected.
- A later confirmation resubscribes the address. That needs the Relay
  "resubscribe on the person's own confirmed request" capability that
  [email audience merge](../architecture/email-audience-merge.md) open
  decision 7 already asks for.
- The run is a dry run first. The owner approves the counts before apply, the
  way the audience merge was run.

## Metrics

Reported weekly as counts only, never addresses:

- Addresses by state and by source (Mailchimp, CMP click-confirmed, CMP
  backfill-only, site,
  Luma), and how many moved to `verified` that week, split by method (silent,
  in-mail prompt, site prompt, campaign 1/2/3).
- For the newsletter: delivered, unique open rate, unique click rate (the
  main quality number, because opens are inflated), unsubscribes, complaint
  rate, hard bounce rate.
- Replies received to the verification and course confirmation emails.
- Google Postmaster Tools: domain and IP reputation, spam rate. Gmail's
  bulk-sender limit is 0.3%; our target is below 0.1%.
- After the sunset steps: list size before and after, and the click rate per
  delivered email before and after. Success looks like a smaller list with a
  higher click rate and a lower complaint rate.

## Deliverability copy

Replies, moving a message to Primary and adding the sender to contacts are
positive signals for Gmail and other mailbox providers. We ask for the first
two because they take seconds. The reply phrase is "Got it": short, natural,
and easy to type on a phone.

The sender address of these emails must accept replies, and someone must see
them (Relay inbound). An unanswered bounce on a reply would undo the point.

### Verification email (`account-verify-email`, and the request sent from the prompts)

Subject: Please confirm your email for DataTalks.Club

> Hi{ name},
>
> Please confirm your email address so our emails keep reaching you.
>
> We'd like to make sure DataTalks.Club emails land in your inbox, not in
> spam or Promotions. Three quick steps help with that:
>
> 1. **Reply to this email with "Got it".** A reply tells your email
>    provider you know us.
> 2. **Move this email to Primary** if it's in Promotions or Updates.
>    - Gmail on a computer: drag the email onto the Primary tab. When Gmail
>      asks whether to do this for future emails from us, click Yes.
>    - Gmail app: open the email, tap the three dots at the top right, tap
>      "Move to" and choose Primary.
> 3. **Click the button to confirm.**
>
> [Confirm my email]
>
> The button opens a page with one more click. If you didn't ask for this,
> ignore this email and nothing changes.
>
> — DataTalks.Club

For a new password sign-up, keep the existing sentence "Until you confirm,
you cannot sign in with your password" below the button.

### Course registration confirmation (`course-registration-confirmation`)

Subject: Confirm your registration for {course_title}

> Hi {name},
>
> Thanks for registering for **{course_title}**.
>
> We want every course update to reach you on time and not land in spam or
> the Promotions tab. To help us with that, please:
>
> 1. **Reply to this email with "Got it".**
> 2. **Move this email to Primary** if it's in Promotions or Updates. In
>    Gmail on a computer, drag it onto the Primary tab and click Yes when
>    Gmail asks about future emails. In the Gmail app, tap the three dots,
>    then "Move to", then Primary.
> 3. **Click the button to confirm your registration.**
>
> [Confirm my registration]
>
> You need to click this button to complete your registration. The link
> expires after 7 days. If you didn't register, ignore this email.
>
> {approval paragraph, start date, course link, suggested courses: unchanged}

The confirm button is a large, high-contrast button, like Mailchimp's
"Yes, subscribe me", not a text link. It is the only button above the fold.

## Reconciliation with existing decisions

| # | Existing text | Conflict | Merged rule |
| --- | --- | --- | --- |
| 1 | §21 and spec 05: the legacy -> verified transition "does not send another email" | The new plan sends prompts and verification emails to assumed contacts | The silent upgrade still sends nothing. Separately, assumed contacts get the in-mail prompt and, from week 8, explicit campaigns. |
| 2 | §21: verification "is not a delivery prerequisite"; it supersedes wording that made legacy verification a prerequisite | The sunset step removes non-confirmers | Assumed stays sendable through week 12. After the final notice, never confirming plus no engagement leads to newsletter removal. Course mail is unaffected. |
| 3 | §21: non-optional verification mail has no unsubscribe | Campaigns 1–3 are bulk mail | The personal verification email has no optional unsubscribe. Campaigns 1–3 are newsletter-category bulk mail and carry unsubscribe and one-click headers. The in-mail prompt doesn't change the host message's unsubscribe rules. |
| 4 | §19, §21, spec 05: "Legacy/imported contacts bypass this sequence"; `slack_access` requires a verified address for everyone | Reads as if legacy contacts skip verification for Slack | Already superseded by [Slack invite approval](slack-invite-approval.md), which requires a verified address. "Bypass" now means only that an import never triggers verification or Slack emails by itself. An assumed account sees the confirm prompt on the Slack page. Code and spec agree. |
| 5 | §21: "an identifiable logged-in interaction" upgrades legacy -> verified | A session on an account whose address is unverified proves nothing about the mailbox | Counts only when the signed-in account holds that exact address verified (provider-verified social sign-in or a completed confirmation). |
| 6 | Audience merge import writes `verified=true` for every subscribed row | Relay can't tell assumed from verified | Tag `verify-assumed` from the evidence. `verified_at` keeps meaning "sendable". |
| 7 | Owner rule 2 ("CMP-verified: don't ask again"), #472 "data migration preserves existing registrations/accounts as confirmed/verified where applicable" | CMP's confirmation stamp on every registration made before 2026-10-24 (37,969 rows, ~34,100 addresses, including the 2026-08-25 bulk import) is the backfill, not a click | Owner decision 2026-12-06: only confirmations after the backfill window count (7,057 rows, ~5,031 addresses → `verified`). Backfill-only addresses are `assumed`. |
| 8 | CMP learner import synthesizes `verified=True` `EmailAddress` rows for accounts with none (4 accounts at import time) | Verification without evidence | Kept for the reconciliation gate. The inventory reports them, and they get the prompt if Relay holds them as assumed. |
| 9 | `MAIL_VERIFY_EMAIL_URL_BUILDER` and the footer slot in `email.html` | Both exist only for the transitional `ses_local` backend. Production sends through the `relay` backend, so wiring the builder alone changes nothing in production. | The verify link is resolved at send time in the worker for the Relay backend too (a community-base change), and Relay renders it for campaigns it sends itself. |
| 10 | `accounts/services/email_verification.py` docstring and #472 body say `ACCOUNT_EMAIL_VERIFICATION` is `"none"` | It is `"mandatory"` | Docs fix during implementation. |
| 11 | dataops-knowledge community lifecycle lists "Dormancy/reactivation policy" as a gap; "Delete Unsubscribed Contacts" allows erasure only for an approved scope | None | This plan supplies the dormancy policy. Removal is suppression, not erasure, so it matches the SOP. A matching SOP for running the sunset belongs in dataops-knowledge. |

## Implementation plan

Each step is a small issue on its own, done in order. Steps 1–4 have no
user-visible change.

1. **Inventory (counts only).** A `scripts/prod` report that classifies every
   site account address and every Relay `dtc` contact into
   `verified`/`assumed`/`unconfirmed`/`suppressed` by source, using the
   merge's evidence. Output under `~/prod`. It settles the real sizes before
   anything is sent.
2. **Assumed tag in Relay.** Extend the audience merge (import boundary, not
   runtime) to write `verify-assumed` on subscribed contacts that have only
   assumed evidence. Dry run, then apply with owner approval.
3. **Site -> Relay verified push.** When an `EmailAddress` becomes verified
   (allauth `email_confirmed`, provider-verified social sign-in), queue the
   existing `newsletter_relay` durable job to mark the contact verified and
   drop the tag. A one-off backfill runs the same job for existing verified
   accounts.
4. **Confirm page.** A tokenized, one-button confirm route that handles an
   account address (allauth) and a Relay-only contact (Relay
   `subscriptions/confirm`). Opaque scoped expiring tokens, GET is
   side-effect free, rate limited, no addresses in logs.
5. **Verify line in site-sent mail.** community-base: give the Relay mail
   backend the same send-time resolver hook `ses_local` has
   (`MAIL_VERIFY_EMAIL_URL_BUILDER`), resolved in the worker and never stored
   in delivery context. Website: the builder returns a confirm URL for
   `assumed`/unverified recipients and `None` otherwise. Templates render the
   header line and footer link when present. Run both consuming projects'
   suites (this site and AI Shipping Labs).
6. **Verify block in Relay campaigns.** A Relay feature: for campaign
   recipients carrying `verify-assumed`, render the header and footer block
   with a per-recipient confirm URL. Filed on the Relay repo.
7. **Site prompt.** Member-home checklist row, account settings notice, Slack
   page notice, "Send confirmation email" action with resend throttling.
8. **Deliverability copy.** Update `account-verify-email.md` and
   `course-registration-confirmation.md`, add the prompt-triggered request
   template, publish new Relay template versions, and make sure the sender
   address accepts and surfaces replies.
9. **Metrics.** A weekly counts-only report: states, confirmations by method,
   campaign rates, Postmaster numbers. A Studio view later if useful.
10. **Explicit campaigns.** Three Relay campaigns with
    `include_tags: [verify-assumed]`, batched, with the pause thresholds
    above.
11. **Sunset.** A script that computes the removal set (criteria above),
    dry-runs counts for owner approval, then writes the Relay `dtc`
    unsubscribe with reason `unconfirmed_sunset` and a dated tag.
12. **Resubscribe on confirmation.** The Relay endpoint (audience merge open
    decision 7) and the site call, so a later confirmation brings a
    sunset-removed person back.

## Open questions for the owner

1. **Removal threshold.** 6 months without engagement, in two tiers: tier 1
   (week 14) removes people with no opens and no clicks; tier 2 (week 26)
   also removes people who only "open". Apple Mail opens are automatic, so an
   open alone doesn't show reading. Pending: the owner asked what the tiers
   mean, and was offered the single rule instead (never confirmed and no
   click in 6 months, opens don't count, cohort exemption). Keep the two
   tiers, or switch to the single rule?
2. **Answered 2026-12-06: CMP backfill confirmations.** CMP addresses
   confirmed by a click after the 2026-10-24 backfill window (~5,031) are
   `verified`. Addresses with only backfill-stamped confirmations (~34,100)
   are `assumed` and asked to confirm. See "CMP contacts" above.
3. **Mailchimp double opt-in.** Some Mailchimp subscribers clicked
   Mailchimp's own confirmation when they joined. Ask them again anyway
   (recommended: simpler, and the goal is a fresh, engaged list), or count a
   recorded Mailchimp confirmation as verified?
4. **Replies as evidence.** Should a reply with "Got it" from the address,
   passing SPF/DKIM alignment, also count as verification? Recommended later,
   once replies are flowing into Relay inbound.
5. **Order of the three steps.** Your order (reply, Primary, confirm) is
   used, with the button last. The button is the only required step. Keep
   that order, or put the button first and the reply and Primary steps under
   it?
6. **Week 0 date**, and whether the sunset applies to the newsletter only
   (recommended) or also to the course announcement audience.
