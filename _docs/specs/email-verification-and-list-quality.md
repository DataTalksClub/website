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

## Principle: confirmation is mandatory (owner, 2026-12-06)

"I want to keep confirmation mandatory. I want to make sure we follow double
opt-in."

An address is **confirmed** only when the person clicked a confirmation link
we sent them: on the website, or on CMP after the 2026-10-24 backfill window.
There are no exceptions. Mailchimp never had double opt-in configured, so no
Mailchimp contact counts as confirmed. Everyone else confirms again. It
follows that:

- **Replies never confirm.** A "Got it" reply is a deliverability signal
  only. Replies are not processed.
- **Sign-in never confirms.** Being signed in, on any account, does not
  confirm the newsletter address. The §21 rule that a logged-in interaction
  upgrades a legacy contact is withdrawn.
- **Other link clicks never confirm.** Clicking an ordinary newsletter or
  course link is engagement, not a confirmation, even though the link is
  recipient-specific. The §21 newsletter-link upgrade is withdrawn too.
- **Social sign-in proves the account, not the email opt-in.** A
  provider-verified address (Google, GitHub and so on) proves ownership for
  the account. Account access, sign-in, Slack eligibility and course
  registration all work. It does not confirm the address for email: a social
  sign-in user gets no newsletter, course announcements or other bulk mail
  until they click our confirmation link. We send them the confirmation email
  right after sign-up (owner, 2026-12-06).
- **Clicking a button on the site never confirms.** The site's "Confirm
  email" button only sends the confirmation email. The address is confirmed
  when the person clicks the link in that email, never on the button click
  itself.
- **Assumed contacts stay assumed until they click.** Nothing silent moves
  them. The removal plan (#595) is how the ones who never confirm leave the
  list.

Two separate facts are tracked, and they are easy to mix up:

| Fact | Proved by | Used for |
| --- | --- | --- |
| Account address verified (allauth `EmailAddress.verified`) | our confirmation link, or a provider-verified social sign-in | sign-in, Slack, account features |
| Address confirmed (double opt-in) | our confirmation link only (website, or CMP after the backfill window) | the states below, the newsletter, the in-mail prompt |

### One first touch for events, courses and downloads (owner, 2026-12-09, intake 223bd9d8)

"Ask them to confirm their email and don't send them anything before we get
the confirmation. The first touch flow should be the same across all the
resources -- events, courses, downloadables."

The address-level state in `courses.services.email_verification` is the one
first-touch gate. A website event registration, a course registration and a
download form all ask it the same question (`claim`):

- **Unconfirmed address** (typed into a form, or a signed-in member's own,
  social sign-in included): the only email is the confirmation link. The
  seat, registration or download waits; the "you're registered" email,
  reminders, cohort welcome, newsletter activation and the file wait for the
  click.
- **Confirmed address**: continues as before -- one-click event seat, course
  registration confirmed at once. A form nobody proved on this post never
  turns its ticked newsletter box into consent.
- **Any of our confirmation links** (event, course, new-visitor, account,
  onboarding) confirms the address and everything still waiting on it, across
  events and courses (`confirm_address`), so one click is enough. A recorded
  newsletter decision is never changed by the click.

Since issue #670 a visitor's event, course, worksheet or newsletter signup
goes through the shared onboarding engine: the entrance questionnaire, then
one onboarding link (`onboarding-verify`), whose click confirms the address
(method `onboarding_link`) before the signup is made. Typing an address
proves nothing, so even an address confirmed earlier gets the link. A member
with saved questionnaire answers and a verified account address keeps the
one-click paths above. Links the older per-flow emails already sent (event
`verify`, the new-visitor course link, the download newsletter link) keep
working until they expire.

## The owner's rules

1. New sign-ups confirm their email. Email + password accounts already must
   (`ACCOUNT_EMAIL_VERIFICATION = "mandatory"`); course registration already
   has its own double opt-in (#472).
2. Accounts imported from the course platform (CMP) whose address CMP had
   confirmed by a real click are not asked again.
3. Older contacts (Mailchimp audience, pre-CMP imports) stay sendable as
   "assumed verified" for now, but we ask them to confirm: on the website when
   they are signed in, and in every email we send them.
4. After a passive period, people still unconfirmed get a few explicit
   requests. Those who never confirm and show no engagement are removed from
   the newsletter.
5. The verification email and the course registration confirmation lead
   with the confirm button, the only required step. Below it, an optional
   block asks people to move the email to Primary in Gmail and, if they like,
   to reply "Got it".

## States

State belongs to an address (the normalized email), not to a person.

| State | Meaning | Newsletter | Course announcements and other bulk mail | Transactional mail for their own actions | In-mail verify prompt |
| --- | --- | --- | --- | --- | --- |
| `confirmed` | The person clicked a confirmation link we sent (see below) | yes, if subscribed | yes, unless opted out | yes | no |
| `assumed` | Imported with consent but no confirmation we can point to | yes, if subscribed, until the sunset step | yes, until the sunset step | yes | yes |
| `unconfirmed` | A new account (password or social sign-in) or a registration whose confirmation link was not clicked yet | no | no | yes: confirmation email, password reset, registration mail | n/a (the confirmation email is the prompt) |
| `suppressed` | Hard bounce, complaint, unsubscribe, or removed by the sunset step | no | bounce/complaint: no. Newsletter unsubscribe only: yes. Sunset: no | bounce/complaint: no. Otherwise yes | no |

A social sign-in account starts `unconfirmed` like any new sign-up, even
though its account is verified. Its access, Slack eligibility and course
registration don't wait for confirmation. Only bulk mail does.

`suppressed` always carries a reason. Bounce and complaint are sticky and
apply to all mail (Relay already enforces this at send time). A sunset
removal covers every bulk audience (newsletter, course announcements, any
other marketing list) and is lifted when the person confirms later.

"Assumed" replaces "legacy" as the state name: it describes what we believe
about the address now, not where it came from. The source stays in the
evidence record.

### What counts as confirmation

- A click on one of our own confirmation links: allauth account
  confirmation, course registration confirmation, event registration
  confirmation, Relay newsletter double opt-in, or the new confirm page below.
- A CMP registration confirmed by a real click (the rule is below). A CMP
  allauth `EmailAddress` marked verified is not enough on its own: it may come
  from a social sign-in, which proves the account but is not an opt-in.

Mailchimp never had double opt-in configured (owner, 2026-12-06). Every
Mailchimp and older Relay contact is `assumed` and must confirm.

### CMP contacts (owner decision 2026-12-06)

Every CMP registration has `email_confirmation_confirmed_at` set, but most of
those stamps come from CMP's 2026-10-24 backfill, which marked every
registration made before address confirmation existed. Counts from the
2026-12-05 CMP export (read-only):

| `email_confirmation_confirmed_at` | Registrations | Distinct addresses | State |
| --- | --- | --- | --- |
| 2026-10-24 18:52 (the backfill run) | 37,969 | ~34,100 | `assumed`, asked to confirm |
| after 2026-10-24 19:10 (real clicks) | 7,057 | ~5,031 | `confirmed` |

Rule: a CMP registration counts as verification only when its confirmation
time is after the backfill window (2026-10-24 18:52–19:10). A backfill stamp
is not evidence. An address with both kinds of row is `confirmed`. An address
that has only backfill-stamped rows is `assumed` unless it was confirmed
another way above. This includes the whole 2026-08-25
bulk import (19,862 addresses; see
[email audience merge](../architecture/email-audience-merge.md)).

Not confirmation: a reply; a sign-in, including a provider-verified social
sign-in; a click on an ordinary newsletter or course link; a bare visit; an
open pixel (Apple Mail Privacy Protection fetches pixels for everyone); a
Mailchimp "subscribed" row on its own; a CMP backfill stamp.

### Transitions

- `unconfirmed -> confirmed`: confirmation click (existing flows).
- There is no silent transition. Sign-in, link clicks and replies leave an
  `assumed` address `assumed`. This withdraws the §21 silent upgrade.
- `assumed -> confirmed`, prompted: the person clicks the verify button in an
  in-mail prompt, on the site prompt, or in one of the explicit campaigns.
- `assumed -> suppressed (sunset)`: the sunset step below.
- `suppressed (sunset) -> confirmed`: the person confirms later through any
  flow, such as the newsletter form's double opt-in or a site sign-up. They
  are resubscribed.
- any -> `suppressed (bounce/complaint)`: Relay, at once. Never automatically
  reversed.

## Where the state lives

- **Relay is the send-time truth for every address**, including the ~157k
  newsletter-only contacts who have no site account. Today the merge import
  wrote `verified=true` on every subscribed row
  (`scripts/prod/import_email_audience_merge.py`), so Relay cannot tell
  `assumed` from `confirmed`. Phase 1 marks `assumed` contacts with a Relay tag
  `verify-assumed` in audience `dtc`, computed from the per-address evidence
  the merge already produces. `verified_at` keeps its meaning of "sendable", and `confirmed` is the
absence of the tag.
  Campaigns can already target or exclude tags (`include_tags` and
  `exclude_tags`). If tags prove awkward, a later Relay change can add a
  proper `verification_basis` field on the contact.
- **The site owns account addresses**: allauth `EmailAddress.verified` stays
  the truth for account ownership. It can't stand for confirmation, because a
  social sign-in sets it too. The site records each confirmation click as an
  append-only event (address, method such as `account_link`,
  `registration_link`, `confirm_page`, and time) and pushes it to Relay,
  which removes `verify-assumed`. One function answers "what state is this
  recipient in" for site-sent mail, from the Relay tag and those events.

### Course registration: confirm an address once (intake 196ce58e)

Owner, 2026-12-08: "if they register for several courses, we ask them to
confirm their email only once; after the email is confirmed we don't ask
again." Course registration keys verification on the normalized address,
recorded in `courses.EmailVerification` (one row per address; the row is
also the per-address lock):

- First contact with an unconfirmed address sends one confirmation request.
  Another registration for the same address within a day sends nothing and
  waits on that email (an explicit resend still sends one).
- A click on any of those links (or on the allauth account confirmation
  link) confirms the address and every registration and new-visitor sign-up
  still waiting on it, with the usual side effects: event seats, the ticked
  newsletter box, the contacts push, and "you're registered" for a sign-up.
- A confirmed address registers confirmed at once, with "you're registered"
  instead of a confirmation email. A signed-in member's ticked box counts as
  consent (the address was proven by an earlier click). An anonymous submit
  for a confirmed address is not consent: its box is dropped, an existing
  profile is only filled where blank, and nobody is signed in.
- Seeded from the evidence above: a registration confirmed after the CMP
  backfill window, not a Mailchimp/historical import (`mc-*`), and not
  confirmed in the same second it was created without a confirmation email
  (the old allauth-flag shortcut); plus completed new-visitor sign-ups.
  allauth `EmailAddress.verified` alone never counts.

## Prompt surfaces

### On the website (signed-in, address not confirmed)

This includes members who signed in with Google or GitHub. Their account is
verified, but their address is not confirmed for email until they click our
link. A new social sign-up also gets the confirmation email automatically
right after sign-up, so the site prompt is the reminder, not the first ask.

- The first row of the member-home "Getting started" checklist, above
  course, Slack and profile. It is not a page-level banner, so the page keeps
  its one primary CTA.
- A one-line notice on account settings.

Copy:

> **Confirm your email**
> Please take a few seconds to confirm your email address. We want to be sure
> our emails reach you.
> [Send confirmation email]

The button only **sends** the confirmation email. Nothing is confirmed by
the button click itself. The address becomes `confirmed` only when the person
clicks the link in that email, which opens the one-button confirm page.

After the click: "Check your inbox at {address} and click the button in the
email to confirm." with a rate-limited resend. The prompt stays until the
emailed link is clicked.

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
| Before week 0 | Tag `verify-assumed`; push recorded confirmation clicks to Relay so those addresses drop out of the tag | all |
| Weeks 0–8 | Passive: the in-mail prompt in every email and the site prompt | `assumed` |
| Week 8 | Campaign 1: "Please confirm you still want our emails" | `assumed` |
| Week 10 | Campaign 2: shorter reminder | `assumed`, not confirmed after campaign 1 |
| Week 12 | Campaign 3, final notice: "This is the last newsletter you'll get unless you confirm by {date}" | `assumed` |
| Week 14 | Sunset: remove `assumed` addresses with no click in the last 6 months (one round) | see removal criteria |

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
- it received all three explicit campaigns;
- it has no click in any of our emails in the last 6 months. Opens don't
  count, because Apple Mail and security scanners open mail automatically;
- it is not registered for a cohort that is running or starting within 60
  days. Those people get course mail anyway, and the registration
  confirmation is their chance to confirm.

This is one round at week 14 (owner, 2026-12-06), replacing the earlier
two-tier proposal.

### Scope of removal (owner, 2026-12-06)

Removal covers the newsletter **and** course announcements, plus any other
bulk or marketing audience. The owner: "if they haven't confirmed and didn't
click anything, course announcements may be affected too. Why bother sending
them stuff if they don't do anything; we'll be saving money."

Still delivered to a removed contact: transactional mail tied to an action
they take. A password reset works. A new registration they make later works
too, and its confirmation email is how they come back. People in a running or
upcoming cohort are exempt from removal, so their course mail is untouched.

### What "removed" means

- In Relay, for each bulk audience:
  - `dtc` (newsletter, client `dtc-newsletter`): the subscription becomes
    `unsubscribed` at audience scope with the reason `unconfirmed_sunset`.
  - `dtc-courses` (course announcements, client `dtc-courses`): the same,
    audience scope, reason `unconfirmed_sunset`.
  - any other bulk audience that exists at the time: the same.
  - plus a dated contact tag (`sunset-2027-03`, for example). The contact,
    its history, tags and evidence stay.
- Not a global unsubscribe. That would also block transactional mail, and it
  can't be told apart from the person's own choice. Step 11 must check that
  Relay's transactional path ignores audience subscriptions, so a password
  reset or a new registration confirmation still goes out.
- Course announcements the site sends itself (not as a Relay campaign) skip a
  sunset-removed address too. The sunset script must not write this into the
  member's own preference field (`User.email_course_updates`), because that
  field is the member's decision and would not come back on confirmation. The
  site's bulk course path reads the Relay suppression instead.
- Nothing is erased. Erasure follows the separate approved-scope SOP
  ("Delete Unsubscribed Contacts" in dataops-knowledge).
- On the site, `User.newsletter_subscribed` follows Relay's verdict through
  the existing Relay -> site opt-out path.
- A later confirmation resubscribes the address in every audience the sunset
  removed it from, and only those. That needs the Relay
  "resubscribe on the person's own confirmed request" capability that
  [email audience merge](../architecture/email-audience-merge.md) open
  decision 7 already asks for.
- The run is a dry run first. The owner approves the counts before apply, the
  way the audience merge was run.

## Metrics

Reported weekly as counts only, never addresses:

- Addresses by state and by source (Mailchimp, CMP click-confirmed, CMP
  backfill-only, site,
  Luma), and how many moved to `confirmed` that week, split by method
  (in-mail prompt, site prompt, campaign 1/2/3, registration).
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

The confirm button comes first and is the only required step (owner,
2026-12-06). Below it, an optional "Help your email land in Primary" block
asks for two things that are positive signals for Gmail: moving the email to
Primary and replying. We don't process replies and they confirm nothing, so
the copy says so. The reply phrase is "Got it": short, natural and easy to
type on a phone.

The sender address must still accept replies without bouncing, or the reply
signal backfires. Nobody needs to read them.

### Verification email (`account-verify-email`, and the request sent from the prompts)

Subject: Please confirm your email for DataTalks.Club

> Hi{ name},
>
> Please confirm your email address so our emails keep reaching you.
>
> [Confirm your email]
>
> The button opens a page with one more click. If you didn't ask for this,
> ignore this email and nothing changes.
>
> **Help your email land in Primary (optional)**
>
> 1. **Move this email to Primary** if it's in Promotions or Updates.
>    - Gmail on a computer: drag the email onto the Primary tab. When Gmail
>      asks whether to do this for future emails from us, click Yes.
>    - Gmail app: open the email, tap the three dots at the top right, tap
>      "Move to" and choose Primary.
> 2. **Reply "Got it"** if you like. It helps Gmail learn that you want our
>    emails. We don't read or process replies, and a reply doesn't confirm
>    your email: only the button does.
>
> — DataTalks.Club

For a new password sign-up, keep the existing sentence "Until you confirm,
you cannot sign in with your password" right below the button.

### Course registration confirmation (`course-registration-confirmation`)

Subject: Confirm your registration for {course_title}

> Hi {name},
>
> Thanks for registering for **{course_title}**. Please confirm to complete
> your registration:
>
> [Confirm your email]
>
> You need to click this button to complete your registration. The link
> expires after 7 days. If you didn't register, ignore this email.
>
> **Help your email land in Primary (optional)**
>
> We want every course update to reach you on time, not in spam or the
> Promotions tab. Two things help:
>
> 1. **Move this email to Primary** if it's in Promotions or Updates. In
>    Gmail on a computer, drag it onto the Primary tab and click Yes when
>    Gmail asks about future emails. In the Gmail app, tap the three dots,
>    then "Move to", then Primary.
> 2. **Reply "Got it"** if you like. It helps Gmail learn that you want our
>    emails. We don't read or process replies, and a reply doesn't confirm
>    anything: only the button does.
>
> {approval paragraph, start date, course link, suggested courses: unchanged}

The confirm button is a large, high-contrast button at the top, like
Mailchimp's "Yes, subscribe me", not a text link. It is the only button in
the email.

## Reconciliation with existing decisions

| # | Existing text | Conflict | Merged rule |
| --- | --- | --- | --- |
| 1 | §21 and spec 05: the legacy -> verified transition "does not send another email" | The new plan sends prompts and verification emails to assumed contacts | There is no silent upgrade any more (owner principle, 2026-12-06). Assumed contacts get the in-mail prompt and, from week 8, explicit campaigns, and become confirmed only by clicking. |
| 2 | §21: verification "is not a delivery prerequisite"; it supersedes wording that made legacy verification a prerequisite | The sunset step removes non-confirmers | Assumed stays sendable through week 12. After the final notice, never confirmed and no click in 6 months leads to removal from the newsletter and course announcements. Transactional mail for their own actions continues, and running or upcoming cohort members are exempt. |
| 3 | §21: non-optional verification mail has no unsubscribe | Campaigns 1–3 are bulk mail | The personal verification email has no optional unsubscribe. Campaigns 1–3 are newsletter-category bulk mail and carry unsubscribe and one-click headers. The in-mail prompt doesn't change the host message's unsubscribe rules. |
| 4 | §19, §21, spec 05: "Legacy/imported contacts bypass this sequence"; `slack_access` requires a verified address for everyone | Reads as if legacy contacts skip verification for Slack | Already superseded by [Slack invite approval](slack-invite-approval.md), which requires a verified address. "Bypass" now means only that an import never triggers verification or Slack emails by itself. Slack needs a verified account (a social sign-in is enough), not a newsletter confirmation. Code and spec agree. |
| 5 | §21: "an identifiable logged-in interaction" or a recipient-specific newsletter-link interaction upgrades legacy -> verified | Double opt-in needs a confirmation click | Withdrawn (owner, 2026-12-06). Sign-in, including a provider-verified social sign-in, and ordinary link clicks never confirm. A social sign-in still verifies the account for sign-in, Slack and registration, but gets no bulk mail until our link is clicked. It gets the confirmation email after sign-up. |
| 6 | Audience merge import writes `verified=true` for every subscribed row | Relay can't tell assumed from verified | Tag `verify-assumed` from the evidence. `verified_at` keeps meaning "sendable". |
| 7 | Owner rule 2 ("CMP-verified: don't ask again"), #472 "data migration preserves existing registrations/accounts as confirmed/verified where applicable" | CMP's confirmation stamp on every registration made before 2026-10-24 (37,969 rows, ~34,100 addresses, including the 2026-08-25 bulk import) is the backfill, not a click | Owner decision 2026-12-06: only confirmations after the backfill window count (7,057 rows, ~5,031 addresses → `confirmed`). Backfill-only addresses are `assumed`. |
| 8 | CMP learner import synthesizes `verified=True` `EmailAddress` rows for accounts with none (4 accounts at import time) | Verification without evidence | Kept for the reconciliation gate. The inventory reports them, and they get the prompt unless a confirmation click exists. |
| 9 | `MAIL_VERIFY_EMAIL_URL_BUILDER` and the footer slot in `email.html` | Both exist only for the transitional `ses_local` backend. Production sends through the `relay` backend, so wiring the builder alone changes nothing in production. | The verify link is resolved at send time in the worker for the Relay backend too (a community-base change), and Relay renders it for campaigns it sends itself. |
| 10 | `accounts/services/email_verification.py` docstring and #472 body say `ACCOUNT_EMAIL_VERIFICATION` is `"none"` | It is `"mandatory"` | Docs fix during implementation. |
| 11 | dataops-knowledge community lifecycle lists "Dormancy/reactivation policy" as a gap; "Delete Unsubscribed Contacts" allows erasure only for an approved scope | None | This plan supplies the dormancy policy. Removal is suppression, not erasure, so it matches the SOP. A matching SOP for running the sunset belongs in dataops-knowledge. |

## Implementation plan

Each step is a small issue on its own, done in order. Steps 1–4 have no
user-visible change.

1. **Inventory (counts only).** A `scripts/prod` report that classifies every
   site account address and every Relay `dtc` contact into
   `confirmed`/`assumed`/`unconfirmed`/`suppressed` by source, using the
   merge's evidence. Output under `~/prod`. It settles the real sizes before
   anything is sent.
2. **Assumed tag in Relay.** Extend the audience merge (import boundary, not
   runtime) to write `verify-assumed` on subscribed contacts that have only
   assumed evidence. Dry run, then apply with owner approval.
3. **Site -> Relay confirmation push.** Record each confirmation click
   (allauth `email_confirmed` from our link, registration confirmation,
   confirm page) as an append-only event, and queue the existing
   `newsletter_relay` durable job to drop `verify-assumed` in Relay. A
   provider-verified social sign-in is not pushed. A one-off backfill runs
   the same job only for addresses with click evidence: CMP clicks after the
   backfill window, and site confirmation clicks.
4. **Confirm page.** A tokenized, one-button confirm route that handles an
   account address (allauth) and a Relay-only contact (Relay
   `subscriptions/confirm`). Opaque scoped expiring tokens, GET is
   side-effect free, rate limited, no addresses in logs.
5. **Verify line in site-sent mail.** community-base: give the Relay mail
   backend the same send-time resolver hook `ses_local` has
   (`MAIL_VERIFY_EMAIL_URL_BUILDER`), resolved in the worker and never stored
   in delivery context. Website: the builder returns a confirm URL for
   `assumed`/unconfirmed recipients and `None` otherwise. Templates render the
   header line and footer link when present. Run both consuming projects'
   suites (this site and AI Shipping Labs).
6. **Verify block in Relay campaigns.** A Relay feature: for campaign
   recipients carrying `verify-assumed`, render the header and footer block
   with a per-recipient confirm URL. Filed on the Relay repo.
7. **Site prompt and social sign-up confirmation.** Member-home checklist
   row, account settings notice, and a "Send confirmation email" action with
   resend throttling. The action only sends the email; the emailed link
   confirms. A new social sign-up gets the confirmation email right after
   sign-up, whether or not they ticked the newsletter box. Today only a
   ticked box sends the `newsletter-confirm` email (see
   [email audience merge](../architecture/email-audience-merge.md)), so this
   step generalizes that flow and keeps one email, not two. Bulk course
   announcements the site sends skip `unconfirmed` addresses, as the
   newsletter already does.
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
    dry-runs counts for owner approval, then writes the Relay audience-scope
    unsubscribes in `dtc`, `dtc-courses` and any other bulk audience, with
    reason `unconfirmed_sunset` and a dated tag. It also makes the site's own
    bulk course-announcement path skip sunset-removed addresses, and checks
    that transactional mail is unaffected.
12. **Resubscribe on confirmation.** The Relay endpoint (audience merge open
    decision 7) and the site call, so a later confirmation brings a
    sunset-removed person back.

## Open questions for the owner

1. **Answered 2026-12-06: one removal rule.** Never confirmed and no click in
   the last 6 months (opens don't count), with the running/upcoming cohort
   exemption, removed in one round at week 14.
2. **Answered 2026-12-06: CMP backfill confirmations.** CMP addresses
   confirmed by a click after the 2026-10-24 backfill window (~5,031) are
   `confirmed`. Addresses with only backfill-stamped confirmations (~34,100)
   are `assumed` and asked to confirm. See "CMP contacts" above.
3. **Answered 2026-12-06: Mailchimp.** Mailchimp never had double opt-in
   configured; only CMP did, from 2026-10-24. No Mailchimp contact counts as
   confirmed. All Mailchimp and older Relay contacts are `assumed` and must
   confirm.
4. **Answered 2026-12-06: replies are not confirmation.** A "Got it" reply is
   a deliverability signal only. Replies are not processed.
5. **Answered 2026-12-06: the button comes first.** The confirm button is at
   the top and is the only required step. Moving to Primary and replying are
   an optional block below it.
6. **Week 0 date.** Still open. The scope part is answered (2026-12-06):
   removal covers the newsletter, course announcements and any other bulk
   audience. Transactional mail for their own actions continues.
