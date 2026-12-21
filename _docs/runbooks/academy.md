# Academy

DataTalks.Club Academy (`/academy/`) is part of this website and is edited
here.  Its pages are ordinary editorial content: Markdown files with structured
frontmatter in the `DataTalksClub/content` repository, synced into the
database like articles and podcasts, and rendered by the `academy` app through
the site's own page shell and design system.  The Astro site
(`DataTalksClub/academy`) is retired as a source; nothing reads it at runtime
or in operations.

## Where the copy lives

In `DataTalksClub/content`:

| File | What it holds |
| --- | --- |
| `academy/shared.yaml` | copy several pages share: brand, facts strip, instructor, fit lists, syllabus labels, funding, admission steps, the program FAQ, the closing waitlist panel, the Academy bar (`header`: wordmark, tagline, section links), the program pages' sticky caption, the contact line, the confirmation warning every form shows (`confirm_notice`), the waitlist form's labels, errors, quick questions and survey address |
| `academy/index.md` | `/academy/` (layout `home`) |
| `academy/agentic-engineering.md`, `academy/ai-engineering.md` | the program pages (layout `program`): hero, outcomes, project, prerequisites, Course structured data |
| `academy/agentic-engineering-syllabus.yaml`, `academy/ai-engineering-syllabus.yaml` | one data file per program: every week in English and German (`syllabus`, `capstone`), the texts of the public overview PDF (`overview`, `{{ weeks }}` is filled from the weeks) and the German of the page's own sections for the syllabus PDF (`de`). Edit a week here and the page and both PDFs follow |
| `academy/sessions.md` | `/academy/sessions/` (layout `sessions`): the session list with dates, Zoom and Meetup links, the (now unused) registration form copy, and the calendar identity |
| `academy/sessions-materials.md` | `/academy/sessions/materials/` (layout `materials`), the QR recording form |
| `academy/confirm.md` | `/academy/confirm/` (layout `confirm`), every confirmation state's words |
| `academy/bildungsgutschein.md` | the German guide (layout `guide`, `lang: de`) |
| `academy/faq.md` | `/academy/faq/` (layout `faq`) |
| `academy/privacy.md`, `academy/impressum.md` | layout `legal`; the body is Markdown |
| `images/academy/` | the instructor portrait, Open Graph cards and session QR codes |

Each page file declares its `path`, `title`, `description`, optional
`og_image`, `noindex`, `lang`/`hreflang` and its `sitemap` position.  The parser
(`content/sync_parsers/academy.py`) holds one schema per layout and refuses a
file with an unknown layout, a missing or unknown field, an unsafe link or an
image the repository does not have, so a page cannot publish half-drawn.
Fields that carry links (FAQ answers, form errors, the legal bodies) are
Markdown and render through the shared sanitizer.  The images publish through
the media parser at `/images/academy/...`.

To change Academy copy, edit those files in the content repository; the
automated content sync (`.github/workflows/content-sync.yml`, every ten minutes
or on dispatch; see `data-ingest.md` section 10.3) publishes the change.  For a local check against a working tree:

```sh
uv run python manage.py sync_content --source dtc-content --from-disk /path/to/content-checkout
```

An empty database, or a content repository without `academy/`, publishes no
Academy: every `/academy/` route returns 404.  There is no file, build or
upstream fallback.

## Routes

`/academy/` and the program, sessions, Bildungsgutschein, FAQ, privacy and
Impressum pages are the sitemap pages (`/academy/sitemap.xml`, mirrored at
`/sitemaps/academy.xml` and listed in the main sitemap index).
`/academy/sessions/materials/` (the recording form) is a sitemap page too; only
`/academy/confirm/` is `noindex`, and so is any query-string variant of a page.  The
calendars `/academy/sessions/<session-id>.ics` and
`/academy/sessions/<calendar_slug>.ics` (all sessions) are generated from the
sessions page; their output matches the retired Astro generator byte for byte.
`/academy/layoff-proof/` permanently redirects to `/academy/sessions/` and keeps
its query string.  The images the Astro build served under `/academy/og/` and
`/academy/qr/` (the four Open Graph cards and the three session QR codes, PNG
and SVG) permanently redirect to the same names under `/images/academy/`;
social caches and printed slides reference them.  Only those files are mapped
(`academy.views.LEGACY_IMAGES`); any other path there is a 404.  Canonicals and
Open Graph URLs are on `https://datatalks.club/academy/...`.

## The free sessions are site events

The "Hireable With AI" sessions are ordinary events on `/events/`: people register
on each event page with the site's registration card (one click when signed in, or
email and a confirmation link), the page counts them like any other event, and the
event says "Online on Zoom" with the meeting link shown only to a confirmed seat.
`/academy/sessions/` (the frozen address) keeps its copy and links each upcoming
session to its event page ("Register on the event page →"), as do the session rows
on `/academy/`; it has no form of its own. The link comes from the event series whose
slug is the sessions page's `calendar_slug`, at the session's number
(`academy.presentation.session_event_paths`); a session with no linked event shows
no link. `scripts/prod/import_academy_sessions.py` links the events, sets their Zoom
meeting from the sessions page's `zoom_url`, drops the legacy "Event link" material,
and moves the retired signup backend's confirmed session signups into event
registrations without sending mail (`data-ingest.md` §24, run-order step 6).

The sessions are Alexey's, not a course, so their registrant mail (the "confirm
your registration" link, "you're registered" and the reminders) comes from Relay
sender `alexey` (`Alexey Grigorev <alexey@datatalks.club>`) with Reply-To
`alexey@datatalks.club` (`event_registrants/sender.py`, t4160u). `courses@` is only
for course mail; every other event keeps the Relay client's default sender.

## Forms

The waitlist (home and program pages), the "send me the syllabus" form beside
each program's weeks and the QR recording form on `/academy/sessions/materials/`
post from `academy/static/academy/academy.js` to the site's own JSON endpoints
(`academy/api.py`): `POST /academy/api/signup` and `POST /academy/api/confirm`.
They take the request bodies the retired signup backend took (the same field
keys and values, consent version `ACADEMY_CONSENT_VERSION`, campaign parameters,
referrer, page and browser language, honeypot, payment plan, quick-question
answers, the QR form's session), so the pages did not change.  The endpoints
accept only a same-origin JSON `fetch` of at most 8 KB and set no cookie, which
keeps the editorial pages publicly cacheable and indexable; every response is
`private, no-store` and `noindex`.

`academy.signups` stores one `academy.AcademySignup` row per request (an
address on a program's waitlist, a program's syllabus, or a session's
recording) and validates every value against the synced copy: the published
programs, the sessions page's sessions, the forms' own payment and status
options, the syllabus form's questionnaire.  Every request is a **double opt-in**: the confirmation email
(`academy-signup-confirm`) is the only mail an unconfirmed address ever gets.
The link opens `/academy/confirm/?token=...`, whose script posts the token back;
the token is stored only as its SHA-256 digest and works for 7 days.  A confirmed
syllabus request mails the syllabus (`academy-syllabus`); asking for it again
sends a fresh confirmation first.  Waitlist and syllabus mail comes from Relay
sender `courses`; recording mail from `alexey` with Reply-To
`alexey@datatalks.club`.

The recording of a free session goes to its confirmed QR requests and its
confirmed event seats, once per address, when an operator runs (dry run first,
counts only):

    python manage.py send_academy_recording --session session-3 \
        --recording-url https://... [--materials-url https://...] [--only-test]
    python manage.py send_academy_recording --session session-3 \
        --recording-url https://... [--materials-url https://...] --apply

On production run both through `deploy/oneoff.sh run` (data-ingest.md §1).

Measurement is the site's shared consent-gated Umami pageview only.  The
confirmation route never loads the tracker, so a token never
reaches analytics.  Browser tests route the endpoints for the request-contract
checks and post to the real one once (`playwright_tests/test_academy.py`).  The
rows are in Django admin (read-only). The historical requests move here with
`scripts/prod/import_academy_signups.py` (data-ingest.md §24a).

## Moving off the signup Lambda (December 2026)

Before the Django cutover the forms posted to the `academy-signup-api` Lambda
(aws-infra `main/academy/`, DynamoDB `academy-signups`, Relay client
`dtc-courses`). Use `deploy/oneoff.sh` for the native imports
(data-ingest.md §1) and the operator's `psql` connection for the archive.
Run a dry run before each write and report counts only.

1. **Sessions (§24), independent of this release and due before the
   15 December session.** Link the Hireable With AI events to their series, set
   their Zoom meetings and move the 2026-11-25 session signups. Until this runs,
   `/academy/sessions/` shows no registration link at all.
2. **Release this branch.** The release migrates (`academy` 0002 creates
   `AcademySignup`, 0003 drops `PublishedResource`) and publishes the three
   `academy-*` mail templates to Relay. Then check: `/academy/` answers 200 with
   no `X-Robots-Tag`; a waitlist, syllabus and QR submission with a
   `dev+...@dtcdev.click` address each get one confirmation and nothing else
   until confirmed; the syllabus link opens the PDF.
   After steps 1 and 2, merge the content repository branch
   `academy-retired-copy` (drops the retired form copy, the Meetup lines and the
   sessions' `zoom_url`; the older parser refuses it, and §24 reads `zoom_url`).
   Its privacy-notice commit is a draft with owner placeholders: publish it only
   once those are filled in.
3. **Back up and pull the full table scan.** Take a fresh custom-format
   `pg_dump` of the production website database, upload it to the private
   production backup bucket, compare the SHA-256 after downloading it, and
   restore that copy into an isolated PostgreSQL instance. Check the restored
   Academy table and migration counts. Pull an unfiltered, paginated,
   consistent-read table scan (AWS profile `main`) into the private
   `~/prod/dtc-data/academy-signups/` directory after freezing the legacy
   function, as described below. Use `umask 077` for the private scan.
4. **Import and reconcile** the same scan with `academy_backend_export.py`,
   `import_academy_signups.py` (§24a), and `import_academy_sessions.py` (§24).
   Run each dry and then apply. The archive verifies the entire key set and
   every item's typed contents. Compare the native reports with the same scan
   and check representative timestamps, opt-in and test flags, campaign fields
   and answers privately. Record counts only.
5. **15 December, after the session:** send the recording with
   `send_academy_recording` (dry run, `--only-test --apply`, then `--apply`).
   First reconcile any legacy-origin seats and recording requests whose
   owners unsubscribed in the final scan. Preserve seats independently
   confirmed on the website. Send from the website only.

The website owns Academy session reminders, including migrated registrations. The
legacy EventBridge rule `academy-signup-api-session-reminders` stays disabled.
Wait for the last emailed syllabus links to expire before decommissioning
the old backend. Before the final scan, set the legacy
function's reserved concurrency to zero and wait for any active invocation
to reach its configured timeout. A consistent-read scan can otherwise
include a mixture of states while the legacy public URL still accepts
requests. Import from this frozen scan and compare against any event seats
imported earlier. Decommission with a MAIN grant and a reviewed, saved Terraform
plan for `main/academy`. Review deletes for the Lambda, its URL, alarms,
EventBridge schedule and delivery roles. The plan must keep the original
DynamoDB resource and its read-only DataOps access in state, with deletion
protection on. Apply the saved plan, verify the live resources, and land the
Terraform and workflow removals. Table deletion requires Alexey's explicit
approval. Revoke the Lambda's Relay API key if it was dedicated to the Lambda,
and remove the obsolete `ACADEMY_SIGNUP_API_URL` variable where present.

## The PDFs: the public overview and the syllabus by email

Each program has two PDFs in English and German, drawn by `academy/documents.py`
(reportlab, the site's fonts under `academy/fonts/`) from the same synced rows
the program page reads.

- **The program PDF is public.** `/academy/<program>/overview.pdf` and
  `overview-de.pdf` are drawn at request time (`academy.views.overview_pdf`):
  the program's overview text word for word first, then the facts, outcomes,
  weeks, final project, prerequisites and teacher -- schedule, curriculum and
  instructor -- exactly as the emailed syllabus carries them, so the two can
  never disagree. Listed in the Academy sitemap and named as `associatedMedia`
  on the Course. To change one, edit `overview` or the syllabus sections in the
  program's data file; the next content sync publishes it.
- **The full syllabus is by email only.** It has no public address: `syllabus.pdf`
  under a program is a 404, no page, sitemap or structured data names it, and
  nothing of it is in `static/`. A confirmed syllabus request mails a signed link,
  `/academy/syllabus/<program>-<lang>.pdf?token=...`, that names one file and
  expires after seven days (410 after, 404 without a valid token); the view draws
  the PDF from the synced rows at request time and answers `private, no-store`
  with `X-Robots-Tag: noindex, nofollow`. Nothing is published anywhere else.
  To look at the four files locally:

    uv run --frozen python scripts/build_academy_syllabus_pdfs.py \
        --content ~/git/content --out ~/prod/academy-syllabus-pdfs

The form that asks for it (`academy/_syllabus_form.html`) posts `source
syllabus-<program>` and the chosen `lang`; the request is its own row (it joins
neither the waitlist nor the newsletter) and the PDF is mailed only after the
address is confirmed. `/academy/confirm/` stays `noindex`.

**The questionnaire.** The form's copy (`downloads.syllabus_form.<lang>` in
`academy/shared.yaml`) carries `name_label`, `name_placeholder`, `name_error`
and `questions`: a list of `{key, label, placeholder, error, options}`, each
option a `{value, label}`. The form then asks for the name and draws one
select per question, and `academy.signups` refuses a syllabus request without
a name (`missing_name`) or without an offered value for every question
(`invalid_answers`). The name is stored in `AcademySignup.name` and the
answers in `AcademySignup.answers` by question key, e.g.
`{"programming_experience": "2-to-5-years", "work_situation": "notice-period"}`.
Keys and values are stored as written, so keep them the same in both
languages and do not rename them once requests exist. To add, drop or reword a
question, edit that list; no code changes. A form without `questions` asks for
the language and the address only.

**A finished PDF instead of the drawn one.** Commit the file to the content
repository under `images/academy/documents/`:

| File | Replaces |
| --- | --- |
| `<program>-syllabus-en.pdf`, `<program>-syllabus-de.pdf` | the detailed syllabus behind the emailed signed link |
| `<program>-overview-en.pdf`, `<program>-overview-de.pdf` | the public short PDF at `/academy/<program>/overview.pdf` / `overview-de.pdf` |

The next content sync publishes it and the same addresses serve it
(`academy/supplied.py`); a language without a file keeps its drawn PDF, and
removing the file brings the drawn one back. No page links the syllabus file,
but it is an ordinary Academy media document in a public repository, so its
`/images/academy/documents/...` address answers to anyone who knows it: the
form is a lead form, not access control.

## The switch from Astro (done 2026-11-17)

The release that introduced these pages kept the old Astro build's rows
(`academy.PublishedResource`, one row per built file, no subscriber data)
unused for a rollback window.  No image since then reads them, and a rollback
to the Astro-serving image is impossible anyway (later releases changed other
schemas), so `academy/migrations/0003_delete_publishedresource.py` drops the
model and its table.  The image it replaces never queries that table, so the
rolling deploy is safe in both directions.

## The one-time migration from Astro

`scripts/convert_academy_source.py` converted the reviewed Astro source
(`DataTalksClub/academy` at `b9ccfd0d9d3baba5fd4bd70342b5e605333ce5bd`) into
the content files above.  It evaluates `src/data/*.ts` with Node, checks every
literal it takes from `.astro` markup against the source file, converts the
legal pages' markup to Markdown, copies the images, and verifies the
calendars against the reviewed build.  It writes outside this repository
(default `~/prod/academy-django/content-export/`); the export is committed to
the content repository by hand.  It is not a recurring step: after the
migration the content repository is the only source.

The one change to the source copy is the privacy notice
(`PRIVACY_CORRECTIONS`): it described the retired static site (GitHub Pages
hosting and the Astro page-view counter).  The export says the site runs on the
DataTalks.Club platform and that page views are measured only through the
site's consent-based analytics, and moves "Last updated" to 17 November 2026;
the rest is verbatim.  The forms still send consent version `2026-11-13.v1`.
`AcademySignup.consent_version` is a free string, so a new value is accepted;
bumping it goes together with the privacy notice and is the owner's decision.
