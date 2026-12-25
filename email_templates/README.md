# Email templates

This directory is the source of truth for the DTC transactional mail
purposes. Each file is one purpose: a frontmatter header (`name`, `subject`,
optional `footer_note`) and a markdown body. The file name minus `.md` is the
template key Relay knows; keys match `^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$`.

Bodies and subjects are Django templates. Every template receives
`user_name` (the recipient's name, or `there` when none is on record, so
"Hi {{ user_name }}," always reads as a greeting), `site_name` and `site_url`
from `core.mail_context.resolve_mail_context`, the `MAIL_CONTEXT_RESOLVER`
hook the deliver job runs before any backend, Relay included, sees the
context; plus the purpose-specific context declared per template below. The deploy's
`import_mail_templates` step derives `required_context` from the placeholders
it finds, minus the file's `optional_context` frontmatter list (keys the send
may legitimately leave empty — Relay rejects an empty string for any required
key), upserts the draft into the Relay catalog and publishes a new
version when the file changed since the last mirror — a deploy with unchanged
templates touches nothing, including edits published with the Relay CLI.

The site runs Relay's required-key check itself (`core.mail_required`). Every
code path that records a delivery passes its context through
`checked_context` (`send_package_mail` does it for its callers): in the test
suite a missing or empty required key raises `MailContextError` at the
sender, and in production the delivery is stopped as
`missing_required_context`, with the key named in the dead-work alert,
instead of being sent to a certain HTTP 400.
`core/tests/test_mail_required_context.py` finds every sender in the source
and fails when one bypasses the check. A key that may be empty belongs in
`optional_context`.

These purposes were previously written inside the Datamailer service; this
directory replaced that copy as the thing to edit, and D1.2ca retired the
service itself.

## Editing a body with the Relay CLI (no release)

A file here is the starting copy of its purpose. The text can also be changed
in Relay with the Relay CLI, with no website or Relay release (owner,
intake 3aed1d2b). Use the operator connection and the `dtc-website` client
id (`relay whoami` on that client's own connection prints it):

```bash
relay operator templates show --client-id "$DTC_WEBSITE_CLIENT" --key deadline-reminder > draft.json
# keep name, subject, markdown_body and required_context; edit subject/markdown_body
relay operator templates edit --client-id "$DTC_WEBSITE_CLIENT" --key deadline-reminder --data-file draft.json
relay operator templates preview --client-id "$DTC_WEBSITE_CLIENT" --key deadline-reminder --data-file context.json
relay operator templates publish --client-id "$DTC_WEBSITE_CLIENT" --key deadline-reminder --confirm
relay operator templates versions --client-id "$DTC_WEBSITE_CLIENT" --key deadline-reminder
```

Within five minutes the worker's `core.mail-template-versions` schedule pins
the published version for every **new** delivery of that purpose (run
`manage.py refresh_mail_template_versions` to apply it at once and list the
purposes that use a CLI version). Then:

- **Pending mail is unchanged.** A delivery stores its version when it is
  queued; it, its retries and an idempotent replay render that same,
  immutable Relay version.
- **Context must stay compatible.** A published version is used only when its
  `required_context` names nothing beyond the file's own list (the table
  below). One that needs more would fail every send, so it is skipped with a
  `mail_template_version_incompatible` warning and new sends keep the newest
  compatible version. Removing a name is fine.
- **A deploy keeps the edit.** `import_mail_templates` publishes a file only
  when it changed since the last mirror (`core.MailTemplatePublication`
  records its digest and the version carrying it), so a release that does
  not touch the file leaves Relay's draft and versions alone. A release that
  changes the file publishes it over the CLI text, which is how required
  context changes ship; CLI versions older than that are never pinned again.
  Copy a CLI edit you want to keep into the file in that release.
- **Rollback.** Publish the earlier text again with the CLI (versions are
  immutable, so this makes a new version), or return to the shipped file with
  `manage.py import_mail_templates --restore <key>`.
- An unpublished CLI draft is never sent and a deploy does not overwrite it.
- `slack-pending-reminder` previews and approves the file's copy, so edit
  that one here rather than with the CLI.

The shared layout around every body is a separate Relay layout row, edited
with `relay layout` (Relay `docs/email-layouts.md`).

**Call-to-action button.** A line of its own written as
`[Confirm your email]({{ confirm_url }}){: .button}` becomes the one shared,
table-based button with inline styles (`core.mail_templates.expand_buttons`),
both in the Relay catalog draft and in the package renderer. Use it for the
one required action of a mail (confirmations, verification); every other link
stays a plain link.

**One design (owner, 2026-12-11).** Every mail is plain text: no bold, no
headings, no em or en dashes. A double opt-in mail carries the one inbox
paragraph (Spam, Promotions, a short reply like "Looking forward to learning",
then "Only the button confirms your email"). A mail to a learner ends with the
same two-line sign-off, `Best,<br>` and `The {{ site_name }} team`; Alexey
signs the Academy, course-download and survey tree mails himself, and the operator-only
mails sign nothing. `core.tests.test_mail_templates.OneMailDesignTests` keeps
all of it. The shell (`templates/community_base/mail/email.html`) has no
copyright line; the Relay `dtc-website` layout is a port of that file, so the
inbox shows the same only once Relay's copy gets the same edit.

| Key | Purpose | Extra context |
|---|---|---|
| `academy-signup-confirm` | Double opt-in for an Academy form (`academy.signups`): the program waitlist, the syllabus by email, or a session's recording. The only mail an unconfirmed Academy address gets | `request_title` (`the AI Engineering waitlist`, `the Agentic Engineering syllabus`, `the recording of <session>`), `confirm_url` |
| `academy-syllabus` | The full syllabus link, sent when a syllabus request is confirmed; English or German | `program_name`, `syllabus_url` (signed, expires after 7 days); `lang` (block-tag-only: `de` selects the German text) |
| `academy-recording` | A free session's recording, sent by an operator (`manage.py send_academy_recording`) to confirmed recording requests and confirmed seats of that session's event | `session_title`, `recording_url`, `sessions_url`; `materials_url` (optional) |
| `registration-digest-operator` | Daily counts-only digest from 09:00 Berlin when there are new registrations or applications pending more than two days. The overdue section links each review queue and reports the oldest application's age. | `digest_date`, `total_count`, `confirmed_count`, `unconfirmed_count`, `registration_count_label`, `period_label`, `digest_courses` (list of `title`, `total_count`, `confirmed_count`, `unconfirmed_count`, `review_url` and `pending_review_label`), `overdue_days`, `overdue_applications` (list of `title`, `count_label`, `oldest_age_label` and `review_url`), optional `recipient_name` |
| `application-approved` | Applicant accepted after operator review | `applicant_email`, `course_title`, `course_url` |
| `application-rejected` | Applicant not offered a place after operator review or because the GenMedia cohort is full | `course_title`, optional `cohort_full_message` |
| `deadline-reminder` | One reminder per due item, for the learners who still miss it, as one Relay batch: homework, project submission and required peer reviews at their checkpoints from the scheduled reminder worker (`courses.services.deadline_reminders`), or from `manage.py send_deadline_reminders`. Both build the context in `courses.deadline_reminder_payloads` and check once more, right before the batch leaves, that each member still misses the work and still accepts deadline reminders | `email_subject`, `intro_text`, `deadline` (per recipient: the subject line, the sentence naming the work, and the deadline in the learner's timezone), `action_text`, `action_url` (the homework, project or peer-review page where the work is done); the batch also carries `course_title`, `course_url`, `item_title` and `item_type`, which the wording before 2026-12-15 read |
| `course-registration-confirmation` | Registration accepted for a course (double opt-in: the learner MUST click the confirmation link) | `course_title`, `course_url`, `confirmation_url` (required); `start_date`, `verify_email_prompt` (optional: empty unless a start date is announced / the registering account's email still needs verifying); `requires_approval` (block-tag-only flag: when true the body adds the "awaiting review, we will email you after review" paragraph instead of implying acceptance); `notify_only` (block-tag-only flag: MediaGen's next-edition sign-up, sent while its campaign promotes no cohort -- `registration_flow.notify_only_sign_up` -- reads as interest in the next cohort, with no date and no review promised) |
| `course-registration-pending` | A new visitor's one-form registration or application waits for this link: confirming the address creates the account and the registration (`courses.services.registration_flow`); the link carries only an opaque token and works on any device | `course_title`, `confirm_url`; `start_date` (optional); `requires_approval` (block-tag-only flag: "apply" wording); `notify_only` (block-tag-only flag: MediaGen's next-edition sign-up, see `course-registration-confirmation`) |
| `course-registration-claim` | A signed-in learner asked to move the registrations made with this address to their account (`courses.services.registration_claim`); the link carries only an opaque token and works only for the account that asked | `confirm_url`, `account_hint` (the asking account's masked address) |
| `course-registered` | "You're registered" (or "your application is in"), sent once when a registration is confirmed as it is created: a member with a verified address, a new visitor's onboarding confirm click (issue #670), or an older new-visitor link. It is the one follow-up of a course signup, so it carries the **Join DataTalks.Club Slack** button | `course_title`, `course_url`, `slack_url` (the DTC Slack request page); `start_date` (optional); `requires_approval` (block-tag-only flag); `notify_only` (block-tag-only flag: MediaGen's next-edition sign-up, see `course-registration-confirmation`) |
| `course-registered-self-paced` | The self-paced variant of `course-registered`: a "next cohort" registration (no live cohort, `courses.services.self_paced`) that started self-paced. Says the work is practice only until a live cohort starts, and whether the learner moves into the next cohort; carries the Slack button like `course-registered` | `course_title`, `start_url` (the first module), `slack_url`; `rollover` (block-tag-only flag: the "next cohort" box was kept); `teach_out` (block-tag-only flag: MediaGen's self-paced start while its live cohort is still running after registration closed -- `self_paced.is_teaching_out` -- begins beside that cohort and promises no move into the next one) |
| `course-cohort-announced` | The rollover email: a campaign opened a new cohort and moved this confirmed "next cohort" registration into it (`courses.services.self_paced.run_rollover`), once per registration and cohort. An application campaign files an application instead | `course_title`, `cohort_year`, `course_url`, `stay_self_paced_url` (signed "Stay self-paced" page, 90 days); `start_date` (optional); `requires_approval` (block-tag-only flag) |
| `course-registration-recovered` | One-off apology after the 2026-12-06/07 confirm-link bug (NotSupportedError on POST /courses/register/finish/): the registration was completed server-side (`manage.py recover_failed_registrations`) and this mail says so, instead of the usual "you're registered" | `course_title`, `course_url`; `start_date` (optional); `requires_approval` (block-tag-only flag) |
| `event-registration-verify` | Confirm an event registration made with the email form (double opt-in: the seat is confirmed only by the link) | `event_title`, `event_url`, `verify_url` |
| `event-registration-confirmed` | "You're registered", sent once per seat when it becomes confirmed on the site (one-click signed-in registration, the onboarding confirm click of issue #670, or an older emailed confirmation link). Never for an imported seat (`event_registrants.registrant_mail`). It is the one follow-up of an event signup, so it carries the **Join DataTalks.Club Slack** button | `event_title`, `event_when` (date and time in the registrant's timezone, else Berlin), `event_url`, `calendar_url` (Google Calendar "add" link), `slack_url` (the DTC Slack request page); `join_url` (optional: the private Zoom link, only for a Zoom event). The send also carries the ICS calendar invite as the MIME `calendar_alternative` (`METHOD:REQUEST`, stable per-event UID, `events.calendar_invite`) |
| `event-reminder` | Reminder before an event at each of its reminder intervals (default `24h,20m`; `dtc events reminders`), to confirmed, non-imported seats; planned by the `event_registrants.plan_reminders` job every five minutes | as `event-registration-confirmed`, plus `starts_in` (`tomorrow`, `in 1 hour`, `in 20 minutes`) |
| `event-launch` | One transactional batch from Studio when an operator saves a YouTube stream, for confirmed seats and eligible learners in the linked cohort | `event_title`, `stream_url`, `qna_url`, `event_url` |
| `event-stream-calendar-update` | A transactional update when a YouTube link is prepared or replaced, for existing confirmed seats. Carries the registration invite's UID and a higher SEQUENCE as a `METHOD:REQUEST` calendar MIME part. | `event_title`, `stream_url` |
| `series-registration-confirmed` | Confirms a standing event series registration and links to the series | `series_name`, `series_url` |
| `series-session-added` | Confirms a seat for a newly added session in a series the member registered for | `series_name`, `event_title`, `event_when`, `event_url` |
| `cohort-session-invitation` | Invites an approved, email-confirmed member of a linked course cohort to a new session | `cohort_name`, `event_title`, `event_when`, `event_url` |
| `service_announcement` | A Studio service announcement (community-base `mail.announcements`, Studio **Send announcement** on an event, a series or a course cohort) to everyone registered: confirmed or attended event seats, or enrolled and approved, email-confirmed course registrations, one per address. Submitted to Relay as one transactional batch in the `dtc`/`dtc-website` scope; the operator previews the exact text and recipient count before sending | `subject`, `body` (the operator's Markdown) |
| `account-verify-email` | Confirm the address of a new email + password account (allauth `email_confirmation[_signup]`; a password login is refused until confirmed) | `verify_url` |
| `course-interest-confirm` | Double opt-in for the optional DataTalks.Club Weekly signup beside a course's printable download (`accounts.services.course_interest`); the link opens a page whose button subscribes the address in Relay `dtc`/`dtc-newsletter` with the `course-interest-<course slug>` tag, unless Relay holds an opt-out. The only mail the form sends | `course_title` (empty for a download without a course), `download_title`, `confirm_url` |
| `newsletter-confirm` | Double opt-in for course and community emails after a social signup ticked the onboarding box; only the link activates the subscription (`accounts.services.newsletter_consent`) | `confirm_url` |
| `onboarding-verify` | The onboarding engine's one verification email (`onboarding.services`, issue #670): a visitor (or a member whose address is not verified yet) asked to join Slack, subscribe to the newsletter, register for an event or a course, or get a worksheet; the link opens a page whose one button completes it. The link carries only an opaque token and works on any device for 7 days | `action_title` (`join DataTalks.Club Slack`, `subscribe to the DataTalks.Club newsletter`, `register for <event>`, `register for <course>` / `apply for <course>`, `get <worksheet>`), `confirm_url` |
| `onboarding-completed` | The one follow-up after an onboarding action whose domain sends no confirmation of its own: the Slack request, and a worksheet (its signed file link). Confirms the result and carries the **Join DataTalks.Club Slack** button, which opens the DTC request page (`/community/slack/`) and never a Slack URL or an approval. An event or course signup gets its own `event-registration-confirmed` / `course-registered` instead, and the newsletter Relay's welcome, so each signup gets exactly one email | `result_message`, `slack_url`; `result_url`, `result_label` (optional: the result link, e.g. `Download the worksheet`; empty for the Slack request, where the button is the only call to action); `slack_request` (block-tag-only flag: the action was the Slack request itself) |
| `ops-alert` | Ops-channel alert, sent only to `OPS_ALERT_EMAIL` (the shared ops bot mailbox, never a person) by `accounts.services.newsletter_sync_health` when the newsletter sync stops: a push job failed or pending for over 30 minutes, opted-in addresses older than 24 hours not on the Weekly list, or no recent reconciliation run | `alert_kind`, `alert_summary` (counts only, never addresses) |
| `ops-mail-canary` | Hourly large-payload mail canary (`core.mail_canary`), sent only to the ops mailbox (`OPS_ALERT_EMAIL`, or `MAIL_CANARY_RECIPIENT`; never a person) and only where `MAIL_CANARY_ENABLED` (production). Its request is deliberately above 16 KB so a Relay edge that refuses large requests from the production host is noticed within the hour | `canary_id` (the UTC hour, `2026121900`), `canary_padding` (filler text) |
| `survey-tree` | Survey thank-you for a signed-in member who requested a certificate or opted into the newsletter. Includes tree sharing links, the requested private PDF, and an account-only edit link. A pending newsletter subscription includes its confirmation button | `survey_title`, `tree_page_url`, `tree_square_url`; optional `confirm_url`, `confirm_note`, `greeting_name`, `certificate_url`, `certificate_image_url`, `edit_url` |
| `account-password-reset` | Forgot-password link (allauth `password_reset_key`); also how an account without a password sets its first one | `reset_url` |
| `account-already-exists` | Sent instead of creating a second account when someone signs up with an address that already has one (no enumeration on the page) | `login_url`, `reset_url` |
| `account-password-changed` | Notice after a password is set, changed or reset (allauth `password_set` / `password_changed` / `password_reset`) | `password_action` (`set`, `changed` or `reset`), `reset_url` |
| `enrollment-confirmation` | Enrollment confirmed in a cohort | `course_title`, `course_url`, `cohort_name` |
| `certificate-ready` | Completion certificate is available | `course_title`, `certificate_url` |
| `slack-access` | The DataTalks.Club Slack invitation, sent once when staff approve a Slack request (`slack_access.services.review`). The button is the account-bound DTC invite (opaque token only; valid 24 hours, the same invite as on the request page): confirming it asks for the invitation Slack emails to that address, sent by an operator by hand. It never leads to Slack | `invite_url`, `expires_at` (UTC text), `request_url` |
| `slack-application-decision` | A saved moderator correction, rejection, or confirmation of existing Slack membership | `outcome`, `details`, `next_step`, `request_url` |
| `slack-join-suspended` | Sent once when join enforcement (#670) records Moderator's confirmed Slack deactivation of a member who joined before their request was approved (`slack_access.enforcement`), to the matched account's verified address; never before that result is recorded, and never without a matched DTC account | `appeal_url` |
| `slack-pending-reminder` | One transactional follow-up to pending applicants who still need evidence. The owner approves the published preview and the operator explicitly runs `manage.py slack_pending_reminder`. | `request_url` (the canonical Slack request page) |
| `slack-appeal-approved` | Sent once after an approved join-flow appeal, when Moderator confirms the same Slack account is active again (`slack_access.enforcement`) | `request_url` (the appeal page) |
| `slack-appeal-declined` | Sent once when staff decline a join-flow appeal (`slack_access.appeals.decide`) | `request_url` (the appeal page) |
| `homework-submission-confirmation` | Homework submission saved | `homework_title`, `intro_text`, `update_text`, `update_link_text`, `update_url`, `submitted_fields_text`, `submitted_answers_text` |
| `project-submission-confirmation` | Project submission saved, with until when it can change and the peer review that follows (dates in the learner's timezone, read from `courses.services.project_timeline`) | `project_title`, `intro_text`, `update_text`, `update_link_text`, `update_url`; `submitted_fields_text`, `next_steps_text`, `reviews_link_text`, `reviews_url` (optional: a delivery queued before the peer-review step was added carries none of the last three) |
| `homework-score-notification` | Homework score published | `course_title`, `homework_title`, `total_score`, `questions_score`, `learning_in_public_score`, `faq_score`, `scores_url`, `leaderboard_url`, `course_url` |
| `project-score-notification` | Project score published | `course_title`, `project_title`, `total_score`, the five score components, `github_link`, `commit_id`, `scores_url`, `project_url`, `leaderboard_url`, `course_url` |
| `peer-review-assignment` | Peer review opened for a submitted project | `project_title`, `intro_text`, `submitted_at`, `deadline_summary`, `number_of_peers_to_evaluate`, `assigned_reviews` (list of `review_id`, `eval_url`, `submission_github_link`), `evaluations_url` |
