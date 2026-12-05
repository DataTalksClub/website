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
`/academy/confirm/` and `/academy/sessions/materials/` are `noindex`.  The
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
options.  Every request is a **double opt-in**: the confirmation email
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
confirmation and materials routes never load the tracker, so a token never
reaches analytics.  Browser tests route the endpoints for the request-contract
checks and post to the real one once (`playwright_tests/test_academy.py`).  The
rows are in Django admin (read-only).  The confirmed requests the retired
backend held moved here with `scripts/prod/import_academy_signups.py`
(data-ingest.md §24a).

## The PDFs: the public overview and the syllabus by email

Each program has two PDFs in English and German, drawn by `academy/documents.py`
(reportlab, the site's fonts under `academy/fonts/`) from the same synced rows
the program page reads.

- **The short overview is public.** `/academy/<program>/overview.pdf` and
  `overview-de.pdf` are drawn at request time from the program's overview text,
  word for word (`academy.views.overview_pdf`), listed in the Academy sitemap and
  named as `associatedMedia` on the Course. To change one, edit `overview` in the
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

## Rolling out the switch from Astro

The release that introduced these pages keeps the old `academy.PublishedResource`
model and table, unused: nothing reads it, and no migration drops it.  That
keeps the schema compatible with the previous image, so the old containers keep
serving during the rolling deploy and a rollback to that image still works.

The synced Academy rows only exist once **this release's** parsers have run
over the content repository.  The previous image's sync engine reads a commit
holding `academy/` harmlessly, but its parsers ignore those files, so it writes
no Academy rows.  A normal sync of a commit it already synced is skipped
(`Repository commit was already synchronized`), so the first sync on the new
code must be forced.  Between the deploy and that sync, `/academy/` is a 404 on
production; there is deliberately no fallback to the old rows.  Keep the window
short:

1. Commit the converted export to `DataTalksClub/content` (the webhook sync on
   the old code is harmless).
2. Deploy this release.  Wait until every container runs it: a content sync
   run by an old container would withdraw the `images/academy/` media rows,
   because the old media parser does not list that prefix.
3. Immediately run, on production,
   `manage.py sync_content --source dtc-content --force`.  `--force` is
   required whenever the content commit was already synced in step 1.
4. Check that every Academy URL returns 200: the eight sitemap pages,
   `/academy/confirm/`, `/academy/sessions/materials/`, the four calendars,
   `/academy/sitemap.xml`, `/sitemaps/academy.xml`, the `/academy/layoff-proof/`
   and image redirects, and `/images/academy/og/home.png`.
5. In a later, separate release, once a rollback past this one is no longer
   needed, drop `PublishedResource` and its table with a schema-only migration.

A rollback to the previous image serves the old `PublishedResource` rows again
(the table and rows are untouched).  Rolling forward afterwards needs step 3
again.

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
