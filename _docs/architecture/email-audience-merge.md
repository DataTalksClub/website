# Email audience merge

The owner asked for the course platform's (CMP) emails and the emails in Relay
to become one newsletter audience, and for the result to answer "who is
subscribed now". Mailchimp, which sent the newsletter until Relay took over, is
the third source.
This page holds the rules. `scripts/prod/import_email_audience_merge.py` is
their only implementation, and `_docs/runbooks/data-ingest.md` §27 is how it is
run. Account identity itself is in
[`single-durable-account.md`](single-durable-account.md).

## Where each source keeps its mail state

| Source | Newsletter consent | Opt-outs | Course mail |
| --- | --- | --- | --- |
| **CMP** (`courses_courseregistration`) | `accepted_newsletter`, with the registration's `created_at` and campaign (course). The form field is `required=True` and `clean_accepted_newsletter` refuses an unticked box, so **every registration made through the form carries consent**. The box reads "I agree to be added to the DataTalks.Club newsletter and receive course updates". | The retired Datamailer contact events in `data_datamailercontactevent` (`subscription.unsubscribed`, `contact.hard_bounced`). | The three category opt-outs left CMP's account in migration 0010 and live in Relay's `category_preferences` (audience `dtc-courses`). |
| **Mailchimp** (list `97178021aa`) | The subscribed export, with `OPTIN_TIME` and `CONFIRM_TIME` (double opt-in). A Marketing API members dump (`<audience>_subscribed.csv`) has `timestamp_opt` instead. | The unsubscribed export (`UNSUB_TIME`, reason) and the cleaned export (`CLEAN_TIME`, i.e. bounced). The API dump has neither time, so the member's `last_changed` stands in for it. | none |
| **Relay** (org `datatalksclub`) | `subscriptions.status = subscribed` in audience `dtc`: client `dtc-newsletter` holds the imported Mailchimp list, the public double-opt-in list behind the website's newsletter form, and (since 2026-12-03) every newsletter decision the website pushes; client `dtc-website` holds the few course registrations the website synced before that. `pending` means the double opt-in was not confirmed. | `subscriptions.unsubscribed_at` per audience/client, and on the contact `global_unsubscribed_at`, `hard_bounced_at` and `complained_at`. | Audience `dtc-courses` (client `dtc-courses`), with `category_preferences`. |
| **Website** | `EventRegistration.newsletter_consent` (with version, source and `newsletter_consented_at`), and `CourseRegistration.accepted_newsletter` for registrations made on the site (`courses.services.registration_contacts` pushes those to Relay `dtc`/`dtc-newsletter`). The newsletter page posts straight to Relay's public list and stores nothing locally. | `User.newsletter_subscribed`, plus `newsletter_preference_changed_at` when the member decided it. | `User.email_submission_confirmations`, `email_deadline_reminders` and `email_course_updates` (`None` means allowed). |

### Inventory (2026-11-26, counts only)

- **CMP** export `rds-prod-20261126-153117`: 43,609 registrations for 37,609
  addresses.
  - 22,771 consented through the form with a confirmed address, 116 consented
    with an unconfirmed address, and 20,722 carry no box.
  - 20,701 of the no-box rows are the bulk import: the bulk registration API
    added on 2026-08-24 defaults `accepted_newsletter` to false, and they were
    written on 2026-08-25 for five 2026 campaigns (19,862 addresses). The other
    21 are 20 cross-sell copies of those rows (`source = xsell`, which copies
    the box from the registration it came from) and one row of a staff
    verification campaign; every one of their addresses has other evidence.
  - Every bulk-import row has `email_confirmed` set, by CMP's 2026-10-24
    backfill of the rows made before address confirmation existed, not by a
    confirmation click.
  - 27,190 CMP accounts, of which 16,875 have no registration.
  - Datamailer remnants: 23 unsubscribe events (13 addresses) and 49
    hard-bounce events (46 addresses). The 6,000 `relay240-loadtest` rows are a
    synthetic load test and are ignored.
- **Mailchimp**, two captures, both read in place under `~/prod/dtc-data`:
  - `mailchimp-export/` (UI export, latest change 2026-09-03): 130,854
    subscribed, 7,247 unsubscribed and 1,354 cleaned.
  - `mailchimp-export-2026-11-26/` (Marketing API members dump, taken
    2026-11-26, latest change that day): 131,228 subscribed, 11,627
    unsubscribed and 2,365 cleaned. It is the one the merge reads. It holds all
    but 3 of the September addresses, and both captures' unsubscribes start on
    2026-04-29, so September holds no opt-out the fresh one lacks. Since
    September, 4,000 subscribers unsubscribed and 854 were cleaned; of the
    addresses added since, 391 unsubscribed and 157 were cleaned; 11
    resubscribed.
- **Relay**: the first production export is
  `~/prod/dtc-data/relay-export-2026-12-03/` (operator CSV, one file per
  scope): `dtc`/`dtc-newsletter` 132,857 subscribed and 13,682 unsubscribed,
  `dtc`/`dtc-website` 3 subscribed, `dtc-courses` 40,093 subscribed and 7
  pending. It has no category preferences. Before it (2026-11-26), no
  production export existed on this machine.
  `rds-export/relay/*.db` is 0 bytes, and `~/relay-exports/` (2026-10-02) is
  the sandbox (two contacts). Either read-only export works: the SQL export
  specified in `~/prod/dtc-data/requests/relay-audience-export-2026-11-26.md`,
  or one `relay operator contacts csv-export --full` file per audience/client
  scope (Relay #163). The CLI export has the contact's suppressions as booleans
  without their times, which only affects the `consent_newer_than_latest_opt_out`
  count.
- **Website**, local dataset copy of 2026-11-26:
  - 30,251 accounts, and **all 30,251 have `newsletter_subscribed = true`**,
    because the field defaults to true and no import has written false.
  - None carries a decision stamp.
  - Two event registrations recorded a newsletter answer (one yes).
  - All three course category opt-outs are unset on every account. The Relay
    category preferences have never been imported.

## Rules

1. **Match key.** The address, trimmed and lower-cased; this is the same key
   as the account's `normalized_email` and Relay's `normalized_email`. The
   merge is per address, never per person: addresses are not joined across
   accounts.
2. **Consent evidence.** These count as consent, each kept with its source and
   timestamp:
   - a CMP registration with the box ticked and a confirmed address (consent
     time is the registration time; the course is recorded);
   - a CMP registration of the 2026-08-25 bulk import (no box, no cross-sell
     `source`, created that day) with a confirmed address. It is its own kind,
     `cmp_bulk_import`, tagged `consent-cmp-bulk-import` in Relay so it stays
     apart from form consent (decision 1). Its time is the import time, not
     the consent time, so it never counts as consent after an opt-out;
   - Mailchimp subscribed (confirm time);
   - a Relay `subscribed` subscription in audience `dtc`;
   - a website event-registration consent;
   - a member's own stamped "yes" on the website.
3. **Opt-outs always win.** Any of these, in any source, takes the address off
   the newsletter: an unsubscribe (Mailchimp, a Relay subscription in any
   audience, a Relay global unsubscribe, or a CMP Datamailer unsubscribe), a
   bounce (Mailchimp cleaned, Relay hard bounce, CMP hard bounce) or a
   complaint. The merge never resubscribes such an address. Consent given
   after the opt-out does not reverse it either; it is counted as
   `consent_newer_than_latest_opt_out` (open decision 2, resolved: the
   newsletter stays off, course mail continues under rule 5). Relay's own
   import also keeps existing opt-outs.
4. **No evidence, no newsletter.** These are not consent:
   - an account with no consent anywhere, including CMP accounts that never
     registered;
   - any other CMP registration without the box (a cross-sell copy, or a
     later row written through the API);
   - a consent given with an unconfirmed address;
   - a Relay `pending` (double opt-in not confirmed);
   - a subscription to the course audience `dtc-courses`.

   They are counted, never added.
5. **Course mail and newsletter are separate categories.** The newsletter is
   audience `dtc`. Course and transactional mail stays governed by the three
   category fields and Relay's `dtc-courses` preferences. A course-category
   opt-out is recorded but does not unsubscribe from the newsletter, and the
   merge never touches transactional mail. An unsubscribe from a whole Relay
   audience (including `dtc-courses`) does count as an opt-out under rule 3.
6. **The website's "no" is not an unsubscribe.** A stamped
   `newsletter_subscribed = false` cannot tell an account-page opt-out from an
   event registration whose box was left unticked. It is recorded as
   `site_declined`: the account keeps it, and an address that is subscribed
   elsewhere is counted as `site_declined_but_subscribed_elsewhere` for the
   owner to decide.
7. **Absorbed duplicates.** Per `single-durable-account.md`, mail consent is
   never merged across accounts. An absorbed or quarantined account is never
   written, and the survivor gets the verdict for its own address. Several CMP
   registrations for one address collapse into one key, and the evidence keeps
   each one.
8. **No accounts are created.** An address with consent but no website account
   (Mailchimp- or Relay-only) stays a newsletter-only contact in Relay.
9. **Writes.**
   - Relay gets `relay-import-dtc.csv` for `import_audience_csv --organization
     datatalksclub --audience dtc --client dtc-newsletter`. Subscribed rows
     carry `consent-<source>` tags. Opted-out rows are `unsubscribed`, with
     `hard_bounced`/`complained` where they apply.
   - The website gets `User.newsletter_subscribed` set to the verdict through
     `bulk_update`, so `newsletter_preference_changed_at` is not stamped. A
     stamped member decision is kept unless rule 3 applies.
   - The per-address evidence (`evidence.jsonl`) stays in the run directory
     under `~/prod/dtc-data/email-audience/`, next to the counts-only
     `report.json`. It is never put in the repository or the database.

## Ownership after cutover, and sync direction

- **Relay owns send-time truth**: who is subscribed to the newsletter, every
  unsubscribe, bounce and complaint, and the per-category preferences. Its
  unsubscribe links and SES events write there first.
- **The website DB owns** accounts, and the consent *events* captured on the
  site: event registration consent with its notice version, course
  registration consent, and the signup onboarding consent being built now.
  It also owns the member's own account-page decision.
- **Direction: site → Relay, immediately, for consent and for the member's own
  opt-out.** See "Site → Relay pushes" below for exactly what is pushed.
- **Relay → site only for opt-outs.** The site does not keep a second copy of
  subscription state. Where it shows the state, it should ask Relay
  (`contact_status`). Until then, `User.newsletter_subscribed` is the value
  this merge wrote, and the account page's own changes.
- **Mailchimp** stops being a source once its sending is retired. One final
  full export (subscribed, unsubscribed and cleaned) is merged before that,
  per Relay's `docs/mailchimp-migration.md`.

## Signup onboarding consent (website, 2026-11-26)

The post-signup profile step (`/accounts/welcome/?onboarding=1`) says that
signing up means emails about the course and the community (the weekly
newsletter) and shows a pre-ticked box. Account states
(`accounts.services.newsletter_consent.newsletter_state`):

| State | Stored as | Meaning |
| --- | --- | --- |
| off | `newsletter_subscribed = false`, no `newsletter_confirmation_sent_at` | No consent (the default for every new account), unticked at signup, or unsubscribed on the account page |
| pending | `newsletter_subscribed = false`, `newsletter_confirmation_sent_at` set | A social signup left the box ticked; the `newsletter-confirm` email went out and its link was not clicked yet. **Not consent** (rule 4) |
| active | `newsletter_subscribed = true`, with `newsletter_consent_version`, `newsletter_consent_source = signup onboarding` (or `account settings`) and `newsletter_consented_at` = the confirmation time | Confirmed: the emailed link was clicked, or, for an email + password signup, its account verification link (which comes before onboarding) |

The account page shows the state, unsubscribes at once, and sends turning it
back on through the same confirmation. Only the *active* state is pushed to
Relay, and an account-page "off" is pushed as an unsubscribe; see below.

## Site → Relay pushes (website, 2026-12-01)

Every push goes to audience `dtc` as client `dtc-newsletter`, the client the
newsletter is sent from, through the shared `accounts.services.newsletter_relay`
(course registrations' newsletter consent too, via
`courses.services.registration_contacts`). Relay keys are per client, so these
pushes use that client's own key, `RELAY_NEWSLETTER_API_KEY`, not the site's
`dtc-website` key (`COMMUNITY_BASE["RELAY_API_KEY"]`). Without it a push fails,
alerts and retries (30 attempts, about 20 hours); it never falls back to
`dtc-website`. Course mail is unchanged: it is sent to its own recipient lists,
and its preferences stay in `dtc-courses`. Each one is queued from
`transaction.on_commit` as a durable job (a rolled-back decision is never
pushed), keyed so a replay of the same decision is a no-op, and retried with
backoff on failure. A failure is logged and alerted as
`newsletter_contacts_failed` with the user id or event registration id, never
the address. Every job re-reads the current state before calling Relay, so a
late or retried job never undoes a newer decision.

| Site decision | When it is pushed | Relay call |
| --- | --- | --- |
| Course registration with the box ticked | at once (existing) | `POST /api/contacts`, `subscribed`, verified, tags `course-…` |
| Event registration with the box ticked | once the seat is confirmed: at once for a signed-in member, after the emailed link for the email form | `POST /api/contacts`, `subscribed`, verified, tags `consent-site`, `consent-event-registration` |
| Signup onboarding / account page "on" | when it becomes *active*: at once for a verified email + password account, after the `newsletter-confirm` click for everyone else | `POST /api/contacts`, `subscribed`, verified, tags `consent-site`, `consent-signup-onboarding` or `consent-account-settings` |
| Account page "off" | at once | `POST /api/subscriptions/unsubscribe`, `scope: audience`, reason `account_settings` |

Never pushed: a pending consent (rule 4), an unticked onboarding box, an event
registration without consent or a subscriber not asked (rule 6: none of these
is an unsubscribe), and anything an import writes.

What Relay does with them (checked against Relay `mailing/services/api.py` and
`campaigns.py`, 2026-12-01):

- The upsert sets the `dtc`/`dtc-newsletter` client subscription to `subscribed`.
  It does not itself refuse an opted-out address, but it never clears an
  audience-wide unsubscribe, a global unsubscribe, a bounce or a complaint, and
  a campaign skips any of those at send time. That is what keeps rule 3 at
  runtime.
- The audience-scope unsubscribe is the only scope that stops newsletter
  campaigns sent from any client. A key writes only its own client's
  subscription, which is why the site holds a `dtc-newsletter` key.
- Relay has no endpoint that lifts an audience-wide unsubscribe. A member who
  turns the newsletter off on the account page and later turns it back on (and
  confirms) is shown as subscribed on the site but stays unsubscribed in Relay
  until an operator clears it there (see open decision 7).
- A campaign sends only to contacts whose subscription *for the campaign's own
  client* is `subscribed`. The newsletter is sent as `dtc-newsletter`, so site
  consent now lands on that send directly (decision 8).

## Open decisions for the owner

1. **Resolved 2026-12-01: the bulk-imported CMP registrations are consent.**
   20,701 registrations (19,862 addresses, 11,796 of them with no other
   evidence) were bulk-imported through CMP's bulk registration API on
   2026-08-25 for five 2026 campaigns, with `accepted_newsletter = false` by
   the API's default. The owner's ruling: "they did it previously it was
   probably an export from airtable", i.e. these people gave newsletter
   consent on the earlier Airtable registration forms, and the bulk API
   simply did not record it. We hold no copy of the original Airtable form,
   so the evidence is the owner's statement plus the registration (import)
   time. They count under rule 2 as `cmp_bulk_import`; the unconfirmed-address
   rule applies to them (none is affected), and an opt-out still wins under
   rule 3. The 2026-12-01 dry run adds 11,796 addresses and keeps 836 bulk
   addresses out because of an opt-out (801 of them with no other consent).
2. **Resolved 2026-12-01: an opt-out keeps winning for the newsletter.**
   88 addresses (2026-11-27 dry run) registered for a course, ticking the
   box, after unsubscribing from Mailchimp (85) or bouncing there (3). The
   owner's ruling: "if they unsubscribed from newsletter but signed for the
   course, they keep receiving the course updates (communication directly to
   the course participants) but don't receive the newsletter". Rule 3 stands
   for the newsletter; their course mail follows rule 5 and is not blocked by
   the newsletter opt-out. A bounced address stays suppressed by Relay for
   all mail until it is fixed.
3. **Resolved 2026-11-26: `User.newsletter_subscribed` defaults to false**
   (`accounts` migration 0012). A new account is not subscribed until it
   confirms; see "Signup onboarding consent" below.
4. **Resolved 2026-12-01: site consent is pushed to Relay.** Owner: "do what
   is necessary". Event registration consent (once confirmed), signup and
   account-page consent (once active) and the account-page opt-out are pushed
   to `dtc` as described in "Site → Relay pushes".
5. **Course category opt-outs.** Import Relay's `dtc-courses` category
   preferences onto the three account fields (`import_mail_category_optouts`
   needs a JSON export) before the site sends course mail itself.
6. **Unconfirmed addresses (116 registrations).** They are kept out until the
   address is confirmed.
7. **Turning the newsletter back on after an account-page opt-out.** Relay has
   no API to lift an audience-wide unsubscribe, so such a member stays off in
   Relay. Either Relay gets a "resubscribe on the member's own confirmed
   request" endpoint, or an operator clears it by hand when asked.
8. **Resolved 2026-12-03: the newsletter is one list, `dtc` /
   `dtc-newsletter`.** Owner: "steps are fine - go for it". The site now
   pushes every newsletter decision (event, signup and account-page consent,
   the account-page opt-out, and course registration consent) as
   `dtc-newsletter`, with a key of its own (`RELAY_NEWSLETTER_API_KEY`, minted
   for that client only and set on the production web and worker in Coolify;
   no existing key was rotated). Yeses already on `dtc-website` move over
   through the merge, whose Relay import targets `dtc-newsletter` and counts
   any `subscribed` subscription in `dtc` as consent, with the CMP and site
   consent; no separate migration. The Relay export of 2026-12-03 had 3
   addresses subscribed on `dtc-website`, 1 of them missing from
   `dtc-newsletter`. Dry run `run-20261203-dryrun-1` (first one with a Relay
   export, against the 2026-12-02 production site snapshot): 173,904
   addresses, 157,252 subscribed, 11,643 unsubscribed somewhere, 2,671
   bounced or complained, 2,338 without consent evidence; the Relay import
   has 171,566 rows, and the site would set 7,541 accounts to not subscribed
   and 0 to subscribed.

   **Applied 2026-12-03** (owner: "looks ok to me"). Inputs: the same CMP
   and Mailchimp exports, the Relay export taken just before the import
   (`relay-export-2026-12-03-preapply`; it differs from the morning one only
   by 5 new `dtc-courses` subscriptions), and the live production site
   database. Dry run `run-20261203-dryrun-2` produced a byte-identical Relay
   import file. The site counts differ from the snapshot run because the live
   database has 30,609 accounts (4,049 newer ones already off by default):
   7,541 to not subscribed, as before, and 2,174 to subscribed (accounts
   without a decision of their own whose address has consent elsewhere).
   - Relay (`import_audience_csv`, one-off container from the production
     Relay image; the import only writes rows and sends nothing): 171,565
     rows processed, 1 skipped as a malformed address; 814 contacts created,
     25,026 subscriptions created, 583 updated, 631 unsubscribes and 5 hard
     bounces applied. Afterwards `dtc`/`dtc-newsletter` has 157,256
     subscribed and 14,313 unsubscribed, and every `dtc-website` subscriber
     is on it.
   - Website (`run-20261203-apply-1`, `--apply` against `website-production`):
     7,541 accounts set to not subscribed and 2,174 to subscribed, matching
     the dry run. A rerun (`run-20261203-verify-1`) changes nothing; the site
     now has 21,193 subscribed and 9,416 not subscribed accounts.
