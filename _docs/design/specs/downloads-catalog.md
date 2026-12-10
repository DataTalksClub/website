# Resources catalog (intake 97facc21)

The catalogue and its required newsletter checkbox use the shared
first-touch email verification flow at launch (intake 223bd9d8).

## Page goals

| Page | Path | Primary goal | Primary action |
| --- | --- | --- | --- |
| Resources | `/resources` | Pick a resource | Open a resource's page |
| Resource | `/resources/<slug>` | Request the file | Send confirmation email |
| Confirmation | Email confirmation link | Confirm the address | Get the file after confirmation |

The catalog is under Learn. Category headings group title and description cards,
each of which opens the corresponding landing page. Use that page's URL in
articles, course pages, and promotional copy.

Every resource page uses the same single-column layout. It presents the title,
description and what's inside above the form. "What's inside" is drawn from the
synced worksheet: its counts (concepts, checklist items, mini tasks) and its
first two blocks as real text, the way the PDF prints them. The page shows no
picture of the PDF and no caption; an optional `preview_image` set through the
CLI replaces the blocks with that image, whole. It uses the course form's field components, including the country picker
and consent checkboxes. Keep promotional course information in the optional
cohort checkbox.

For printable resources, the worksheet body is sourced from `downloads/<slug>.yaml`
in the content repository. The website CLI owns landing page settings and the
private delivery URL.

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
* The file link (`/resources/<slug>/file?token=...`, 7 days, `private,
  no-store`) names the resource and the address's verification row; it is
  minted only on those proofs and 404s otherwise.

Duplicates and retries: the registration service reuses the pending row per
(campaign, address) and caps sends; the newsletter path keeps one row per
(address, course) with a 5-minute mail cooldown and a 2/min rate limit. An
existing account gets the registration on that account and is never signed in;
an address already confirmed is registered at once only for its signed-in owner; Relay opt-outs are never
overridden (the confirm step reads them first).

## File access

The live catalog releases the file only after email verification. The file
endpoint checks the signed token and the verified address before rendering a
PDF or redirecting to the private delivery URL configured for that resource.

Earlier signed email confirmation and file links still use the same handlers.
The previous public catalog, detail, and PDF paths have been retired.

The ungated worksheet and optional signup are unavailable in the live catalog.
They can be exercised at `/resources/<slug>.pdf` and
`POST /resources/<slug>/subscribe` when both `DOWNLOADS_CATALOG_ENABLED` and
`DOWNLOADS_GATE_LEGACY_PDF` are explicitly disabled.
