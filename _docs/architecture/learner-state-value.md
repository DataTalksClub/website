# Per-learner state value (intake 4f405218)

Follow-up of intake 8885c3d4 (learner pages, 10 Dec 2026) and 2a615bbd.
Reviewed against the code on 2026-12-13 before building; the implementation
is `courses/services/learner_state.py`.

## Goal

One per-learner value, read by the course (family) page
(`/courses/<course>`), the cohort page, lesson pages and the homework pages,
so a signed-in render reads the learner's own rows once from the shared cache
instead of 5-7 separate statements. Measured warm baselines (test env,
`ANONYMOUS_PAGE_CACHE_ENABLED` on, app statements excluding the page-cache
table): cohort page 9 (11 with session/auth), family page 7. Targets: course
page at most 4 statements, cohort page at most 5.

## What the value holds

One entry per user in the default cache (Redis; locmem in tests), TTL 60 s
(the backstop). Plain data only (frozen dataclass snapshots, no model
instances: a snapshot can never be saved back, so a missed mutation site
fails loudly instead of writing stale rows).

- **enrollments**: `id, course_id, family_id, delivery_mode, visible, year,
  identifier, start_date, end_date, finished, total_score, certificate_url,
  disable_learning_in_public` (consumed: `_course_enrollment_progress`,
  `_running_enrollment_cohort`, `_enrolled_in`, cross-sell, member-state
  checks, `practice_notice`, `resolve_delivery_context`,
  `learning_in_public_disabled`).
- **registrations** (by user id and by normalized email, exactly the
  `viewer_registrations` population): `id, user_id, campaign_id, course_id,
  course_slug, course_title, course_identifier, course_requires_approval,
  family_slug, campaign_slug, campaign_title, campaign_current_course_id,
  campaign_requires_approval, status, email_confirmed, email,
  email_normalized, accepted_newsletter, referred_by_id, created_at, rollover`
  (consumed: registration wall, `_has_course_registration`,
  `_cohort_application_status`, `_family_offer_registration`,
  `user_unconfirmed_registrations` incl. the confirm banner's email, cohort
  and campaign titles and management token, invite checks/URLs, panel state
  incl. the done template's user/rollover/status reads).
  The registration's own cohort slug/identifier/title and its campaign's
  slug/title ride along for link building and display; a rename is at most
  60 s stale (documented).
- **invite_code**: the stored code string or `None`
  (`courses.services.invite_links.stored_invite_code`).
- **slack**: one bool (`cohort_setup.has_joined_or_requested_slack`: workspace
  membership present and unbanned, or a pending/approved/joined application).
- **submissions**: `{homework_id: {id, submitted_at, total_score,
  questions_score, faq_score, learning_in_public_score, homework_link,
  time_spent_lectures, time_spent_homework, problems_comments,
  faq_contribution_url, learning_in_public_links}}` — the score/summary
  fields the course rows, the rail state and the dashboards read.
- **project_submissions**: `{project_id: {id, submitted_at, total_score,
  passed, volunteer_review_only}}`. Review counts
  (`completed_reviews_count`) stay a live query: they change on other
  learners' writes, and only run while a project is peer-reviewing (otherwise
  the join is skipped entirely).
- **answers**: `{submission_id: [{question_id, answer_text, is_correct}]}`.
- **drafts**: `{assignment_key: {answers, final_fields, revision, token}}`.
- **read_units / read_lessons**: unit ids, and shared lessons as
  `{lesson id: module id}` so the rail counts per-module reads with no
  further query. The build keeps only published, non-retired lessons, and
  the rail intersects with the rendered curriculum in memory; an unpublish
  shows a stale check for at most the 60 s TTL.

Deliberately excluded (stay live, one statement each where needed):
confirmed-invitee counts (move on other learners' registrations) and
peer-review counts (move on other learners' reviews). Repo-status flags,
`HomeworkStatistics`, `ProjectEvaluationScore`, `LearnerProfile`,
`home_dismissals` (already on the auth row) and campaign/cohort/curriculum
rows (public, shared-cached elsewhere) are not learner rows and are not held.

## Keys, stamps, and the read path

- `learner-state:user:<pk>` — the user's version stamp.
- `learner-state:email:<normalized>` — the version stamp of the user's current
  normalized email (`"noemail"` literal when the account has no email; never
  bumped).
- Entry: `learner-state:v1:<pk>:<user stamp>:<email stamp>` — pickled snapshots.
- Read: `get_many` both stamps, then `get` the entry. Hit: memoize in
  `core.request_cache` and return. Miss: read the stamps, then read the rows
  (10 statements), then store **only** under the stamps read before the rows
  and only when this request has not written
  (`core.db_router.request_has_written()`); a request that wrote reads its
  rows directly and stores nothing. A re-read of the stamps that moved means
  a concurrent committed write: the rows may predate it, so nothing is
  stored (the entry keyed by the old stamps would be orphaned anyway).
- Replica lag: a safe request that wrote is pinned to the primary by the
  `_dtc_rw` cookie until the standby replays it (`core.db_router`), so its
  next read is current; a cross-user write (referral, review, campaign move)
  bumps the affected learner's stamps (below), so the next read misses and
  rebuilds. The 60 s TTL bounds anything left.
- Every cache failure falls back to live reads (fail-open), exactly like
  `core.ttl_cache` and `member_home_cache`.

## Writers: who bumps which stamp

Bump = replace the stamp now and again on transaction commit
(`versioned_cache.bump_on_write` pattern), so a render that read pre-commit
rows never keeps them. `post_save`/`post_delete` receivers cover every
instance write; every queryset `update()` / `bulk_create` / `bulk_update` /
queryset-`delete()` path below gets an explicit bump call at the write site
(verified per site while building; the regression tests pin each one).

| Row | Instance writes (signals) | Signal-less writes (explicit bump) |
|---|---|---|
| `courses.Enrollment` | `services/enrollment.py` get_or_create; `views/course_enrollment.py` + `views/forms.py` saves; `self_paced` get_or_create/rollover; `mailchimp_course_tag_import`; `identity.py`; `historical_certificate_import` create/save; `certificate_import` save; `enrollment_flags` save; `self_paced` instance `delete()`; queryset-`delete()` cascades (e.g. account reset: `QuerySet.delete()` sends signals) | `leaderboard.py:86` score bulk_update; `certificates.py:286` certificate update; `api/.../enrollment_certificate_delivery.py:11` bulk_update; `cmp_learner_history_import` bulk_update + `Case/When` update; `cmp_certificate_reconciliation:210` bulk_update |
| `courses.CourseRegistration` | all form/flow saves (`registration_form`, `registration_flow` incl. `_confirmed_save`, `self_paced` creates/saves, `registration_confirmation` instance saves, `onboarding/handlers/course.py`, `registration_panel:715`, `invite_links:408` referral attribution) | `self_paced:521,591` updates; `registration_attach:84,110` batch updates; `historical_registration_import:412,438` bulk_create/update; `cmp_registration_referral_import:164` referred_by bulk_update (bumps referred users **and** inviters); `email_verification:236` cascade update; `registration_confirmation:185,238` confirm updates; `run_confirmed_followups` job + `cross_sell.cascade_confirmation` (mechanism verified at build time; bump where they flip rows); `recover_failed_registrations` replays through the flow (instance saves) |
| receiver also bumps | the email stamp of `email_normalized`, and — when `referred_by_id` is set — the inviter's user stamp (joined counts are read live, but the inviter's panel state must refresh) | an address change is a `User` save (bumps the user stamp); a registration created by email before the account exists bumped the email stamp at creation, so the new account's first read misses and picks the row up |
| `courses.InviteCode` | `invite_links:145` mint | `invite_links:180` backfill bulk_create (`create_missing_invite_codes`) |
| `courses.Submission` | `homework_submission` create; `scoring_import:589` update_or_create | `scoring.py:99` score bulk_update; `enrollment_flags:39` opt-out bulk_update; `scoring_import:596` answer-delete + `:597` answer bulk_create (bumps the submission's student) |
| `courses.Answer` | `studio_courses` update_or_create; staff edits | `scoring.py:110` correctness bulk_update; `homework_submission:82` answer upsert bulk_create (bumps the submission's student); receiver resolves the student via the submission (one indexed lookup, fail-open) |
| `courses.ProjectSubmission` | creates/saves (`project_eval_actions`, `project_form_adapter`, `scoring_import:672`, `project_submission_edit` read + instance `delete()`) | `project_scoring:59` score bulk_update; `enrollment_flags:59` opt-out bulk_update. Repo-status sweeps (`repo_availability:281`, `project_repo_status_admin:109`, `flag_invalid...:32-33`, `import_legacy_project_url_repair:230`) flip flags the value does not hold: no bump |
| `courses.UnitReadState` | `unit_read_state` get_or_create (mark read) | `unit_read_state:31` mark-unread queryset `delete()` (bump in the service) |
| `courses.SharedLessonReadState` | `migrate_shared_curriculum:272` backfill get_or_create; receiver connected although no runtime toggle writes it today | none found |
| `HomeworkDraft` (community_base) | `get_or_seed_draft` get_or_create; `curriculum_import:1809` key-remap save; `submit_draft` instance `delete()` | `services._save:132` revision-guarded `update()` via `save_answer`/`save_final_fields`: bumped at the 4 site call sites (`module_homework:745,756,771,920`); `clear_draft` queryset `delete()`: bumped at `homework.py:126` |
| `slack_access.Membership` | `services` get_or_create/saves; `enforcement`, `appeals`, `moderator_decisions`, `reconciliation`, `invitation_delivery`, `enrollment` saves | `roster:164` baseline bulk_create; `monitoring:77` presence bulk_update; `services:709,711` ban-cascade updates; `shared_links:268,283` profile updates; `account_reset:169` test-reset unlink (bumps the pre-update user ids) |
| `slack_access.Application` | `services` create/saves; `appeals`, `enforcement`, `moderator_decisions`, `reconciliation` saves | `shared_links:268,283` profile updates |
| `accounts.User` | save/delete (email change, dismissals, deletion) bump the user stamp | queryset deletes send signals; nothing extra |
| `courses.RegistrationCampaign` | any save (e.g. `locked.save` at `registration_campaigns:367,416`, `update_or_create` in the platform import) bumps **every user registered in the campaign** (one `values_list` query on a rare write) — the value embeds `campaign_current_course_id` and `requires_approval` | `import_shared_course_platform:2046` restores `created_at/updated_at` only (not held): no bump |

Not learner rows, no bump: `PeerReview`/`ProjectEvaluationScore` writes
(review counts are live), `HomeworkStatistics`, CMP content imports (no
learner writes — verified), `CommunityBase` mirrors in
`import_shared_course_platform` (separate tables), dev-only seeds
(`local_project_review_seed:283`, `generate_production_like_*`).

Cross-app receivers (`slack_access`, `HomeworkDraft`, `User`) connect via
`apps.get_model` in `courses.apps` (the `member_home_cache` pattern), so
`courses` keeps no import of `slack_access`. `community_base` is untouched:
draft mutations are bumped at the site call sites, and both consuming
projects' suites run if it ever changes.

## Risks handled in the design

- **Bulk scoring / CMP / registration imports** send no signal: listed above,
  each with its explicit bump (or a documented no-bump with the reason).
- **Read-your-writes**: build-and-store runs only on requests that have not
  written; a request that wrote (or carries the pin) reads live.
- **Replica lag**: stamps are read before the rows; the entry is stored under
  those stamps only; a moved stamp means no store.
- **Email-keyed rows**: every registration write bumps the email stamp;
  user saves bump the user stamp; account creation after an email-keyed
  registration misses once and picks the row up.
- **Memory**: small plain-data snapshots per active learner; Redis is a full
  `allkeys-lru` instance, so evictions are only misses.
