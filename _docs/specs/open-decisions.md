# Open decisions

Status: owner review required

The specs use the recommendations below so implementation can be concrete. Approving the specification index approves these defaults unless an item is changed explicitly.

## 1. GitHub-backed editing (resolved by #12 and #226)

Resolved: MVP Studio validates, syncs, diagnoses, and opens GitHub edits. It never creates commits,
branches, or pull requests — GitHub content stays read-only from the website's side.

Owner decision in #226 (2026-08-27): follow the sibling AI Shipping Labs workflow exactly for
content synchronization: source lock → immutable checkout → parse/dispatch → direct upsert →
source-scoped soft-delete or draft transition for records no longer present → `SyncLog` and source
status. Existing draft/unpublished state is the pre-publication boundary; drafts remain outside
public queries. Ordinary synchronization does not create a separate `ContentRelease` candidate or
require a site-wide `prepare → ready → activate → rollback` step.

This explicitly rejects the staged release graph currently present in `content/services.py`,
accepting its additional complexity is not warranted for this product. The chosen model retains
source locks, commit provenance, parser/route validation, source ownership, public draft filtering,
redacted audit/diagnostic output, and safe handling of parse failures. Direct sync does not provide
one atomic snapshot across every content type; partial-sync visibility and recovery must be made
observable through sync status and addressed by the implementation follow-up.

#226 changes the product direction only; it does not implement or migrate the application. #38
must be re-groomed against this decision before engineering, including reconciliation of the
content, architecture, and Studio specification sections that still describe release activation
and rollback.

## 2. Course-platform adoption (resolved by #13)

Resolved: copied the existing course-management Django apps, migrations, behavior, compatibility APIs, and tests into this repository as-is from clean commit `98a235283904b4ef9ad29e196298540756cf1bcc`. Evolve them in place instead of reimplementing the platform. Implementation tracked in #30.

## 3. Course curriculum and cohorts (resolved by #14; amended for the shared current curriculum, 2026-09-07)

Resolved: new Course owns reusable family identity. The current edition-like Course becomes Cohort and keeps its current homework, projects, criteria, enrollments, submissions, scores, and certificates. Cohort duplication workflow implemented (`courses/tests/test_course_duplication.py`).

Amendment (shared current curriculum, planned under #320): the earlier deferral of reusable curriculum is superseded by the one-current-shared-graph decision. Each `Course` owns exactly one current curriculum graph of shared modules and lessons, stored once and referenced by every delivery. A `Cohort` stores only its placement/order of shared modules and optional terminal-homework mappings; it never stores a divergent lesson list, a custom teaching order, or an annual/self-paced copy of current lessons. Assessment ownership remains entirely cohort-specific: homework, questions, projects, submissions, scores, peer review, leaderboard state, certificates, deadlines, and enrollments stay attached to one `Cohort`, and a shared lesson reaches a cohort's assignment only through an explicit stable-ID mapping — never by matching numbers, titles, or slugs.

Self-paced phase-one boundary: a v2 source cohort with `delivery=self_paced` and `curriculum=current` is a first-class context for reading, shared lesson-read progress, and clearly ungraded practice. Delivery has exactly the values `live` and `self_paced`; an archive is represented by `curriculum=github_archive`, not by an archive delivery value. Self-paced reading never invents a deadline, leaderboard, peer-review availability, score, certificate, or annual schedule; a self-paced cohort requires `homework: []` in this slice, and grading/certificates remain an owner decision before those capabilities exist. There is no public release/version selector and no historical lesson viewer: a previous import may remain as inactive database rows for rollback/audit, but no route selects it.

## 4. Current course data grouping (resolved by #15)

Resolved: a reviewed mapping file from every legacy course-edition slug to a course family and
cohort slug, never inferred by stripping a year. The family list is expected to grow as new
courses launch — this is a living mapping, not a fixed enum.

`courses/course_family_catalog.py` already carries a reviewed 2024+ mapping for the six current
families (`de-zoomcamp`, `ml-zoomcamp`, `llm-zoomcamp`, `mlops-zoomcamp`, `sma-zoomcamp`,
`ai-dev-tools`), fail-closed on anything unmapped.

The confirmed complete pre-2024 legacy-edition inventory is DE/MLOps/ML Zoomcamp 2021-2023 (7
cohort slugs); `ml-zoomcamp-2021` has certificates like every other edition, and the recovered
`sha1(email)` hash is retained as the legacy identifier/alias. Regex-based slug inference is
approved only as a one-time authoring aid inside import/fixture scripts, never live in production
code.

Implementation gap (not part of this decision, but required to satisfy it): the historical import
added in `2032ceb` still creates pre-2024 cohorts without an explicit `course=`, so it still runs
through `courses/models/cohort.py`'s regex year-stripping fallback in `Cohort.save()`. `ml-zoomcamp-2021`
certificates still need locating/importing. Tracked in #224.

Amendment (2026-09-10): superseded. `courses/course_family_catalog.py`'s reviewed mapping is
gone -- a hardcoded Python table is exactly what `AGENTS.md`'s database-only-content rule forbids,
and the site has no real production data this mapping was ever protecting. Every current course
family slug is now read directly from its own repository's `course.yaml` (`ai-dev-tools-zoomcamp`
keeps its repository's own name, the same as the other five), so `curriculum_import.py` needs no
normalization step at all. `Cohort.save()`'s year-stripping fallback in `courses/models/cohort.py`
is the permanent, intended mechanism now, not a gap to close -- it derives a family slug/title
mechanically from the cohort's own slug/title, never from a table. The one genuinely irreducible
fact -- CMP's pre-2024 export spelling the AI Dev Tools family without its `-zoomcamp` suffix --
is a small, explicit `family_slug_overrides` correction living next to its one-time caller,
`scripts/prod/import_cmp_content.py`, not shared runtime data. See
`courses/services/course_family_identity.py`.

## 5. Course URL consolidation (resolved by #16; canonical route table amended 2026-09-07)

Approved: new canonical pages live under `datatalks.club/courses/<course>/<cohort>/` and, as
amended below, shared current teaching pages under `datatalks.club/courses/<course>/<module>…`.
Static SEO articles preserve their established `/blog/<slug>.html` canonicals. Their clean
`/blog/<slug>` and trailing-slash aliases redirect directly to the `.html` final while preserving
the raw query. Route the old course hostname to compatibility views until all consumers migrate,
then replace it with a Terraform-managed redirect Lambda using an explicit path map.

Amendment (2026-09-07, planned under #320): the earlier "no `cohorts/` segment" sentence is
replaced by a canonical route table with every cohort-specific operations route explicitly
namespaced under `cohorts/<identifier>/`.

Amendment (2026-09-15, owner reversal): the `cohorts/`-namespace amendment above is reversed. The
canonical route table is the flat two-segment shape below (identical to the pre-2026-09-07 shape),
which `02-url-link-seo-compatibility.md` repeats normatively; that file also carries the redirect
mechanism for the retired `cohorts/` namespace and the collision guards that keep a shared module
slug and a cohort identifier from ever landing on the same bare route.

| Canonical route | Meaning |
| --- | --- |
| `/courses/<family>` | course family landing page |
| `/courses/<family>/<module-slug>` | shared current module (numbered slug, e.g. `01-agentic-rag`) |
| `/courses/<family>/<module-slug>/<lesson-slug>` | shared current lesson |
| `/courses/<family>/<identifier>` | cohort landing page |
| `/courses/<family>/<identifier>/homework/<homework-slug>` | one cohort's assignment |
| `/courses/<family>/<identifier>/leaderboard` | cohort leaderboard |
| `/courses/<family>/<identifier>/dashboard` | cohort dashboard |
| `/courses/<family>/<identifier>/projects` | cohort learner-project gallery (`?project=`, `?sort=`, `?page=` filter inside it) |
| `/courses/<family>/<identifier>/calendar.ics` | cohort calendar feed |

Cohort identifiers are stable slug-like values (`2026`, `spring-2027`, `self-paced`); `year` is
schedule/display metadata and never identity. Legacy compatibility: the retired
`/courses/<family>/cohorts/<identifier>/...` namespace (canonical 2026-09-07 to 2026-09-15) is one
generic redirect to the flat shape above; legacy edition slugs (`/courses/llm-zoomcamp-2026/...`)
remain as explicit one-hop redirect aliases recorded in
`_docs/compatibility/course-route-contracts.json` with owner, reason, and status. A shared
module/lesson path never doubles as a cohort identifier -- enforced by a model-level guard on both
`Cohort` and `SharedModule`, not just by route lookup order.

Amendment (2026-09-17): the owner selected the site-wide project gallery as the one rendered
gallery URL. Former family/cohort gallery paths are validated one-hop GET/HEAD redirects to stable
slug/identifier query values; `02-url-link-seo-compatibility.md` owns the complete redirect and
query contract.

Owner input received: no known external/third-party API consumers of `courses.datatalks.club`
beyond browsers and the known internal paths already catalogued in
`_docs/compatibility/course-route-contracts.json` (115 routes, all classified `preserve`).

Resolved standalone: ICS calendar event UIDs (`courses/views/course_calendar_events.py`) keep the
`@courses.datatalks.club` suffix permanently as a stable namespace string, independent of what
happens to the host itself — changing it would orphan every already-subscribed calendar entry.

Owner override (2026-08-26): skip the authenticated production probe requirement and per-route
owner/volume gate — a plain redirect is fine. Any authenticated route that doesn't survive the hop
cleanly is an acceptable one-time inconvenience; affected users will just update their bookmarks.
Activate the Terraform-managed redirect Lambda using the existing route contract manifest without
waiting on that verification step.

## 6. Accountless event registration verification (resolved by #17)

Resolved: event registration offers two paths. OAuth (Google/GitHub) sign-in is the preferred,
easier path — already-verified by the provider, confirmed immediately, no extra step. A plain
email-only path stays available as a fallback for anyone who doesn't want to sign in: it starts
`pending` and becomes `confirmed` only after the registrant clicks an emailed verification link.
Neither path creates a learner account. Course registration is a different, account-owned flow: it
requires a durable account with verified email ownership and a completed member profile before
creating the confirmed registration, and it never creates an anonymous `CourseRegistration`.

Considered and rejected: requiring OAuth for event registration with no email-only fallback (the
sibling AI Shipping Labs site's pattern — its `EventRegistration.user` is non-nullable). Simpler to
build, but forces sign-in before registering for a talk; kept as the *preferred* path instead of the
*only* path.

Implementation gap (not part of this decision, but required to satisfy it): `CourseRegistration.user`
(`courses/models/cohort.py:334`) is currently nullable and must become required; no
`EventRegistration`/pending-verification model exists yet and needs building from scratch.

## 7. Event capacity (resolved by #18)

Resolved: no capacity/waitlist in MVP — events are unlimited-capacity. No partial `capacity` field
should exist implying unsupported correctness. Add capacity/waitlist only later as an explicit,
fully-specified feature with pending-seat, verification TTL, promotion, and concurrency rules.

## 8. Legacy timezone (resolved by #19)

Resolved: interpret legacy naive main-site event/book timestamps as `Europe/Berlin`, store new
timestamps in UTC, and always retain/display an IANA timezone. Matches what's already implemented
in `scripts/build_public_projection.py`.

DST-ambiguous and leap-day timestamps: no special handling — plain `zoneinfo.ZoneInfo` conversion,
Python's default `fold=0` (earliest occurrence) for the one ambiguous hour at fall-back. This
matches the existing convention in both `course_management/` (the legacy app already copied into
this repo) and the sibling AI Shipping Labs site — neither does anything special for this case
either. No manual exception-review process needed unless a specific past event is known to fall in
that window.

## 9. Staff identity (resolved by #20; MFA still pending externally)

Resolved: reuse the existing shared Cognito pool (`us-east-1_H7nJu52Bs`, `auth.dtcdev.click`,
already used for Datamailer's web auth per `aws-infra/sandbox/datamailer/variables.tf`) for Studio
staff login, rather than a separate provider. Django groups/permissions still gate authorization on
top of it; generic `is_staff` is not used as authorization.

Blocking gap: this pool does not currently have MFA enabled — tracked in
[DataTalksClub/aws-infra#24](https://github.com/DataTalksClub/aws-infra/issues/24). Staff OIDC login
should not be considered production-ready until that lands.

Related: [AI-Shipping-Labs/website#1464](https://github.com/AI-Shipping-Labs/website/issues/1464)
proposes the sibling site adopt the same pool, for one consistent staff-identity story instead of a
per-repo `is_staff` gate there.

Owner override (2026-08-26): no dedicated break-glass credential process (no separate
ownership/storage/rotation policy). Emergency recovery relies on the management API — which must
match everything Studio can do (tracked in the parity epic #7) — with direct database access as the
last-resort fallback if the API itself is unreachable.

## 10. Email provider and semantics (resolved by #21)

Resolved: Relay is the sole canonical template-rendering and transactional-email delivery service.
The website atomically commits the business mutation, one logical `EmailDelivery` intent, and one
durable job; only a leased job contacts Relay after commit. Relay owns immutable published template
versions, safe validation/rendering, sender resolution, provider submission/lifecycle, suppression,
callbacks, reconciliation, and authoritative transport status. The website keeps the business
intent and a redacted status projection only. New website code calls neither Amazon SES nor
Datamailer directly.

Provider acceptance is not delivery. An uncertain acknowledgement becomes `ambiguous` and is never
automatically resent; reconciliation or an audited operator action resolves it. Datamailer is
read-only migration/history/reconciliation input, receives no new sends, and is never a rollback
sender.

The development Relay sender ID `courses`, mapped by Relay to
`DataTalks.Club Courses <courses@dtcdev.click>`, is approved by #21. Production configuration and
broad recipients remain out of scope.

Owner override (2026-08-26): marketing/newsletters are no longer deferred — see #22.

## 11. Email purpose catalog (resolved by #22)

Resolved: no per-purpose pre-approval gate. Any purpose described in these specs — accountless
event, Slack access, account, course/event lifecycle, and now marketing/newsletter — may send once
implemented; there is no separate owner/sender/retention sign-off step blocking it before launch,
and no fail-closed default pending individual approval.

Recipients control what they receive through an account-settings preference center rather than a
pre-launch approval process. Retention uses one unified policy across every purpose instead of a
bespoke retention class per purpose (see #12). Newsletter/marketing sends are in scope and subject
to the preference and audience rules resolved in #227. An email-preference toggle mechanism already
exists for course purposes; #227 extends the same mechanism for event and marketing/newsletter
preferences while keeping one-time Slack access outside recurring opt-out categories.

## 12. Privacy retention (resolved by #23)

Resolved: use the provisional periods already drafted in the security/privacy spec (unverified
registrations 14 days, event PII 90 days post-event, delivery metadata 180 days, audit events 1
year, etc.) as approved defaults.

Privacy contact: Alexey Grigorev, alexey@datatalks.club. Minors policy: no restriction — teenagers
taking courses is fine, no age-gating or special handling (age isn't verified at signup, so this is
a blanket policy rather than a confirmed absence of under-13/16 users). Deletion/anonymization: full
erasure of a learner's personal data on request. Educational-record retention: leaderboard/
certificate display already defaults to an anonymous generated name, so erasure doesn't create
identity gaps in the common case; if a learner opts into showing their real name (e.g. on a
certificate), that choice is permanent — an already-issued certificate isn't retroactively
anonymized by a later deletion request.

## 13. Search (resolved by #24)

Approved: use a backend-portable search projection for public site/docs/FAQ/Podwiki while
preserving FAQ JSON and Podwiki search/filter contracts. The content/search issue owns ranking and
indexing details. Retire the separate Podwiki search Lambda only after relevance parity.

## 14. Development network cost (resolved by #25)

Resolved: dedicated two-AZ VPC, public ALB, tightly restricted public-IP ECS tasks (ingress only
from the ALB security group), isolated private RDS PostgreSQL (ingress only from the task security
group), and no NAT gateway in development — avoiding the ~$65+/month baseline NAT Gateway cost for
an environment that isn't serving real traffic, without weakening task/database isolation.
Production retains private-task plus NAT/VPC-endpoint options. A NAT-backed sandbox remains
available later as a separately costed change, not a blocker. Cross-repo follow-up filed as
[DataTalksClub/aws-infra#25](https://github.com/DataTalksClub/aws-infra/issues/25) to confirm the
provisioned sandbox VPC matches this topology and to decide production's NAT/VPC-endpoint choice.

## 15. Service and recovery targets (resolved by #26)

Approved: the drafted initial targets in the security/operations spec — 99.9% monthly availability
for public reads and registration/enrollment submission; 95th-percentile cached response <500ms,
uncached HTML <1s at the edge; 99% of approved transactional intents accepted by Relay within 5
minutes; GitHub content freshness <15 minutes after an accepted main-branch commit; production
database RPO ≤15 minutes, service RTO ≤4 hours; development RPO 24 hours, RTO one business day.

Named alert/runbook owners per target are not part of this approval and remain open for whoever
picks up the observability implementation (#66).

## 16. Analytics and tracking (resolved by #27)

Approved: preserve only necessary existing analytics after privacy review; no new tracking pixels
or behavioral analytics in MVP. Development/previews do not send production analytics.

Owner addition (2026-08-26): build a proper GA4 integration, scoped to acquisition-only signal
(pageviews, sessions, referrer/UTM source) with GA4 "enhanced measurement" (behavioral event
auto-tracking) explicitly off, wired behind the existing analytics-consent preference center.
Implementation tracked in #225.

## 17. High-risk approvals (resolved by #28)

Approved: reauthentication and explicit confirmation for staff-role grants, credentials, PII exports, content activation, bulk email/event cancellation, grading repair, and certificate mutation. No dual approval for now; add it later only if operational evidence warrants it.

## 18. Production cutover scope (approved with a narrowed scope, 2026-08-26)

Approved, narrowed to articles: static SEO articles (`/blog/<slug>.html` and their canonicals, per
decision #5) keep the strict preserve-first rule — no URL redesign or SEO changes bundled into
cutover; measure, then improve later. Reason: articles are the content that's mainly indexed by
Google, so their existing URLs/canonicals carry real search ranking that a change could damage.

Owner override: every other resource is not indexed as heavily, so the risk is lower — non-article
routes may have their URLs updated and get SEO experimentation at or around cutover instead of
waiting for a later release.

## 19. Member profile and Slack onboarding

Resolved MVP default: use one private, account-owned `MemberProfile` after verified email ownership.
It is independent of the GitHub-backed public editorial `Person` and is never linked or synchronized
by inference. Profile completion creates immediate automated Slack eligibility and a durable
transactional delivery for the shared join URL held in the approved secret channel. There is no
Slack invitation API, membership synchronization, public member directory, or manual review queue.

Required work status, professional role, and seniority vocabularies are code-defined and
migration-stable. Members enter shared values once, edit them in account settings, and confirm them
before first Slack access or each new course registration. Course registrations retain deliberately
minimal immutable shared-profile snapshots containing only profile UUID, completion schema version,
profile revision, snapshot timestamp, optional certificate/display name, country/region,
organization, work status, professional role, and seniority. Normalized email, target
campaign/cohort, course comment, privacy-notice evidence, and optional marketing-consent evidence
remain separate registration-owned values; profile edits affect only future registrations.

The #227 onboarding decision governs email order: a new account receives email verification first,
then one one-time Slack join-link message after successful verification, with the current link also
available in the authenticated member area. Legacy/imported contacts bypass this sequence. Slack is
not a recurring preference category and is not automatically sent again.

## 20. CloudFront cache, WAF, and cost plan

Resolved MVP default: positively cache only explicitly classified anonymous public `GET`/`HEAD`
responses through a generated route registry and fail every unknown, private, credential-bearing,
personalized, unsafe, search, or operational request to zero TTL/no-store. Preserve production URL,
canonical, robots, sitemap, structured-data, and indexing contracts; development stays noindex and
nofollow for hits, misses, redirects, errors, assets, and WAF denials.

Select the cheapest plan that accepts the exact reviewed distribution, cache/origin policies, WAF
rules, standard logging, infrastructure automation, and measured/projection allowance with
headroom. Free is eligible only when the complete contract fits. Prefer Pro when its real
eligibility check accepts the candidate; otherwise compare pay-as-you-go with Business and select
the cheaper sufficient option. Retain pay-as-you-go when flat-plan lifecycle cannot be reproduced
through accepted automation. Premium, targeted/advanced bot control, fraud/account-takeover,
CAPTCHA, challenge, and real-time logging require a separate owner-approved issue.

## 21. Email preference, subscription, and onboarding semantics (resolved by #227)

Resolved by the product owner on 2026-08-27:

- Event email is optional and applies only to a recipient with a registration for the relevant
  event. Turning it off suppresses every event message, including verification, confirmation,
  cancellation, reschedule, reminder, and other event-lifecycle mail. Event preference is separate
  from newsletter/marketing preference.
- Marketing/newsletter is a separate optional category. New member/account signup defaults it on;
  an unverified new account is not a newsletter recipient. The recipient can unsubscribe later.
- Slack access is a one-time requested-service message, not a recurring preference category. New
  signup sends email verification first, then one Slack join-link email after successful
  verification; the same link is available in the authenticated member area. It is not sent again
  automatically. Legacy/imported contacts bypass this sequence.
- Optional newsletter delivery targets verified contacts plus the explicit legacy/imported audience,
  which is treated as assumed verified for this purpose. An identifiable logged-in interaction or
  a recipient-specific newsletter-link interaction may move a legacy contact from `legacy` to
  `verified`; that transition is not a delivery prerequisite and does not send another email. A
  bare anonymous visit cannot identify a contact and does not change status.
- Mailchimp is authoritative for legacy marketing subscription state. The subscribed and
  unsubscribed lists are imported through separate idempotent operations that turn the marketing
  preference on or off, respectively. A contact absent from both lists keeps the current platform
  preference. The supported input lists are assumed clean and mutually exclusive; conflict
  precedence is out of scope.
- A visible body/footer unsubscribe link opens the website preference page, where the recipient
  unticks unwanted categories and submits. A supported email-header one-click action may disable
  only the category represented by that message, immediately and idempotently, without changing
  unrelated preferences. Non-optional verification and one-time Slack mail do not expose an
  optional unsubscribe control.
- Newsletter attribution and preference links use opaque, recipient- and purpose-scoped,
  expiring, replay-safe tokens. Raw email addresses never appear in URLs or logs. A newsletter
  token identifies the recipient for the legacy status transition; it is not an additional
  verification gate, and no persistent cookie is required.

These rules supersede the older #227 acceptance wording that required a Slack toggle, treated all
event lifecycle mail as mandatory, required explicit marketing opt-in at account signup, or made
legacy email verification a prerequisite for newsletter delivery. #227 remains an implementation
issue; no application or provider mutation is implied by this decision.

### 2026-12-06 owner amendment: verification for all contacts and list quality

Recorded from the owner's voice note of 2026-12-06. The 2026-08-27 decision above stays as
history; where they differ, this amendment wins. The full plan, states, schedule and copy are in
[Email verification and list quality](email-verification-and-list-quality.md); tracked in #594.

- New sign-ups confirm their email (unchanged). Accounts imported from CMP whose address CMP
  confirmed by a click, or whose CMP allauth address was verified, are not asked again. Owner
  decision 2026-12-06: a CMP registration counts as confirmed only when its confirmation time is
  after the 2026-10-24 backfill window (18:52–19:10), about 5,031 addresses. Addresses with only
  backfill-stamped confirmations (about 34,100, including the 2026-08-25 bulk import) are assumed
  and asked to confirm.
- Legacy/imported contacts are now called `assumed`. They stay sendable for the newsletter as
  before, but are asked to confirm: by a prompt on the website when signed in, and by a line at the
  top of every email we send them, with a confirm button.
- Confirmation is mandatory and follows double opt-in (owner: "I want to keep confirmation
  mandatory. I want to make sure we follow double opt-in."). An address is confirmed only when the
  person clicked a confirmation link we sent: on the website, or on CMP after the 2026-10-24
  backfill window. Mailchimp never had double opt-in configured, so every Mailchimp and older Relay
  contact is assumed and must confirm.
- The 2026-08-27 silent upgrade is withdrawn. Neither a logged-in interaction nor a
  recipient-specific newsletter-link interaction moves an address from assumed to confirmed. Sign-in
  alone never confirms. A "Got it" reply is a deliverability signal only and is not processed.
- A provider-verified social sign-in (Google, GitHub and so on) proves ownership for the account,
  so account access, sign-in, Slack eligibility and course registration work. It does not confirm
  the address for email: the account gets no newsletter, course announcements or other bulk mail
  until our confirmation link is clicked, and receives the confirmation email right after sign-up.
- The site's "Confirm email" button only sends the confirmation email. The address is confirmed
  when the link in that email is clicked, never on the button click.
- Assumed contacts stay assumed until they click. They receive the in-mail prompt and, after a
  passive period, a few explicit confirmation campaigns. The removal plan (#595) is how the ones
  who never confirm leave the list.
- Verification is still not a delivery prerequisite during the passive period and the campaigns.
  After a final notice, one removal round takes every address that never confirmed and has no
  click in the last 6 months (opens don't count) off the newsletter, course announcements and any
  other bulk audience, except people in a running or upcoming cohort. Removed addresses are suppressed in Relay with a reason, never erased, and
  resubscribed if they confirm later. Transactional mail for an action they take (a password
  reset, a new registration and its confirmation) still works.
- The personal verification email keeps no optional unsubscribe. The explicit confirmation
  campaigns are newsletter bulk mail and carry the normal unsubscribe link and one-click header.
- "Legacy/imported contacts bypass this sequence" means only that an import never triggers
  verification or Slack emails by itself. Slack access requires a verified address for everyone,
  per [Slack invite approval](slack-invite-approval.md).
- The verification email and the course registration confirmation put the confirm button first; it
  is the only required step. An optional block below it asks the recipient to move the email to
  Primary in Gmail and, if they like, reply "Got it". The copy says that replies aren't processed
  and don't confirm anything.

Open questions for the owner are listed at the end of the plan document.
