# Event management CLI (`dtc`) — Operator & Orin reference

Status: **live**. Publish new live events with `dtc events create` on `https://datatalks.club` and use the website's event page for registration. See [content authoring](../content-authoring.md) for source ownership. Existing Luma events follow the [legacy listing rules](#9-existing-luma-events-and-new-listings).

This document answers all 10 open questions in `bots-management/agents/contracts/orin/dtc-website-events.md`.

---

## 1. CLI name, install, login, and lifecycle commands

- **CLI name:** `dtc` (package `dtc-cli` in `dtc_cli/`).
- **Install:**
  ```bash
  uv tool install "git+https://github.com/DataTalksClub/website#subdirectory=dtc_cli"
  # Or from a local checkout:
  uv tool install --editable ./dtc_cli
  # Or run directly without installing:
  uv run --project dtc_cli dtc --help
  ```
- **Login (device approval flow or token):**
  ```bash
  dtc login --url https://datatalks.club  # prints the browser approval URL
  dtc login --token-stdin            # non-interactive / bot login via stdin
  dtc whoami                         # verify active token & server health
  dtc logout                         # remove ~/.config/dtc/credentials.json and
                                      # the Slack reviewer profile beside it
  ```
  Device login is the shared `community_base.device_login` loop (DataTalksClub/auth
  `dtc_device_login`, the same as `asl`, `dataops` and `dapier`): it prints
  `Confirm this code:` and `Open in a browser:`, retries dropped connections and
  5xx answers, and fails with the server's concrete reason (for example an
  approver without event or launch read access). `dtc-cli` declares
  `community-base` as a dependency and needs Python 3.13.
  Environment overrides: `DTC_URL`, `DTC_TOKEN`, `DTC_PROFILE_PATH`. Existing
  profiles save their own origin. Run `dtc login --url https://datatalks.club`
  to move a profile still pointing at the old host.

  On Windows, if `dtc whoami` reports that an existing profile is accessible
  to other Windows accounts, start a new device login with a separate profile
  in your user directory. The CLI writes the new profile with an ACL that
  grants access to the current Windows user. Keep `DTC_PROFILE_PATH` set in
  each shell that will use that profile.

  ```powershell
  $env:DTC_PROFILE_PATH = Join-Path $env:USERPROFILE ".config\dtc\orin-credentials.json"
  dtc login --url https://datatalks.club
  dtc whoami
  ```

- **Orin on production:** open the device approval URL in Orin's browser
  session. The site account must be active and have the explicit
  `event_registrants.manage_events` permission to approve an event-management
  credential. Run `dtc whoami` and `dtc events list --upcoming` after approval.
  Use the scoped Orin service token from DataOps when browser approval is
  unavailable:
  ```bash
  dataops secrets get website-production.orin-dtc-token --field token \
    | dtc login --url https://datatalks.club --token-stdin
  dtc whoami                         # health.status must be "ok"
  dtc events list --upcoming
  ```
  The secret `website-production.orin-dtc-token` holds the fields `token`, `url`,
  `principal_id`, `credential_id`, `expires_at` and `scopes`. The token belongs to
  the service principal `service:orin-events-publisher` and carries only
  `studio.home.read` plus the `events.manage.{list,detail,create,update,publish,banner}`
  and `events.manage.speakers.{list,create,update}` scopes. Registrant export,
  attendance import, messaging, cancel and complete are outside its scope and
  return `permission_denied`. It expires after 89 days (see `expires_at`); rotate
  it before then and replace the secret.

  `dtc login` and `dtc whoami` check only the health endpoint, which needs
  `studio.home.read`: they prove no other scope. This service token is one
  example: it passes both and cannot review Slack applications. Slack review has
  its own sign-in and profile, `dtc slack login` (CLI 0.6.0 or later); see the
  [Slack CLI runbook](slack-application-cli.md).

  To update an existing speaker's headline, send
  `PATCH /api/v1/admin/events/speakers/<short>` with `{"title": "Engineer at Example"}`.
  This writes only the headline, which is shown on event and podcast detail pages.

- **Event commands** (`<event>` accepts numeric `public_id` e.g. `448`, `slug`, or UUID; the
  API routes `/api/v1/admin/events/<event>/...` accept the same three, so the CLI sends the
  reference as it is, with no lookup call first):
  - **List:** `dtc events list [--status draft|upcoming|in_progress|past|cancelled|archived] [--upcoming] [--past] [--limit N] [--format json|table]`
    Returns 20 rows unless `--limit` (1-200) says otherwise: newest first, soonest first with
    `--upcoming`. The JSON carries `limit` and `has_more` (more rows matched than were returned).
    `draft`, `cancelled` and `archived` are stored editorial states; `upcoming` (start now or later),
    `in_progress` (started, not yet ended) and `past` (ended; no stored end means one hour after the
    start) are derived from the schedule and are what `status` reports in every response.
  - **Get:** `dtc events get <event>` (returns `public_url`, `public_id`, `id` UUID, `speakers`, `banner_url`, `reminder_intervals`, `registration_counts`, etc.)
  - **Download artwork:** `dtc events pictures download <event> --format meetup|youtube [--output FILE]`.
    See [automatic event picture](#3-automatic-event-picture) for permissions and formats.
  - **Download podcast episode artwork** (CLI 0.4.0 or later): `dtc podcast pictures download <source-slug> --format spotify|youtube [--output FILE]`.
    The episode's own date-free picture; see [podcast episode artwork](#podcast-episode-artwork-date-free).
  - **Download a recorded, unpublished episode's artwork** (CLI 0.5.0 or later):
    `dtc podcast pictures draft <source-slug> --event <recording-event> --format spotify|youtube [--output FILE]`.
  - **Create** (published by default; pass `--no-publish` for `draft`). Supply the description
    and verified speakers. The CLI automatically renders and uploads the standard picture in
    the same command. Omit `--banner` for routine events. The CLI finds the renderer via
    `--banner-generator-dir`, `DTC_BANNER_GENERATOR_DIR`, or `~/git/banner-generator`. Use a
    checkout with the `dtc-event-speaker` template (banner-generator `main` from 9533fea on).
    ```bash
    dtc events create \
      --title "Event Title" \
      --type webinar \
      --start-datetime "2026-12-01T17:00:00+01:00" \
      --end-datetime "2026-12-01T18:00:00+01:00" \
      --timezone Europe/Berlin \
      --description-file ./description.md \
      --location "https://youtube.com/live/..." \
      --speakers alexeygrigorev \
      --tags "mlops,community"
    ```
    All flags on `create` and `update`:
    - `--title` (Title Case)
    - `--slug` (auto-derived from title if omitted)
    - `--description` / `--description-file` (Markdown)
    - `--type` (`podcast`, `webinar`, `workshop`, `conference`, `meetup`, `office-hours`, `project-of-the-week`)
    - `--kind` (`standard`, `workshop`, `meetup`, `q_and_a`)
    - `--platform` (`zoom`, `custom`, `in_person`; default `custom`)
    - `--start-datetime`, `--end-datetime` (ISO 8601), `--timezone` (default `Europe/Berlin`)
    - `--location` (public stream URL or venue). Omit it to stream on the DataTalks.Club YouTube
      channel: an event created without a location gets the site setting
      `events.default_stream_url` (default `https://www.youtube.com/@DataTalksClub/`), and an
      event page whose location is empty shows that URL. An explicit location (a venue, one
      video's URL, any other URL) wins. In-person events get no default. A Zoom event's page
      keeps its "Online on Zoom" row and the `--join-url` stays private to confirmed registrants.
    - `--join-url` (protected join link)
    - `--recording-url`
    - `--speakers` (comma-separated person `short` keys)
    - `--tags` (comma-separated display tags)
    - `--season`, `--episode` (integers, for podcasts)
    - `--materials` (JSON array or `@file.json` of `{"label": "...", "url": "..."}`)
    - `--reminder-intervals` (e.g. `24h,20m`, `24h`, or `none`)
    - `--sponsor-sharing` / `--no-sponsor-sharing`
    - `--collect-company` / `--no-collect-company`
    - `--sponsor-name` (who registrants consent to share their email with, section 6)
    - `--sponsor` (sponsored event: comma-separated sponsor directory keys, section 6a)
    - `--cohort` (course cohort as `<course-slug>/<cohort-identifier>`, `''` unlinks, section 6b)
    - `--cohort-qna-host` / `--no-cohort-qna-host` (this event's Q&A is the cohort's shared room, section 6b)
    - `--registration-rule`, `--referral-campaign`, `--referral-cohort`, `--referral-threshold` (who may register, section 6c)
    - `--publish` / `--no-publish` (on `update`, `--no-publish` on a published event is the takedown:
      it archives the event, even a past one with no picture or description, sends no email and
      cannot be combined with other edits; archived events are exempt from the completeness rule)
  - **Update:** `dtc events update <event> [--title ...] [--start-datetime ...] ...` (only passed flags are sent; schedule/location changes bump `ics_sequence`).
  - **Publish:** `dtc events publish <event>` (`draft` -> published, allocates `public_id`; the event then reports `upcoming`, `in_progress` or `past` from its schedule). A draft has no `public_id` yet, so address it by its UUID or slug until it is published; publishing needs a type and at least one speaker. Before 2026-11-25 every publish on prod failed with `internal_error` (the package's series-enrolment step used `FOR UPDATE` over an outer join, which PostgreSQL rejects); fixed in website PR #558.
  - **Hireable With AI sessions and other Academy sessions:** the public sessions page is `academy/sessions.md` in `DataTalksClub/content` (dates, titles, calendar sequence); the matching event listing is created and rescheduled with `dtc events create` / `dtc events update`. Change both in the same session.
  - **Recordings:** `dtc events update <event> --recording-url https://www.youtube.com/watch?v=...` (works on past events). The old `_data/events.yaml` `youtube:` field maps to `recording_url`.
  - **Cancel:** `dtc events cancel <event> [--reason "..."]` (closes registration, bumps `ics_sequence`, queues cancellation email + cancelled ICS). A `past` event cannot be cancelled.
  - **Complete:** `dtc events complete <event> [--recording-url "https://youtube.com/..."]` (stores no status: refuses an event that has not ended yet, or a draft/cancelled/archived one, and only attaches the recording; the event reports `past` because its end has passed).
  - **Livestream automation** (CLI 0.7.0 or later): `dtc events livestream show|read <event>`, `dtc events livestream configure <event> [--mode off|auto|manual] [--zoom-meeting-id ID] [--privacy public|unlisted] [--source-ref REF]`, `dtc events livestream retry <event>` (section 6d).

---

## 2. Attaching a speaker and creating a new speaker

- **Attach existing speaker(s):** pass `--speakers <short1>,<short2>` on `create` or `update`. The server resolves each `short` against existing `Host` rows (by `external_ref`/slug) and, if none exists, the synced people catalogue (`people/<short>.md` in `DataTalksClub/content`, via `people_by_slug()`), creating the `Host` at assignment.
- **Create a new speaker:**
  - In the event system immediately:
    ```bash
    dtc events speakers create --short janedoe --name "Jane Doe" --title "Staff ML Engineer"
    dtc events speakers list [--search jane]
    ```
  - For a full public `/people/<short>.html` profile page, add `people/<short>.md` (and `images/authors/<short>.jpg`) in `DataTalksClub/content`. The `dtc-content` source is synced by the Content Sync workflow, so the profile appears after the next Content Sync run (dispatch it: `gh workflow run content-sync.yml -R DataTalksClub/website`). Content Sync alone need not create a `Host`; that happens lazily at event assignment (see the attach bullet above). The explicit `dtc events speakers create` stays available when a registry record is needed separately. Profiles formerly authored as `_people/<short>.md` in `DataTalksClub/datatalksclub.github.io` are legacy provenance and that repository is no longer a write path.

---

## 3. Automatic event picture

`dtc events create` renders the standard artwork from the title, event type,
verified speakers, and local start time. The site stores it with the event and
serves it at `/events/<public_id>/banner`. Operators create the event in one
command and verify the image on the public page.

For an existing event whose image needs an explicit replacement, the CLI
supports `dtc events upload-banner <event> --file <file>` (1000x1000 PNG, JPEG,
or WebP, up to 5 MB). The stored picture is optional: an event is complete with
a type, at least one speaker and a description (`events/publication.py`), because
its on-site picture is the HTML/CSS event-art below. Since `event_registrants`
migration 0016 neither the API, Studio, the model layer nor the PostgreSQL
completeness triggers refuse an event without a stored picture, and
`/health/ready` (`event_completeness`) and `dtc_events.W001` never report a
missing one. Do not backfill uploaded pictures to "complete" events.

**On the site the stored picture is not shown.** Every event card (the `/events`
timeline, the event page, the homepage band) and every podcast episode card draws
its picture in HTML from the record (`templates/public/_event_art.html`): type
pill, speaker portraits from the people records, names, date and title. A changed
title, speaker or date shows at once; nothing has to be regenerated for the site.
The stored picture is only the off-site one: the event page's `og:image`, and
what DataOps posts to Meetup, YouTube and the podcast platforms.

**Render the off-site picture on demand** in the current `dtc-event-speaker`
style (banner-generator's deployed renderer, `BANNER_GENERATOR_URL` +
`BANNER_GENERATOR_TOKEN`):

- Studio: open **Off-site picture** on the event identity page
  (`/studio/events/identities/<uuid>/`). Any staff member who can view the event identity page
  (`events.identity.detail` / `core.access_studio`) can download **Download Meetup PNG**
  (1000 × 1000) or **Download YouTube PNG** (1280 × 720) for a published event without changing
  it. **Generate picture** (`events.manage.pictures` / `manage_events`) updates the event’s
  stored `og:image` separately.
- CLI: uses the read-only download route (`GET /api/v1/admin/events/<event>/pictures/download?format=meetup|youtube`)
  under the existing event-read profile (`events.manage.detail` and `view_event_admin`).
  The downloads use the current published event record and leave its publication and
  stored picture as they were.
  ```bash
  dtc events pictures download 471 --format meetup
  dtc events pictures download 471 --format youtube --output ./event-471-youtube.png
  ```
  The default filename is `event-<public_id>-<format>.png`. Existing files are preserved.
- Admin API (scope `events.manage.pictures`, permission `manage_events`):
  ```bash
  curl -X POST https://datatalks.club/api/v1/admin/events/<uuid>/pictures \
    -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
    -d '{"variants": ["card", "poster", "social"], "store": true}'
  ```
  The response carries each variant inline (`card` 1000x1000, `poster`
  1280x720, `social` 1200x630; `width`, `height`, `sha256`, `image_base64`).
  `store: false` renders without changing the event. Only a published event
  can be rendered (`event_not_published`); a renderer outage is a named 502
  (`renderer_unreachable`, `renderer_timeout`, `renderer_error`) and keeps the
  old picture.
- Operator shell: `manage.py render_speaker_pictures event <public_id>...
  [--upcoming] [--variants card,poster,social] [--output-dir DIR] [--store]`;
  `episode <slug>...` does the same for a podcast episode with its own template
  (`--store` replaces its `/podcast/<slug>/picture|poster|social` rows;
  `--variants spotify` writes the 1400 × 1400 cover to `--output-dir`, which the
  site does not store).

**Podcast episode artwork (date-free)** has its own template and its own command.
A published episode is not a dated live podcast event: it is listened to on any
day. So banner-generator's `dtc-podcast-episode` template has no date and no time
slot at all (the same pale-gold paper, dark ink, guest portrait and PODCAST pill as
the event picture), and no finished episode picture can carry a recording day.

- CLI: `dtc podcast pictures download <source-slug> --format spotify|youtube [--output FILE]`
  (refresh the CLI with the install command in section 1 to get it). It calls the
  read-only route `GET /api/v1/admin/podcast/episodes/<source-slug>/pictures/download?format=spotify|youtube`
  under the same narrow event-read profile as the event download
  (`events.manage.detail` and `view_event_admin`). The picture is rendered from the
  published episode's own record (its exact title, its guests, its season and
  episode) and returned; nothing is stored and the episode does not change.

  | `--format` | Picture | Exact size |
  | --- | --- | --- |
  | `spotify` | Square cover art for the podcast platforms | 1400 × 1400 PNG |
  | `youtube` | Landscape video poster / YouTube thumbnail | 1280 × 720 PNG |

  ```bash
  dtc podcast pictures download s26e02-from-ad-hoc-sql-to-ai-agents --format spotify
  dtc podcast pictures download s26e02-from-ad-hoc-sql-to-ai-agents --format youtube --output .tmp/s26e02-youtube.png
  ```
  Episode artwork never carries a recording day or time (unlike dated live events).
  The default filename is `podcast-<source-slug>-<format>.png`. The CLI checks that
  the PNG carries exactly the format's dimensions and writes it as received: never
  resized or stretched, and never over an existing file. The square is drawn at
  1400 itself (inside Spotify's 1400 × 1400 to 3000 × 3000 range), not enlarged from
  the 1000 × 1000 card. The source slug is the episode's content key
  (`podcasts/<slug>.yaml`, for example `s26e02-from-ad-hoc-sql-to-ai-agents`), not
  an event's public id, slug or UUID: an event reference, or a slug that is not a
  published episode, answers `episode_not_found`. Nothing is uploaded: posting the
  picture to Spotify or YouTube stays a separate, deliberate step.

- **Before the episode is published** (CLI 0.5.0 or later): a recorded episode has
  no episode record yet, so `download` answers `episode_not_found`. Take the same
  artwork from the podcast event that recorded it:
  `dtc podcast pictures draft <source-slug> --event <recording-event> --format spotify|youtube [--output FILE]`.
  It calls the read-only route
  `GET /api/v1/admin/podcast/episodes/<source-slug>/pictures/draft?event=<ref>&format=spotify|youtube`
  under the same `events.manage.detail` profile, rate budget and template, at the
  same exact sizes and default filename. The verified draft facts are the
  recording event's exact title and speakers (the published Madhu S26E2 episode's
  title and guest match its recording event 453) and the season and episode the
  source slug starts with (`s26e03-...` is S26 E3). The event's day and time are
  never read. Nothing is stored, and neither the event nor the episode changes or
  gets published.

  ```bash
  dtc podcast pictures draft s26e03-how-reliable-are-ai-agents-that-query-live-data --event 456 --format spotify
  dtc podcast pictures draft s26e03-how-reliable-are-ai-agents-that-query-live-data --event 456 --format youtube
  ```
  `--event` takes the event's public id, slug or UUID (`dtc events list --status past`
  lists recent podcast recordings). Refusals name what is missing or wrong:
  `event_required`, `unknown_picture_format`, `invalid_episode_slug` (the slug must
  start with `s<season>e<episode>-`), `event_not_found`, `not_a_podcast_recording`,
  `episode_mismatch` (the event's own season/episode tags disagree with the slug),
  `event_not_published` and `draft_metadata_incomplete` (no title or speakers).
  Once the episode is published, `draft` answers `episode_published` and
  `download` is the one source of its picture.

---

## 4. Export registrants, import attendance, message registrants

- **Export registrants** (never paste attendee emails into chats, Tasks, or git):
  ```bash
  dtc events export-registrants <event> --output .tmp/registrants.csv --format csv
  dtc events export-registrants <event> --format json --sponsor-consented-only --output .tmp/sponsor.json
  dtc events export-registrants <event> --newsletter-only --output .tmp/newsletter.csv
  ```
- **Import attendance:**
  ```bash
  dtc events import-attendance <event> --file ./attendees.csv --status attended
  dtc events import-attendance <event> --emails "a@example.com,b@example.com" --status no_show
  ```
- **Message registrants** (replaces Luma email blasts):
  ```bash
  dtc events message <event> --subject "Update" --body-file ./msg.txt --audience confirmed --dry-run
  dtc events message <event> --subject "Update" --body-file ./msg.txt --audience confirmed
  ```
  `--audience` supports `confirmed` (default), `attended`, or `all_active`
  (confirmed, attended and no-show seats; a seat still waiting for its email
  confirmation is never messaged).
  A send queues one service announcement: the receipt's `queued` is the number of
  addresses handed to the mail queue and `announcement_id` names it. Follow the
  delivery in Studio's announcement list (queued, sent, failed per address); a
  batch that never reaches Relay shows up as a dead job in the dead-work alert.
  The body is Markdown inside the `service_announcement` template ("Hi <name>,"
  above, the sign-off below). Every real send writes an `events.admin.messaged`
  audit record with the counts.
- **Message only the people registered before a schedule change** (a reschedule notice):
  add `--registered-before` with the instant the event's time changed, taken from that
  change's audit record (`events.admin.updated`), as an ISO 8601 datetime with an explicit
  UTC offset:
  ```bash
  dtc events message <event> --subject "New time" --body-file ./msg.txt --audience confirmed --registered-before 2026-12-10T14:32:05Z --dry-run
  dtc events message <event> --subject "New time" --body-file ./msg.txt --audience confirmed --registered-before 2026-12-10T14:32:05Z
  ```
  It keeps the selected `--audience`'s registrants whose registration was created before
  that instant (exclusive) and drops everyone who registered at or after it, whatever their
  status is now. `2026-12-10T15:32:05` (no offset), a bare date and `-00:00` (unknown
  offset) are refused rather than guessed; write `Z` or an offset such as `+01:00`. The
  preview and the receipt echo the cutoff in UTC as `registered_before` next to
  `recipient_count`, and carry a count, never an address. Without the flag nothing changes.
  A send with the flag first reads the same preview and stops without sending when the
  server does not confirm the cutoff.

---

## 5. Per-event reminder control

- Default intervals: `24h,20m` before `start_datetime`.
- How they are sent: the durable job `event_registrants.plan_reminders` runs every five
  minutes (registered schedule `event_registrants.plan_reminders.every_5_minutes`, code in
  `event_registrants/registrant_mail.py`). In production the deploy's `web-migrate` step runs
  `manage.py sync_relay_schedules`, which creates that schedule in Relay; Relay calls
  `/internal/jobs/run` on the cron, the call records a job, and the `worker` service
  (`manage.py jobs_worker`, polling `jobs_run_due` every ten seconds) runs it. The job writes one
  package `EventReminder` row per confirmed seat when an interval comes due (only the interval
  nearest the start, and only if the seat was confirmed before that moment), claims the due rows
  and queues one `event_registrants.send_reminder` job per row, which sends the `event-reminder`
  template (title, time in the registrant's timezone, Zoom join link for a Zoom event, event
  page, "Add to calendar"). A row exists once per seat, registration version and interval, so a
  reminder is never sent twice. The package's own `events.plan_reminders.every_15_minutes`
  schedule is removed from the registry, so the sync deletes it from Relay.
- Imported Academy registrations get normal site reminders for intervals due after the
  15 December 2026 handoff. Importing a confirmed seat does not send a new
  confirmation email. Intervals due before the handoff are skipped.
- Run the planner by hand (local, jobs run inline):
  ```bash
  uv run python manage.py shell -c "from event_registrants.registrant_mail import plan_reminders_job; plan_reminders_job(None, {})"
  ```
- A seat confirmed on the site (one-click signed-in registration or the emailed confirmation
  link) also gets the `event-registration-confirmed` email once, with the same details.
- Set on `create`/`update` with `--reminder-intervals 24h` (e.g. for Project of the Week daily reminder) or `--reminder-intervals none` to disable.
- Inspect or update anytime:
  ```bash
  dtc events reminders <event>
  dtc events reminders <event> --intervals 24h
  ```

---

## 6. Sponsor email-sharing consent and company field

- Enable on `create` or `update`:
  ```bash
  dtc events update <event> --sponsor-sharing --collect-company --sponsor-name "Acme Corp"
  ```
- When enabled, the public registration form on `/events/<public_id>/<slug>` displays the **Company** field and **"Share my email with the event sponsor (Acme Corp)"** checkbox.
- Both `company` and `sponsor_sharing_consent` are included in `dtc events export-registrants`, and `--sponsor-consented-only` filters to consenting registrants.

## 6a. Sponsored events: the sponsor's logo

- A sponsored workshop or webinar links to one or more entries of the sponsor
  directory (`/sponsors`, Studio > Sponsors), by key:
  ```bash
  dtc events update <event> --sponsor dlthub
  dtc events update <event> --sponsor ''   # remove
  ```
  The same `sponsors` list (of keys) is accepted by the admin API and the Studio
  event endpoints on create and update; it replaces the whole list. An unknown
  key is refused (`unknown_sponsor`): add the sponsor to the directory first,
  with its logo (`logo_asset_key`, a file under `core/static/core/sponsors/`).
- The event page shows "Sponsored by" with the logo under the picture, the
  `/events` card shows the logo in its meta row, and both link to the sponsor's
  `/sponsors` entry (or its own site when it is not listed there).
- `dtc events create` adds the first sponsor's logo to the standard picture.

## 6b. Course cohort and the event Q&A

Every event has the website's own Q&A room at `/events/<public_id>/<slug>/qna/`
(it opens with the event; the event page links it as **Q&A → Ask a question**,
a secondary fact under the picture, never competing with Register). No event
links the old external Q&A host (`qna.dtcdev.click`) any more: do not put such
a link in a description.

- An event that is part of a course cohort names it, as
  `<course-slug>/<cohort-identifier>` (the two segments of the cohort's page
  `/courses/<course-slug>/<cohort-identifier>`):
  ```bash
  dtc events update <event> --cohort de-zoomcamp/2027
  dtc events update <event> --cohort ''   # unlink
  ```
  The `/events` card and the event page then carry a chip linking the cohort
  page. An unknown cohort is refused (`unknown_cohort`).
- One event of a cohort can be its **Q&A host**: its room becomes the room every
  event of the cohort shares (the "Course Q&A" — e.g. all DE Zoomcamp 2027
  pre-course sessions collect questions in one place):
  ```bash
  dtc events update <first-pre-course-qa> --cohort de-zoomcamp/2027 --cohort-qna-host
  dtc events create ... --cohort de-zoomcamp/2027        # later sessions just join the cohort
  ```
  At most one host per cohort; naming a new host moves the room's role to it
  (the old room keeps its questions). Every other event of the cohort links the
  host's room, and its own `/qna/` page redirects there, so a link or QR code
  printed for any event of the cohort lands in the shared room.
- The admin API takes the same `cohort` (string, `""` or `null` unlinks) and
  `cohort_qna_host` (boolean) on create and update, and returns `cohort`
  (`ref`, `title`, `path`, `hosts_qna`), `qna_url` (the absolute link the page
  shows: the shared room or the event's own, `""` when none is public) and
  `qna_shared`. `qna_url` is derived, never set by hand. `dtc events list
  --format table` shows `qna_url`.
- Moderation, co-hosts and presentation mode stay per room: open them on the
  host event in Studio (`/studio/events/<id>/qna/`) or through
  `/api/v1/admin/events/<uuid>/qna`.
- Bulk linking from history is the reviewed ingest
  `scripts/prod/import_event_cohorts.py` ([data-ingest §28](data-ingest.md)).

---

## 6c. Registration unlocked by course invites

- By default anyone can register (`--registration-rule open`). To let a member
  register only after people they invited confirm a course registration:
  ```bash
  dtc events update <event> --registration-rule course_referrals \
    --referral-campaign de-zoomcamp --referral-threshold 3
  ```
  The campaign is the registration form the invites go through (its slug, as in
  Studio's registration campaigns, e.g. `de-zoomcamp`). A campaign spans
  editions, so the rule also stores the cohort whose registrations count: it
  defaults to the edition the campaign promotes when you set the rule, or pass
  `--referral-cohort <cohort-slug>`. The threshold is any positive number.
  `--registration-rule open` removes the rule.
- The title, description and art stay public. The Registration card states the
  rule; a signed-out visitor gets **Log in to register** (no email form); a
  signed-in member sees their confirmed invites (e.g. "2 of 3 confirmed") with
  their personal invite link for that course, or a link to register for the
  course when they have none; at the threshold the ordinary **Register** button
  appears. Registrations already made, and cancellations, are kept as they are.
- What counts: registrations on that campaign and cohort made through the member's invite
  link, with a confirmed email, not rejected, not a cross-sell and not the member
  themselves. The member's invite link shows the same number.
- The event registers people only through its own page: course signups never
  auto-register anyone for it, and the emailed link of a pending email
  registration does not confirm it.

## 6d. Livestream automation (CLI 0.7.0 or later)

- Safe read first: `dtc events livestream show <event>` (`read` is the same call).
  `<event>` accepts a numeric `public_id` (e.g. `451`, `469`), a slug, or a UUID, like
  every other `dtc events` command. Read-only; uses the already-authorized
  `events.livestream.read` scope and changes nothing.
- Configure only what you pass:
  ```bash
  dtc events livestream configure 451 --mode auto --zoom-meeting-id 81234567890
  dtc events livestream configure 469 --privacy unlisted
  ```
  Uses the already-authorized `events.livestream.write` scope (`PUT
  /api/v1/admin/events/<event>/livestream`). Only the flags you pass are sent;
  omitted fields keep the stored row. The server keeps its gates: `auto` needs a
  published event, `zoom_meeting_id` must be a 9-12 digit Zoom id, `privacy` is
  `public|unlisted`. This never edits the event record, calendar invites, Join
  link, sponsors, or registrants directly; the reconcile tick publishes the
  prepared link and queues the one launch batch. Studio's event-identity panel
  stays the fallback for the same rows.
- Retry from stored ids: `dtc events livestream retry <event>` (`POST
  .../livestream/retry`, scope `events.livestream.retry`). Only an `auto` row can
  be retried; a missing or already-sent stream stays where it is. Do not use it
  to republish, renotify, or force a live start: the host-gated start and the
  launch batch stay idempotent per link.
- Safe usage for 451 (Academy, no Card) and 469 (sponsored, DataOps-owned Card):
  `show` is always safe; `configure` only sets the automation opt-in and the
  Card-owned Zoom reference and never adopts a sponsored event, never touches
  sponsor sharing or registration ownership, and never expands scopes. During
  development do not run `configure`/`retry` against real 451/469 rows; use a
  draft or synthetic event and confirm with `show`.

## 6e. Launch an occurrence and check its announcement

```bash
dtc events launch status <event>
dtc events launch now <event> --yes --if-match '"rev-123"'
dtc events launch now <event> --yes --if-match '"rev-123"' --youtube-url https://youtu.be/VIDEO_ID
```

Use the event's public ID, slug, or UUID. Check the occurrence and start time with
`status` before confirming a send, then copy its `if_match` value to `--if-match`.
Omit that flag to launch from a fresh status read. `now` uses the YouTube video prepared for the
current start unless you supply a specific HTTPS YouTube watch, live, or short
link. The command updates attendee **Join** and queues the same audience
announcement with the native Q&A link as the T−10 workflow. Repeating the current
launch link reuses its job, including when T−10 queued it first.

- `status` is read-only and needs the existing `events.manage.detail` scope.
  `now` also needs an explicitly scoped `events.launch.send` credential with
  `event_registrants.manage_events` and `core.access_studio`. Human operators
  must be active staff. Existing publishing credentials need an explicit scope grant
  through the normal management credential approval process before they can launch.
- `enqueued: true` means the website saved a durable job. Use `status` for the
  latest job's ID, attempts, and error code. A failed job with pending members has
  an incomplete submission. `relay_accepted` counts members whose current
  states show Relay acceptance, excluding pending and suppressed members.
  `delivery_states` breaks out provider acceptance,
  delivery, suppression and ambiguity, while `delivery_failed` counts terminal
  delivery failures. `matches_current_join` tells you whether the batch refers to
  the current Join link.
- The read uses `GET /api/v1/admin/events/<event>?view=launch`. The write uses the
  resolved Event UUID in `POST /api/v1/admin/events/<uuid>/launch` with
  `If-Match` from status and an `Idempotency-Key`. A `revision_conflict` means
  the event, prepared link, or launch job changed. Read status again before deciding
  whether to launch. Replaying an identical request with the same key returns the
  original queue result.
- On a deployed site use `status` for verification. Run launch tests with a
  synthetic audience and fake Relay in an isolated test database.

## 7. Newsletter consent sync to Relay

- `newsletter_consent` is stored on each `EventRegistration` row and pushed to Relay
  (audience `dtc`, client `dtc-website`, tags `consent-site` and
  `consent-event-registration`) once the seat is confirmed: at once for a signed-in
  registration, after the emailed link is clicked for the email form. A pending seat,
  and a registration without consent, are never pushed; nothing here is ever sent to
  Relay as an unsubscribe. A failed push is a retried `event_registrants.newsletter_contacts`
  job, logged and alerted as `newsletter_contacts_failed` with the registration id
  (`_docs/architecture/email-audience-merge.md`, "Site → Relay pushes").
- Imported registrations are not pushed; they reach Relay through the audience merge.
- To export consenting subscribers by hand (for example for an import elsewhere):
  ```bash
  dtc events export-registrants <event> --newsletter-only --output .tmp/newsletter.csv
  ```

---

## 8. Host for announcements

- Share the returned `public_url` on **`https://datatalks.club`**. Event links have the form `https://datatalks.club/events/<public_id>/<slug>`.

---

## 9. Existing Luma events and new listings

- Already-published Luma event links stay valid on Luma until those events happen. Do not delete or break them.
- Historical Luma events and past registrations are imported by Developer using `scripts/prod/import_events.py` and `scripts/prod/import_event_registrants.py`.
- Publish new podcasts, webinars, workshops and other public events with `dtc events create`. Use the returned `public_url` for registration wherever the event is promoted. If the CLI or site blocks publication, record the error in the owning DataOps task and resume publication once the issue is resolved.

---

## 10. Where podcast pages, transcripts, speaker profiles, and `_data/events.yaml` live now

| Legacy source | New location / replacement |
| --- | --- |
| Podcast episode pages | `DataTalksClub/content` (`podcasts/<slug>.yaml`, synced via `dtc-content` webhook) |
| Podcast transcripts | `DataTalksClub/content` (`podcasts/transcripts/<slug>.yaml`, synced via `dtc-content` webhook) |
| Speaker profiles (`/people/<short>.html`) | `DataTalksClub/content` (`people/<short>.md`, `images/authors/`, synced by the Content Sync workflow, source `dtc-content`); `dtc events speakers create` only when a registry record is separately needed (legacy `_people/` in `datatalksclub.github.io` is read-only history) |
| `_data/events.yaml` + Luma scraping (no longer edited; the old file is frozen at 2026-11-25) | Website database via `dtc events list --upcoming --limit 200 --format json` (update `week_sources.py` / `week_sources.rb` to read this instead of `_data/events.yaml`) |

---

## 11. DataOps event creation

The DataOps integration can submit `dataops_card_id` as a Card UUID on the final
`POST /api/v1/admin/events` request. It uses a service credential with
`events.manage.create`. Banner staging stays the same and uses its own upload ID.

A repeated create for that Card returns the same event ID without requiring
another picture. The response includes the public ID, public URL and current
status. Credentials with `events.manage.detail` also receive full event detail.
The pictures DataOps posts elsewhere come from the site: after the create (and
after a Card change of title, speakers or date) call `POST
/api/v1/admin/events/<id>/pictures` (section 3) and use the returned variants.
The Card banners DataOps renders from its own Figma template bundle are the old
style; the site no longer shows a stored picture on its cards, but the one sent
on create is still the `og:image` until the pictures call replaces it.
Use the event ID for `PATCH` when the Card changes. For a Card already linked to a published event, look up the numeric
public ID with `GET /api/v1/admin/events?public_id=...`. If the website event
was merged, a retired identity returns 409 and the Card needs to be explicitly
linked to the correct current event.

---

## 12. Canonical confirmed-status contract (Website vs DataOps)

- **Website (`DataTalksClub/website`)** owns public event publication and registration readiness: stored statuses are `draft`, `published`, `cancelled`, and `archived`; published events derive `upcoming`, `in_progress`, and `past` from `start_datetime`/`end_datetime`. Website has no `proposed` status.
- **DataOps (`DataTalksClub/dataops`)** owns scheduling/hold confirmation state: calendar hold `status` (`proposed` -> `approved` -> `released`), `podcastEpisodes.recordingEventStatus`, and `calendar-items` `timeStatus` (`proposed` vs `confirmed`), which newsletter readiness checks read.
- **Confirmed-status contract:**
  - Only confirmed holds/episodes (`hold.status == "approved"` / `recordingEventStatus == "approved"` -> `timeStatus == "confirmed"`) are eligible for newsletter event inclusion. Never treat all `proposed` events as `confirmed`.
  - A `reschedule` transition in DataOps returns a hold and `recordingEventStatus` to `proposed` until `approve` (or calendar-accept auto-approval) completes.
  - When a future event is already published on `datatalks.club` (`upcoming`) and `announced` on its DataOps Card while its DataOps hold/episode remains `proposed` (for example due to a pending/deferred `reschedule` operation), **DataOps** owns reconciling/approving that hold/episode.

## 8. Course catalogue fields and cohort project links

Course facts are database-owned; change them with `dtc`, never in code. The
`/courses` card line under the title is the family's `outcome` (the same value
`course.yaml` `outcome` carries); the facts line is level, `duration_weeks` and format.

```bash
dtc courses catalog [--missing-outcome] [--format json|table]   # every family
dtc courses show <family-slug>
dtc courses update <family-slug> --outcome "..." [--description "..."] \
    [--level beginner|experienced] [--duration-weeks N|none] [--tools "a,b"] \
    [--topic ...] [--hours-per-week ...] [--project "..."] [--fits "a,b"]
dtc courses project-show <family-slug> <cohort-identifier|slug> <project-slug>
dtc courses project-update <family-slug> <cohort> <project-slug> \
    --instructions-url https://github.com/... [--summary "..."]
```

`update` changes only the flags you pass. Scopes: `courses.catalog.{list,read,update}`
and `courses.project.{read,update}` (Django `courses.view_course`/`change_course`,
`view_project`/`change_project`); device login grants them to an approver holding
those permissions.
## Project gallery descriptions and tags

`dtc projects enrichment get|set|import|missing` reads and writes a submitted
repository's gallery description and tags, with no model calls. Usage,
validation and the protected-row rule: `project-enrichment.md` section 0a.
`dtc projects facets queue|show|import|vocab` manages the filterable facets
(section 0c there).

## Resource landing pages and delivery

Install or refresh the CLI from the website repository, then use a device credential
with resource read and update access.

```bash
uv tool install --reinstall "git+https://github.com/DataTalksClub/website#subdirectory=dtc_cli"
dtc resources list
dtc resources show data-engineering-roadmap-tracker
dtc resources update data-engineering-roadmap-tracker \
  --description "Check the skills you have and decide what to learn next." \
  --inside "Practice using NYC taxi data." \
  --target-url "https://example.org/tracker.pdf" --dry-run
```

Omit `--dry-run` to apply the edit. Pass `--from-json settings.json` or pipe JSON
into `--from-json -` to edit several fields. Use `null` to restore a field's
source default. Give `--course-slug ""` to remove the optional course offer,
or `--target-url ""` to use the site's printable PDF. A custom destination can be a
website path beginning with `/` or an HTTP(S) URL. The delivery link still
requires a confirmed address. The CLI writes website settings independently
of the printable content, so they persist when the worksheet is synced.
