# 04 - Course-platform adoption and Course → Cohort model

Status: draft

The existing course-management platform is adopted, not reimplemented. Its Django applications,
migrations, business logic, views/forms, API compatibility code, communication behavior, and tests
are copied into this repository at a recorded source commit and evolved in place. Copied
Copied Datamailer behavior was preserved for characterization only; D1.2ca and D1.2cb removed
the client, its surfaces and its storage, so no dispatch, requeue, immediate-send or callback
path exists any more.

The current `Course` model is a dated delivery. The minimal structural change is to introduce a reusable parent `Course` and rename/evolve the existing edition record into `Cohort`. Homework, projects, rubrics, submissions, grading, and related operational behavior remain cohort-owned, matching today's semantics.

## Adoption baseline

At implementation start:

1. Record the exact clean source commit from `DataTalksClub/course-management-platform`.
2. Copy the maintained Django source, migrations, templates/static files, management commands, API compatibility code, and tests into this repository. Exclude local databases, secrets, build output, deployment state, notebooks unless needed, and unrelated temporary files.
3. Preserve Django app labels and migration history so the existing database can be migrated rather than exported into a greenfield schema unnecessarily.
4. Mount the existing course routes in the unified project and make the complete copied test suite pass before behavior changes.
5. Record source provenance and a repeatable file manifest so later upstream changes can be compared during the transition window.

The characterization baseline currently contains about 760 Django test methods and 48 end-to-end test methods. These tests are an asset to retain, not a reason to restate the behavior from scratch.

## Reuse policy

Reuse and refactor in place:

- learner registration/authentication/profile behavior;
- enrollment and public-display preferences;
- homework/question/answer/submission validation and scoring;
- projects, criteria, peer assignment/review, voting, scoring, results, and statistics;
- leaderboards, score breakdown, complaints, graduates, certificates, calendars, dashboards, and historical Wrapped data;
- registration campaigns and communication context;
- the Relay-backed email boundary, which the copied Datamailer outbox/audit data fed into until
  D1.2cb dropped it;
- current public/data API serializers and paths as compatibility adapters;
- `cadmin` workflows as the complete operational requirement set;
- existing migrations and fixtures.

Change deliberately:

- `Course`-as-edition becomes `Cohort` belonging to reusable `Course`;
- global `is_staff` becomes explicit site/course/cohort capabilities;
- plaintext unscoped API tokens become hashed/scoped/expiring principals;
- `cadmin` operations move behind shared services exposed by Studio and admin API; the copied
  Datamailer surfaces are removed rather than adapted;
- long scoring, exports, communications, and repairs become durable operations/jobs where needed;
- synchronous arbitrary URL validation is removed from request paths;
- ordinary destructive deletion becomes archive/cancel/protect;
- process-local cache assumptions become database/shared invalidation.

Do not replace proven scoring, peer-review, or submission logic merely to make it look like the new site's code. First wrap it with characterization tests and services; refactor only when required by the model/authorization/API boundary.

## Target model

```mermaid
erDiagram
    COURSE ||--o{ COHORT : runs
    COHORT ||--o{ HOMEWORK : contains
    HOMEWORK ||--o{ QUESTION : asks
    COHORT ||--o{ PROJECT : contains
    COHORT ||--o{ CURRICULUM_MODULE : contains
    CURRICULUM_MODULE ||--o{ CURRICULUM_UNIT : contains
    CURRICULUM_MODULE ||--|| HOMEWORK : terminates
    COHORT ||--o{ CURRICULUM_FLOW_ITEM : orders
    CURRICULUM_FLOW_ITEM }o--|| CURRICULUM_MODULE : places
    CURRICULUM_FLOW_ITEM }o--|| PROJECT : places
    PROJECT ||--o{ PROJECT_CRITERION : uses
    REVIEW_CRITERION ||--o{ PROJECT_CRITERION : assigned
    COHORT ||--o{ ENROLLMENT : enrolls
    ENROLLMENT ||--o{ HOMEWORK_SUBMISSION : submits
    ENROLLMENT ||--o{ PROJECT_SUBMISSION : submits
    PROJECT_SUBMISSION ||--o{ PEER_REVIEW : receives
    ENROLLMENT ||--o{ CERTIFICATE : earns
```

### Course

New reusable family record:

- UUID and stable family slug;
- title, descriptions, branding, repository/docs/FAQ links, hashtag, and public state;
- default public/registration metadata that cohorts may explicitly override;
- ordered public people relationships and course-scoped staff assignments;
- no learner enrollment, submissions, score, start/end, or finished flag.

### Cohort

The evolved current `Course` edition:

- UUID plus retained legacy numeric ID mapping;
- course foreign key and globally unique legacy cohort slug/label;
- stable public `identifier` scoped to the parent Course; it is slug-like and may be
  numeric (`2026`) or descriptive (`spring-2026`). The `year` field remains schedule/display
  metadata and is not the route identity;
- start/end, timezone, registration window, visibility, and lifecycle;
- current scoring thresholds, completion settings, feature flags, links, and calendar namespace;
- cohort teaching team and communication settings;
- existing homework, projects, criteria, registration snapshots, enrollments, submissions, scores, and statistics.

Lifecycle: `draft -> registration_open -> active -> grading -> completed -> archived`, with `cancelled` available before completion. Existing `visible`, `finished`, and assignment states are mapped without silently changing behavior.

### Curriculum ownership

Homework, questions, projects, and the curriculum presentation remain Cohort-owned. A Cohort
explicitly selects one of three presentations through `curriculum_format`:

- `legacy` preserves the established Homework table followed by the separate Projects table;
- `modules` adds ordered Cohort-owned Modules and title/slug/link Units. Each Module ends in one
  terminal Homework, while Projects are top-level ordered flow entries placed between Modules;
- `shared` references the Course's one current shared curriculum graph (below). A shared-format
  Cohort stores placement rows only.

The migration and application default is `legacy`; existing Cohorts are not inferred or converted
from their content. A reviewed explicit allow-list may opt selected existing Cohorts into `modules`,
and new Cohorts choose their format at creation. All three formats may coexist under one reusable
Course.
Legacy Cohorts do not publish module rows, and module pages render one deterministic flow with no
second Projects section. Existing Homework, Project, submission, review, scoring, and result
destinations remain unchanged.

### Public course syllabus

Either version of `course.yaml` accepts a top-level `syllabus` list in teaching order.
Each entry requires a published `title` and may include a short `summary` from the course
materials. The optional `slug` identifies an existing module or legacy homework for its
material link and deadlines. Use `project` with an existing attempt slug to attach that
project's links and submission schedule. A title alone is valid for a published topic without
a platform record.

The course-repository importer stores the list on the Course. The public course family
and certificate use that order and copy, including for legacy cohorts. A missing or empty
list restores the existing curriculum and homework-based display.

### Shared current curriculum (added 2026-09-07)

Each Course owns exactly one current curriculum graph, imported from a schema-2 course repository:

- `SharedCurriculum` is the one current graph per Course. It is not a version selector; there is
  no public release/version selector and no historical lesson viewer anywhere in this contract. A
  replaced import may remain as inactive database rows for rollback/audit, but no route selects it.
- `SharedModule`/`SharedLesson` store the numbered slug, title, position, source Markdown,
  sanitized HTML, video URL, declared code sources, publication/retirement state, and complete
  source provenance. Stable source content IDs are the identity; positions and titles may change
  only through an explicit import/alias check. A module `README.md` may be imported into a separate
  overview field; it is never a lesson and never a fallback for a missing lesson.
- `CohortSharedModule` is a Cohort's delivery placement of one shared module: position plus an
  optional terminal-homework binding by stable IDs. A placement never references a module or
  homework from another course or cohort, and a self-paced placement has no homework. Shared
  lessons reach a cohort's assignment only through this explicit mapping — never by matching
  numbers, titles, or slugs.
- `SharedLessonReadState` keeps one read marker per user and shared lesson; the migration copies
  the earliest read timestamp per stable source content ID from old `UnitReadState` rows. Old
  `Unit`/`UnitReadState` rows remain during the rollback/audit window and are not used by shared
  public reads after cutover.

Cohort discriminator fields: `delivery_mode` is exactly `live` or `self_paced` (existing rows
default `live`); `curriculum_source` is exactly `current` or `github_archive` (existing rows
default `current` while their legacy/module format remains supported). `delivery_mode` is never
overloaded with an archive value.

`curriculum_source=github_archive` declares a materially different older curriculum (for example
LLM Zoomcamp 2025) that stays complete in GitHub under `cohorts/<identifier>/` with its code,
assets, and links. The website stores the archive notice path plus the derived immutable GitHub
URL (validated HTTPS repository + full incoming commit SHA + notice path, `blob/<sha>/<path>` for
a Markdown notice, `tree/<sha>/<path>` for a directory) and may render an archive notice and that
exact link. It never parses or renders historical lesson bodies or assets as a website revision,
never imports archive descendants into current rows, and a closed/archive cohort never redirects
to a newer assignment.

Self-paced phase one (see `open-decisions.md` §3): reading, shared read progress, and clearly
ungraded practice only. No deadline, leaderboard, peer review, score, certificate, or annual
schedule is invented for a self-paced delivery, and no shared lesson is copied per delivery.

Current relative images and code files of shared lessons are imported into managed storage with
database rows and stable public paths; a shared lesson page resolves assets through the database,
never a mutable GitHub branch URL and never a request-time GitHub fetch. Absolute external HTTPS
references stay external.

Review criterion definitions are independent records. Ordered Project-to-criterion assignments are
the source of truth for a Project's rubric; one definition may be assigned to multiple Projects in
the same Cohort, while each Project may have a different ordered set. The migration backfills each
Project from the legacy Cohort criteria in deterministic order and retains unlinked legacy criteria
for audit. No consumer may reconstruct a rubric by taking every criterion in a Cohort.

A “duplicate cohort” service copies the selected format, Module/Unit/flow structure, Projects,
criterion definitions, and Project-to-criterion assignments while preserving sharing inside the
duplicate. Learners and lifecycle history are not copied, and copied curriculum has no links back
to the source Cohort. Versioned/historical curriculum copies remain out of scope: the one current
shared graph (above) is referenced, never duplicated, by a duplicate cohort.

### Enrollment and certificates

- Enrollment becomes unique by learner and cohort.
- A learner may join multiple cohorts of one course without collision.
- Existing leaderboard name/visibility, certificate name, score rollups, learning-in-public controls, and timestamps remain cohort-specific.
- Certificate becomes an explicit cohort-scoped record with issued/revoked/version state while retaining legacy certificate URLs.
- Learner is derived consistently from enrollment; migration audits duplicated student/enrollment fields before new constraints are enforced.

### Registration

- A reusable registration campaign may belong to a Course.
- A registration window targets exactly one Cohort.
- A new registration requires one verified durable account and a completed, member-confirmed
  `accounts.MemberProfile`. The resumable flow is account ownership, shared profile, a
  course-specific step, then confirmation; no anonymous `CourseRegistration` is created before
  verification.
- **Registration flow (owner decision 2026-12-06).** Registration lives on the course page
  `/courses/<slug>` (`#register`); `/courses/register/<campaign>/` answers GET with a 301 there.
  - A person without an account fills one form: email (or Google/GitHub/Slack), the profile
    (name, country, role, optional company), the course's questions on an application course,
    and the newsletter box. The answers wait in a `PendingCourseRegistration` (no account and no
    `CourseRegistration` yet); the emailed link carries only an opaque token, works on any
    device, and opens a page with one explicit "Confirm and register" / "Confirm and apply"
    button so mail scanners cannot complete it. That click creates the account (signed in on
    that device) and the confirmed registration, or adds the registration to an existing
    account with that address without signing anyone in. Email confirmation stays mandatory
    for everyone.
  - A member is asked only what was never asked before: missing profile fields, the course's
    questions, and the newsletter box only when the account has no recorded newsletter
    decision. When a profile field is missing or the profile was last confirmed more than
    `LEARNER_PROFILE_CONFIRMATION_MAX_AGE_DAYS` ago, the same card shows "Is this still
    correct?" with the stored name, country and role; submitting confirms them.
  - A repeat submit returns the registered state, never an error.
  - A registration confirmed at creation sends one "you're registered" (`course-registered`)
    email; an unverified account address still gets the confirmation email.
  - Newsletter: a ticked box is an opt-in our own confirmation click must confirm. The new
    visitor's confirm click confirms both; a member gets the `newsletter-confirm` email
    (an email + password account already clicked its verification link). The box is
    **required** for an undecided member per the 2026-09-02 owner ruling
    (`signed-in-home.md` §8.4); this contradicts "never required" below and is one switch
    (`UNDECIDED_REGISTRATION_CONSENT_REQUIRED`).
- **Self-paced between cohorts (owner decision 2026-12-09, `courses.services.self_paced`).**
  While a campaign promotes no cohort, the same form asks one box, checked by default: "Do you
  want to be enrolled in the next cohort?" ("Tell me if a live cohort is announced" when the
  family's newest edition is self-paced). The registration is stored on the campaign with no
  cohort and `rollover` from the box. Its hidden `intent` (`self_paced`, the default when the
  family has a self-paced edition, or `notify`; a submit button named `intent` overrides it)
  decides whether it also enrolls the learner in the family's self-paced cohort, so the course
  is in "Your courses" and the content can be read at once; the done state and the
  `course-registered-self-paced` email offer "Start module 1". Registering again on a campaign
  that promotes no cohort reopens the person's past-cohort row (cohort cleared) instead of
  failing on the unique pair. Opening a cohort attaches the waiting rows with `rollover` on
  (`registration_attach`, as before; a row that said no keeps waiting) and stamps the confirmed
  ones `rolled_over_at`; one job enrolls them in the new cohort (an application campaign keeps a
  pending application instead) and sends `course-cohort-announced` with a signed "Stay
  self-paced" link, which removes that enrollment (never one holding submitted work) and turns
  rollover off; "Your courses" carries the same toggle. Unconfirmed rows are never enrolled or
  emailed, and Production AI Agents for Generative Media is excluded from the rollover job.
  That course's transactional mail follows the campaign's state, not its historical
  `requires_approval` flag (intake 86d65727): while its campaign promotes no cohort, the
  pending, confirmation and registered mail (`notify_only`,
  `registration_flow.notify_only_sign_up`) describes interest in the next cohort and promises
  no review, seat, date or enrollment, and a self-paced start while the live cohort is still
  running (`teach_out`, `self_paced.is_teaching_out`) says how to begin and promises no move
  into the next cohort.
  A self-paced learner never submits graded work: homework and project pages show "Practice
  mode. Graded submissions open when the next cohort starts." instead of the form (with the
  date once announced), and save no submission. Certificates stay live-cohort only.
- The course-specific step identifies the course/cohort/campaign, reuses shared profile values
  without asking again, and collects only an optional course goal/comment of at most 1,000
  characters, a versioned course-registration privacy acknowledgement, and a separate optional
  unchecked newsletter/marketing consent when that integration is enabled. The comment is blank for
  every new registration. Marketing consent is never required or inferred from account, profile,
  Slack, course, or historical participation.
- Every submitted registration owns an immutable target Cohort snapshot and remains unique by
  cohort plus normalized email.
- Repointing a campaign cannot change historical registrations or prevent the same person registering for a later cohort.
- Interest collected before a cohort exists is `CourseInterest`, not a nullable/ambiguous cohort registration.
- A successful approved registration atomically commits its business state, one logical website
  `EmailDelivery` intent, and one durable job. Only a leased job calls Relay after commit. Relay
  owns the immutable template version, rendering, sender resolution, and transport lifecycle. The
  currently approved development path uses Relay sender ID `courses`; every purpose or sender not
  approved in #22 fails closed.

At successful registration, write one immutable, deliberately minimized shared-profile snapshot
containing only:

- profile UUID, completion schema version, profile revision, and snapshot timestamp;
- certificate/display name when present;
- member-confirmed country code and derived region;
- organization, work status, professional role, and seniority.

Alongside, and never inside, that shared-profile snapshot, the registration owns:

- its normalized verified-email snapshot;
- its target campaign/cohort snapshot;
- its course-specific comment;
- its versioned privacy-notice acknowledgement evidence; and
- its separate optional marketing-consent evidence.

Do not copy About/bio, ambitions, why-joined, or social/profile links: cohort reporting and delivery
do not need them. A later profile edit affects only future prefills and registrations. It never
rewrites an earlier shared-profile snapshot or any separate registration-owned value/evidence, and
campaign repointing never rewrites history. Legal
deletion/anonymization under the approved privacy workflow is the only exception to ordinary
immutability and leaves non-PII reconciliation evidence.

Existing `CourseRegistration` email, name, company, country/region, role, comment, and newsletter
snapshots remain migration input and are not deleted or renumbered. A blank canonical profile field
may be suggested from the most recent linked registration ordered by `created_at`, then primary key;
registration company may suggest organization. A non-empty account value always wins, conflicts are
reported, and every imported/suggested value remains unconfirmed until member submission. Historical
`accepted_newsletter` evidence is preserved.

### Registration ownership and the claim (added 2026-12-25)

A registration belongs to the address it was made with: the approval wall and the
coursework gates find it by comparing that address with the signed-in account's. A
learner who registered with one address and signs in with an account that has another
claims the registration: the account names the other address, a link goes to it, and
opening that link while signed in to the same account moves every registration under
that address to the account, each with its own review status. Approval is never carried
without that click. An address whose own account holds homework or project submissions
is refused; accounts are not merged. The full rules, limits and audit events are in
[`_docs/runbooks/registration-claim.md`](../runbooks/registration-claim.md).

### Personal invite links

Every member whose registration can invite has one personal invite link per course:
`/courses/<family>?ref=<code>`. The code is one random short token per account
(`courses.InviteCode`), the same on every course, never the user id or email. A
registration can invite once its email is confirmed and it is approved (approval
campaigns) or not rejected (open campaigns). A `?ref=` visit to the course page or the
campaign page is remembered in the session for 14 days, keyed by that page's campaign;
the visitor's next registration on the same campaign records `referred_by` = the
inviter's registration. Other campaigns, unknown codes and self-invites are ignored and
never fail a registration; an existing `referred_by` (a cross-sell) is never replaced.
The visitor is shown nothing about the inviter. The link appears in the cohort page's
"Your first steps" card (`courses/_invite_link.html`) and as one line per course on the
member home, never on the registration done screen. Studio's campaign registrations page
lists invite counts per inviter (same-campaign referrals only). This generalises CMP's
GenMedia referral program; its existing referrals are carried over by
`scripts/prod/import_cmp_registration_referrals.py`. CMP's leaderboard bonus points for
accepted invitees are not carried over.

### Registration count

`RegistrationCampaign` carries the public registration total as plain current-state fields, not a
versioned overlay: `registration_baseline_count` is, at most, a fixed historical figure recorded
once (for a campaign whose registration history predates this database's `CourseRegistration`
rows, e.g. a legacy CMP export), `registration_native_start_at` is the instant native rows became
the complete record, and `registration_baseline_cohort` is which cohort that baseline was recorded
for -- it stops applying the moment the campaign promotes a different cohort, so a baseline never
carries onto whatever edition registers next.

`courses.services.registration_counts.public_course_registration_count(campaign)` returns the
baseline (when it still applies) plus a live count of native `CourseRegistration` rows created on
or after the native boundary, for the campaign's current cohort. It returns `None` only when the
campaign has no current cohort; every other campaign renders its live total. The copied
registration template stays byte-identical; the only copied-view seam is this one query.

### Staff scope

Course/Cohort staff assignments support roles such as owner, instructor, grader, support, and communications operator. Studio/API services enforce global and object-scoped permissions. Public person profiles may link explicitly to staff users but do not grant access.

## Expand-and-contract model migration

The migration changes structure while keeping old code runnable in controlled steps:

1. Add a temporary `CourseFamily` parent model and nullable parent FK to the current `Course` model.
2. Generate a reviewed mapping from every edition slug to one family. Do not trust year stripping as authoritative.
3. Backfill family rows and parent links; validate every legacy course has exactly one mapping.
4. Add cohort-aware registration uniqueness and stable legacy-ID mapping tables without dropping old constraints yet.
5. Rename the legacy Python/domain `Course` model to `Cohort` and the parent to `Course`, using Django migration state/database controls to avoid unnecessary table/data recreation.
6. Mechanically retarget imports, relations, route arguments, services, templates, APIs, and tests from edition `Course` to `Cohort`.
7. Add database invariants only after preflight finds/quarantines duplicate/inconsistent submissions, answers, review pairs, criterion responses, and student/enrollment references.
8. Move public canonical routes to course/cohort paths while compatibility routes use the legacy cohort slug.
9. Remove temporary fields/aliases only after production verification and the rollback window.

Every step has forward/backward application tests against a production-like database copy.

## Preserved learner behavior

- Course/cohort discovery, active/open/archive grouping, registration, enrollment, progress badges, dashboard, and calendar.
- Homework question types, optional fields, create/update submission, answer checks, scoring, answer reveal, statistics, FAQ and learning-in-public contributions.
- Project GitHub/commit submission, required/volunteer peer review, criteria responses, assignment, voting, scoring, pass/fail, results, and statistics.
- Cohort leaderboard, breakdown, visibility preferences, complaints, graduate export, and certificate updates.
- Deadline and score/review/certificate communications.
- Historical Wrapped data remains readable in the MVP even if new Wrapped generation stays disabled.

Any intentional privacy tightening of currently public submissions/results is documented as a product/security decision, not hidden inside the structural migration.

Optional offline project enrichment for `/courses/projects` is handled out of band; existing
submissions remain useful without enrichment, and no repository fetch, generated metadata, or
backfill runs in a public request.

## Studio management coverage

Existing `cadmin` and relevant Django-admin actions are ported into Studio rather than discarded:

- course and cohort create/edit/duplicate/archive/lifecycle;
- registration campaigns/windows, registrations, metrics, export, and enrollment conversion;
- enrollment lookup, edit, communication preferences, learning-in-public repair, and removal;
- homework/questions, correct-answer workflows, deadline extension, score/rescore, statistics, submission repair, and notifications;
- projects/criteria, deadline extension, peer assignment, score/rescore, statistics, submission/rubric repair, votes, and notifications;
- leaderboard recomputation and complaint resolution;
- certificate bulk issue/update/revoke/reissue;
- historical Wrapped view/recalculation if retained;
- Relay-proxied template/audience/test/publish operations and website logical-intent/redacted-status
  diagnostics, with no local renderer, direct provider send, or writable Datamailer fallback;
- health/job/CloudWatch diagnostics;
- support view-as workflow with tight scope and audit.

Missing Studio functionality may temporarily retain a clearly marked compatibility `cadmin` route during migration, but production cutover requires complete Studio and admin API parity. Django admin stays break-glass only.

## APIs

Existing course API routes and schemas are copied and kept as compatibility adapters. New management capability is added through `/api/v1/admin/`; learner/public evolution uses `/api/v1/`.

Admin API covers every Studio operation, including course/cohort management, registration/enrollment, curriculum rows, submissions, peer review, scoring, statistics, complaints, certificates, communications, imports, and exports.

New mutations use scoped credentials, UUID resources, revisions/`If-Match`, idempotency keys, guarded archive/delete, per-row bulk results, and asynchronous operation resources where appropriate.

## URL consolidation and redirect Lambda

New canonical HTML routes are:

- `/courses/<course-slug>`;
- `/courses/<course-slug>/cohorts/<cohort-slug>`;
- cohort dashboard/calendar/homework/project/review/leaderboard/certificate routes beneath that path.

During migration, `courses.datatalks.club` continues routing to the copied compatibility views in the unified app.

After all browser links and API consumers are migrated:

- deploy a small Terraform-managed redirect Lambda for `courses.datatalks.club`;
- use an explicit generated legacy-host path map, not year stripping or a blanket homepage redirect;
- preserve path suffixes, query strings, and approved fragments/destinations;
- return one-hop `301` for GET/HEAD HTML routes;
- use `308` only for non-GET/API routes whose clients have been tested to preserve method/body/authentication across the host change;
- retain direct compatibility responses or postpone redirect for authenticated API routes when authorization would be dropped;
- monitor unknown paths before and after switch and retain a rollback target.

The Lambda stack belongs in `DataTalksClub/aws-infra` as its own small production workload and can be rehearsed on a development hostname first.

## Edge cache classes

An anonymous-stable published course catalog or course/cohort detail may use the registered public
course/event class: edge TTL 60 seconds, stale-if-error at most 5 minutes, browser
`max-age=0, must-revalidate`, and only exact allowlisted pagination in the key. Unpublished pages,
registration campaign/forms/confirmation, account/profile, enrollment, dashboard, calendar,
homework, submission, peer review, leaderboard preferences, certificates with learner state,
management, and compatibility API responses remain disabled/zero-TTL unless a later owning contract
proves an explicitly public stable representation.

Any Authorization, session/auth/CSRF or unknown credential-like cookie, preview/management token,
`Set-Cookie`, identity-sensitive navigation, learner state, PII, or unsafe/error response forces
private/no-store. A warmed anonymous catalog/detail object must never be served to a credentialed
viewer. Course registration, profile, and Slack endpoints also retain stricter application business
limits even when CloudFront/WAF limits broad traffic.

## High-risk migration checks

- Reviewed family/cohort mapping instead of regex-only slug inference.
- Compare complete homework/project/rubric/scoring definitions before any later deduplication.
- Migrate each registration from its recorded course snapshot, not a campaign's current pointer.
- Reconcile historical duplicate-email/social-account users explicitly.
- Preflight current missing database invariants before adding uniqueness constraints.
- Preserve legacy numeric IDs and calendar UIDs/aliases used by routes, exports, and subscribers.
- Import Datamailer history with sending disabled; freeze new intake, drain/classify old work, map
  list/template/idempotency keys, and prove one active sender per approved purpose before Relay
  enablement. Rollback holds and reconciles Relay-backed intents rather than dual-sending.
- Recompute redundant scores/statistics and report unexplained differences without silently replacing them.
- Preserve historical Wrapped JSON interpretation.
- Replace synchronous external URL fetches with safe asynchronous validation.
- Lock/idempotently guard peer assignment and bulk scoring.

## Acceptance criteria

- The copied course platform passes its characterization suite before structural changes.
- One reusable Course has multiple Cohorts and a learner can enroll in more than one cohort.
- New course registration asks shared member values once, stores only the exact minimized
  shared-profile snapshot above, stores normalized email/target/comment/privacy/consent as separate
  registration-owned fields/evidence, and preserves both after profile edits or campaign
  repointing.
- Existing incomplete accounts keep prior enrollments/history and are gated only for a new
  registration; migrated values require member confirmation and historical consent evidence remains
  intact.
- A new approved course registration creates one website intent and durable job atomically, invokes
  Relay only after commit, and cannot send directly through Amazon SES or Datamailer; unapproved #22
  purposes and senders fail closed.
- Public course cache hits remain anonymous-stable while every learner/registration/private path is
  zero-TTL/no-store.
- Existing homework/project/peer-review/leaderboard/certificate behavior remains covered by ported tests.
- Model migrations upgrade a production-like database without re-creating or losing course data.
- Every current `cadmin`/relevant admin operation is mapped to Studio and admin API.
- Existing public/API paths remain functional during migration and the final Lambda redirect map is complete and one-hop.
- The old course deployment can be retired without retiring any unclassified business behavior or API consumer.
