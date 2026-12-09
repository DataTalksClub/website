# Downloads catalogue (intake 97facc21)

The catalogue and its required newsletter checkbox use the shared
first-touch email verification flow at launch (intake 223bd9d8).

## Page goals

| Page | Path | Primary goal | One primary action |
| --- | --- | --- | --- |
| Index | `/downloads` | Pick a resource | none (cards link to detail pages) |
| Detail | `/downloads/<slug>` | Get the file | `Download` (form submit) |
| Ready | `POST /downloads/<slug>` reply | Save the file | `Download the PDF` (signed link) |

Paths reuse the namespace the worksheets already use (`/downloads/<slug>.pdf`,
`/downloads/<slug>/subscribe`). `/resources/data-engineering-roadmap-tracker`
does not exist on the site (404 on 2026-12-09), so there is nothing to reuse;
the DE tracker's page is `/downloads/data-engineering-roadmap-tracker`.

## Layout plan (written before coding)

Index, mobile first (360 px):

1. Site masthead, then the page head: `h1` "Free downloads" and two plain
   sentences saying what they are and that they are free.
2. One `section` per category, `h2` with the category name, then a single
   column of cards (`.card`). A card: title (link to the detail page, whole
   card is the target), the lead, and a quiet chip naming the course it goes
   with (no chip when the resource has none).
3. From 821 px the cards sit in a two-column grid, three from 1200 px.

No download buttons on the index: the file is behind the form, so the card
opens the detail page.

Detail, mobile first:

1. Breadcrumb back to `/downloads`, the category as an eyebrow, `h1` title, lead.
2. The form card: the course registration fields (same form class and field
   partial as the course page), then the two boxes, then one full-width
   primary `Download` button. Fine print says what the fields are for.
3. The preview below the form: the worksheet drawn as an HTML sheet from the
   same record the PDF is drawn from (eyebrow, title, lead, every module's
   title and focus). Capped height with a fade on phone so the form stays
   near the top.

From 821 px: two columns, preview on the left (wider), form on the right,
sticky. Tokens only (`--space-*`, `--line`, `--surface`, `--ink`), neutral
1 px borders, one accent (the primary button).

## The form

Fields, server side:

* With a course that has an eligible next cohort: the course's
  `NewVisitorRegistrationForm` fields for its campaign (email, full name,
  country, role, company optional; application questions are never asked
  here, see eligibility). Validation is that form's own `clean_*`.
* With a course but no eligible cohort, or no course at all: email only.
  Email is the one field the file and the newsletter confirmation need;
  nothing else is collected because nothing else would be used.

Boxes:

* "Add me to the next cohort of <Course Title>": rendered ticked, may be
  cleared. Rendered only when the resource's course has an eligible cohort.
  The server ignores any posted value when it is not rendered.
* "Subscribe to the newsletter": rendered unticked, required (the owner's
  decision in the intake). Never ticked by the server, never implied by the
  cohort box.

Eligible cohort (`downloads_catalog.next_cohort_offer`): the family's active
campaign (`family_registration`), that does not require approval, whose
`current_course` is empty ("the next cohort") or a live cohort that has not
started yet. A started, finished or self-paced edition, an inactive campaign,
or an application campaign offers no box. Resolved from the resource on every
request; the browser never names the course or the campaign.

What a valid submit does:

* Cohort box ticked: `registration_flow.start_pending_registration` for the
  resolved campaign, the course form's own service. The confirmation link it
  emails completes the registration and, as on the course page, records the
  ticked newsletter box as confirmed consent.
* Cohort box cleared, or no cohort: the newsletter double opt-in
  (`course_interest.submit`) with the resource's course tag when it has one.
* Exactly one email per anonymous submit, and the reply never carries the
  file (intake 223bd9d8): it is "Confirm your email to download", even for an
  address confirmed on another visit, because typing an address proves
  nothing. With the cohort box ticked the pending registration always sends
  its own link (`always_send`) and keeps the download slug; its confirm page
  (`registration_pending_confirm_view`, including a replay) hands over the
  file. Otherwise the newsletter link's confirm page does. Both clicks confirm
  the address (`courses.services.email_verification`).
* A signed-in member who typed their own account address, already confirmed
  by one of our links (a provider login alone is not that proof), gets the
  file on the reply and continues normally (registered at once).
* The file link (`/downloads/<slug>/file?token=...`, 7 days, `private,
  no-store`) names the resource and the address's verification row; it is
  minted only on those proofs and 404s otherwise.

Duplicates and retries: the registration service reuses the pending row per
(campaign, address) and caps sends; the newsletter path keeps one row per
(address, course) with a 5-minute mail cooldown and a 2/min rate limit. An
existing account gets the registration on that account and is never signed in;
an address already confirmed is registered at once only for its signed-in owner; Relay opt-outs are never
overridden (the confirm step reads them first).

## Asset gating and rollout

Today `/downloads/<slug>.pdf` is public with `Cache-Control: public,
max-age=300` and is listed on course pages, so CloudFront may hold a copy for
up to five minutes. The new file route is `private, no-store` and needs a
signed token. Gating becomes real only when the legacy route stops serving the
file. `DOWNLOADS_GATE_LEGACY_PDF` (off by default) turns
`/downloads/<slug>.pdf` into a 302 to `/downloads/<slug>`, sent `no-store`.
After turning it on, invalidate `/downloads/*` in CloudFront so no cached PDF
outlives the switch. Enable the redirect with the confirmed-download flow.

## Release split

1. Safe now, invisible: the optional `category` field on worksheet records
   (parser), catalogue helpers, the flag defaults (off). Must reach production
   before the content repository adds `category`, because the parser rejects
   unknown keys.
2. Content: add `category` to the seven `downloads/*.yaml` files (prepared,
   not pushed).
3. Deploy the shared email confirmation flow and enable
   `DOWNLOADS_CATALOG_ENABLED` and `DOWNLOADS_GATE_LEGACY_PDF` together.
   Verify the file stays gated until confirmation.
4. Separate intake 49497d1f: removing the course page download block.
