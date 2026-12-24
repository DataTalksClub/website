# Deep codebase audit (2026-12-24)

Audit only: no code was changed. Tree audited: `main` at `65e987bd4`.

Scope, as requested:

1. Dead code and unreachable paths in `courses` and `slack_access`.
2. Slowest request paths that can be identified statically.
3. Remaining trailing-slash inconsistencies after the no-slash canonical flip.
4. Tests that assert implementation details, top 10 offenders.
5. Background tasks that can die without an operator-visible record.

## How to read this

- Everything is static reading. Nothing was run against production, no test
  suite was run, and no database was queried. Table sizes, traffic and
  millisecond figures are estimates unless a code comment is cited.
- Evidence tags:
  - **[V]** the cited lines were re-read for this report after the first
    pass found them;
  - **[S]** found and read end to end in the first pass, cited lines not all
    re-opened afterwards. Treat as a strong lead, confirm before acting.
- `cb/` means the pinned `community-base` package (`v0.5.66`,
  `pyproject.toml:14`), path `community_base/` inside the installed package.
  Fixes there fall under the two-consumer rule in `AGENTS.md`.
- Line numbers are for `65e987bd4`.

## Top 10 findings

| # | Area | Finding | Evidence |
|---|---|---|---|
| 1 | Background | Mail that ends `ambiguous`, `retryable` or `pending` with a dead job is counted by no monitor: the dead-work mail excludes `cb_mail.deliver` jobs and counts only deliveries in state `DEAD`. A Relay outage longer than about 2.4 h loses registration and verification mail with no notice. | `core/dead_work.py:82`, `:88-96`; `cb/mail/backends/relay.py:75-80` |
| 2 | Background | Every worker-local schedule can stop while the heartbeat stays fresh: launch recovery and schedule dispatch share one `try`, the heartbeat is touched before it, and the failure is one log line with the exception type only. | `core/management/commands/jobs_worker.py:72-81` |
| 3 | Performance | The public certificate page is `@never_cache` and runs an un-indexable `LIKE '%…'` scan of the certificate table twice per hit, a third scan over enrollments on the fallback, and an inline 3 s `HEAD` whose failure is not cached. | `courses/views/certificate_page.py:13-16`; `courses/certificate_pages.py:94-97`, `:107`, `:118`, `:132` |
| 4 | Performance | The email open pixel and click redirect each make a synchronous Relay call (2 s and 3 s timeouts) on a web thread. Opens arrive in bursts after every send; 8 threads per replica. | `cb/mail/views.py:48-52`, `:56-66`; `cb/mail/relay_links.py:150-172`; `gunicorn.conf.py:29`, `:39` |
| 5 | Background | Studio "message event registrants" sends through `django.core.mail.send_mail`, and the only production `EMAIL_BACKEND` in settings is the console backend. The operator is told "sent N"; recipients and body go to container stdout. | `events/admin_services.py:1966-1973`; `website/settings/base.py:647` |
| 6 | Background | `events.expire_registration_verifications` is registered in the package but is not on the worker's schedule allowlist, so it never runs and unverified seats never expire. | `cb/events/jobs.py:400-405`; `website/settings/worker.py:45-99` |
| 7 | Background | Several learner mails are a single post-commit attempt with no durable row before it: certificate-ready mail (one failure drops the rest of the batch, and a re-run never notifies), enrollment confirmation, and download confirmation (row already stamped "sent"). | `api/views/enrollment_certificate_delivery.py:26-32`; `courses/services/enrollment.py:45-46`; `accounts/services/course_interest.py:266-277` |
| 8 | Performance | `/internal/jobs/run` runs any handler that is not worker-owned inside the web request. `slack_access.join-flow-enqueue` is not worker-owned and can hold a thread for about a minute on Moderator retries. | `core/jobs_ingress.py:147-153`; `core/job_handoffs.py:17-53`; `slack_access/enforcement.py:63-64` |
| 9 | Dead code | About 1,330 dead lines in the two apps: about 470 with no reference at all, about 860 kept alive only by tests. Largest: `_submit_postgresql` (120 lines with its helper, no caller) and `start_pending_registration` (85 lines, test-only, still described as the live entrance in the module docstring). | `courses/views/module_homework.py:2979-3100`; `courses/services/registration_flow.py:9`, `:1043-1127` |
| 10 | Tests | `core/tests/test_deployment_workflow.py` pins SHA-256 hashes of `pyproject.toml`, `uv.lock` and deploy scripts, and `str.count` values of `ci.yml`. A script rewrites the expected hashes, so the test proves only that the script was run. 143 of the file's 218 commits are from the last 60 days. | `core/tests/test_deployment_workflow.py:312-326`, `:468` |

Trailing slashes did not make the top 10 because the flip is nearly complete:
no template, email, nav, sitemap, feed or canonical tag still emits a
slash-form URL for a flipped route. Section 3 lists the remainder.

---

## 1. Dead code and unreachable paths (`courses`, `slack_access`)

Method: `vulture` at 60% confidence gave 922 candidates. Each finding below
was then confirmed with `git grep -nw <symbol>` across the whole repository
(all apps, templates, tests, scripts, workflows, docs). About 850 candidates
were rejected as Django false positives (model fields, admin options,
`@register_handler` jobs, signal receivers, template tags, URL-wired views,
`getattr` dispatch).

Total: about 1,330 lines. No view in either app is unwired, no template
under `courses/templates` or `slack_access/templates` is unreferenced, and
all 23 `@register_handler` job handlers are scheduled or enqueued.

### 1.1 No reference anywhere (about 470 lines)

| Where | Symbol | Notes |
|---|---|---|
| `courses/views/module_homework.py:2998-3100` | `_submit_postgresql` | **[V]** 103 lines, definition is the only hit. Its helper `_keep_failed_draft` (`:2979-2995`) is called only from it. Live siblings: `_submit`, `_submit_embedded_draft`. |
| `courses/services/self_paced.py:777-797`, `:751-774` | `self_paced_card`, `module_progress` | **[V]** 45 lines. The test hits for the name are an unrelated test method. |
| `courses/services/project_gallery_facets.py:123-129`, `:141-157`, `:168-180` | `_row_matches`, `keys_matching_rows`, `scope_facet_rows` | 37 lines. |
| `courses/catalog_facets.py:53-64`, `:154-170` | `FIT_HINTS`, `LENGTHS`, `card_filter_values` | |
| `courses/views/dashboard_context.py:161-167`, `:218-232`; `courses/views/dashboard_homeworks.py:31-44` | `dashboard_total_score_distribution`, `dashboard_avg_total_score`, `dashboard_graduates_count`, `dashboard_homework_submissions` | 34 lines. |
| `courses/services/module_homework.py:1917-1933` | `load_cohort_submission_inputs_for_update` | **[V]** |
| `courses/package_notifications.py:78-91` | `_send_notification` | |
| `courses/services/self_paced.py:109-121` | `families_with_self_paced_cohort` | |
| `courses/views/module_homework.py:3341-3350`, `:272-276` | `_draft_homework_meta`, `QuestionView.options_in_prompt` | No template reads the property. |
| `courses/views/project_page_context.py:271-279`; `courses/views/project_submission_listing.py:290-292` | `project_context_submission`, `project_submission_rows` | |
| `courses/services/member_home_cache.py:578-586`; `courses/services/learner_state.py:1194-1196` | `_collect_learner_state_keys`, `learner_slack_joined` | |
| `courses/models/project.py:232-239`, `:445-449`, `:500-502` | `require_project_yaml_criteria`, `ReviewCriteria.for_project`, `ProjectCriteriaAssignment.for_project` | |
| `courses/course_page_content.py:695-701`; `courses/services/repo_availability.py:382-385` | `CourseSectionRow`, `unavailable_q` | |
| `slack_access/views.py:54-59`; `slack_access/models.py:662-665` | `_invite_sponsor`, `SlackJoinCode.usable_at` | |
| Constants | `PROJECT_REPO_SCOPES` (`courses/catalog_capabilities.py:204`), `SOURCE_ONE_CLICK` (`courses/services/cross_sell.py:36`), `FILE_KEYS`, `PRACTICE_KEYS`, `KEY_MAX_CHARS`, `VALUE_MAX_CHARS` (`courses/services/project_facets.py:560-564`), `LATE_BUCKET_LABEL` (`courses/views/dashboard_timing.py:62`), `NEW_VISITOR_PROFILE_FIELDS` (`courses/views/registration_form.py:112`) | |
| Write-only attributes, computed per request and never read | `course.index_when` and its producer `course_when_display` (`courses/views/course_list.py:405-420`), `project.days_until_submission_due` / `days_until_pr_due` (`courses/views/course_projects.py:196-197`), `course.home_outcome` (`courses/views/course_homepage.py:23`), `submission.facet_chips` (`courses/views/site_project_gallery.py:941`) | Medium-high: no dynamic `getattr` found. |

### 1.2 Referenced only from tests (about 860 lines)

These are dead in production and kept alive by their own tests, which makes
them look maintained.

| Where | Symbol | Notes |
|---|---|---|
| `courses/services/local_cmp_content_import.py:1-267` | whole module | **[V]** Imported only by `courses/tests/test_local_cmp_content_import.py:9` and `scripts/tests/test_scratch_staging.py:23`. `_docs/runbooks/production-data-migration.md:2658` and `ingest-script-inventory.md:327` describe it as used; no script or command imports it. |
| `courses/services/registration_flow.py:1043-1127` | `start_pending_registration` | **[V]** 85 lines. The module docstring (`:9`) still presents it as the new-visitor entrance. |
| `courses/views/shared_course.py:119-175` | `_lesson_bundle` | **[V]** 57 lines; the live one is `_lesson_public_bundle` (`:461`). |
| `courses/services/registration_counts.py:109-155` | `public_family_registration_count` | **[V]** 47 lines, 8 test references. |
| `courses/views/project_gallery_groups.py:150-172`, `:194-234` | `paginate_submissions`, `family_project_submissions` | **[V]** 64 lines. These are the per-family gallery helpers that `AGENTS.md` says must not exist as views; only tests still call them. |
| `courses/services/project_gallery_facets.py:66-71`, `:160-165`, `:183-247`, `:282-285` | `facet_filters` and its exclusive dependents, `card_chips` | About 77 lines. |
| `courses/catalog_facets.py:120-127`, `:144-151`, `:173-200` | `length_bucket`, `duration_label`, `parse_filters`, `card_matches` | About 42 lines. |
| `courses/views/dashboard_engagement.py:27-54`; `courses/views/dashboard_timing.py:15-21` | `dashboard_engagement_trend`, `dashboard_submission_timing` | |
| `slack_access/services.py:954-975` | `review_linkedin` | **[V]** Plus four helpers whose only caller it is (not reviewed one by one). Referenced by a docstring at `slack_access/appeals.py:11`. |
| `slack_access/join_code_approval.py:31-43` | `join_with_code` | Live siblings: `join_with_code_digest`, `join_with_code_row`. |
| `courses/votes.py:70-100` | `get_voted_submission_ids`, `get_project_vote_counts` | |
| `courses/services/certificates.py:392-416` | `write_urls_to_cmp` | A legacy write-back to CMP; legacy code that `AGENTS.md` says to remove. |
| `courses/views/course_leaderboard_data.py:462-476` | `current_student_page_number_for_leaderboard` | |
| `courses/views/course_projects.py:133-146` | `get_projects_for_course`, `get_projects_for_courses` | |
| `courses/services/viewer_state.py:74-84` | `viewer_snapshot` | |
| `courses/views/site_project_gallery.py:762-771` | `project_max_score` | |
| `courses/templatetags/course_rail.py:69-86` | filters `module_number`, `module_title` | No template uses either. |
| `courses/models/homework.py:424-426`; `courses/models/project.py:782-784` | `get_stat_fields` | |
| Small items | `rollover_label`, `default_intent` (`courses/services/self_paced.py:150-161`); `is_confirmed` (`courses/services/email_verification.py:98-104`); `merged_member_context` (`courses/deadline_reminder_payloads.py:160-164`); `markdown_has_mermaid` (`courses/registration.py:334-337`); `homework_stats_page_data` (`courses/views/homework_statistics.py:86-87`); alias `_save_registration_if_valid` (`courses/views/registration.py:80`); `RULES_FIELD_NAMES` (`slack_access/forms.py:239`) | |
| `courses/course_page_contract.py:1-50` | whole module | A test contract that lives in the app package; imported only by one test and one Playwright smoke. Misplaced, not dead in intent. |

### 1.3 Unreachable code and dead knobs

- **`courses/views/cohort_setup.py:76-84`** **[V]**: a second `return (...)`,
  a verbatim copy of the `return` at `:67-75` directly above it.
- **`courses/services/member_home_cache.py:189`** **[V]**:
  `getattr(settings, "MEMBER_HOME_CONTEXT_TTL", …)`. No settings module,
  compose file or workflow defines it; only `override_settings` in tests
  sets it. A test-only knob.
- No `if False` or constant-condition branch exists in either app.

### 1.4 Routes

- **`courses/urls.py:353-357`** **[V]**: `leaderboard_toggle_public_profile`.
  The URL name has no hit outside `urls.py`, tests included. Both templates
  post to the cohort variant (`cohort_leaderboard_toggle_public_profile`,
  `courses/urls.py:126`). A duplicate POST route nothing links to.
- `courses/urls.py:333-337`, `family_projects_all`: redirect-only, reversed
  only in two tests. Deliberate legacy 301 per `AGENTS.md`; listed for
  completeness, not for removal.

### 1.5 Outside the two apps, found on the way

- Templates with no reference: `templates/events/qna/_icon_qna_shrink.html`,
  `_icon_qna_sun.html`, `templates/public/_event_description.html`,
  `templates/review/_event_card.html`.
- Test fixtures in the production template tree:
  `templates/public/catalogue_fixture.html`,
  `templates/management_api/credential_fixture_away.html`.

### 1.6 Management commands with no invocation (lower confidence)

No call in `deploy/`, `.github/`, `scripts/`, cron config or any runbook.
They may be run by hand, so this is "undocumented", not proven dead.

- No documentation at all: `backfill_course_event_series` (415 lines),
  `send_submission_announcement` (173), `registration_totals_dataops_credential`
  (155), `course_registration_unique_counts` (42), all under
  `courses/management/commands/`.
- Mentioned only in the adoption inventory: `close_peer_review`,
  `set_project_state`, `flag_invalid_project_repositories`,
  `preview_peer_review_email`, `shared_curriculum_inventory`.
- Documented only in `slack_access/README.md`: `monitor_slack_joins`,
  `slack_join_report`, `slack_join_callback_credential`,
  `slack_moderation_lineage_credential`.

---

## 2. Slowest request paths, ranked by likely production impact

Headline: no hot-path N+1 was found on any high-traffic GET. The anonymous
page cache, stamp-keyed content caches and batched homework queries hold up.
The costs that remain are uncached public routes with table scans,
synchronous remote calls on web threads, and per-request CPU on
`@never_cache` routes.

Capacity context: gunicorn `gthread`, 2 threads per worker, timeout 90 s
(`gunicorn.conf.py:29-39`). With the default 4 workers that is 8 threads per
replica, so one stuck remote call takes an eighth of a replica.

### 2.1 Ranked findings

1. **Certificate page: suffix scans, run twice, plus an inline HEAD** **[V]**
   - Route: `GET /certificates/<course_slug>/<year>/<cert_id>`. `@never_cache`
     (`courses/views/certificate_page.py:13`), so crawlers and social
     previews run the view every time.
   - `courses/certificate_pages.py:107`: `url__endswith=…`, i.e.
     `LIKE '%/slug/year/id.pdf'`. `Certificate.url` is a plain `URLField`
     with no index (`cb/curriculum/models.py:637`). A leading-wildcard `LIKE`
     cannot use a btree in any case.
   - The view calls it at `certificate_page.py:15` and again inside
     `enrollment_for_address` (`certificate_pages.py:118`).
   - Fallback `certificate_pages.py:132`: `certificate_url__endswith` over
     the enrollment table, for legacy certificates and every 404 probe.
   - `certificate_pages.py:94`: `requests.head(url, timeout=3)`. Success is
     cached; the `RequestException` branch (`:96-97`) returns without
     caching, so a failing file host costs up to 3 s on every request.
   - Fix: pass the certificate loaded at `certificate_page.py:15` into
     `enrollment_for_address`; build the exact URL and filter by equality
     with a btree on `Certificate.url` and a partial btree on non-empty
     `Enrollment.certificate_url`; negative-cache the HEAD failure for a few
     minutes.

2. **Email open pixel and click redirect proxy to Relay** **[V]**
   - Routes: `GET /t/o/<token>.gif`, `GET /t/c/<token>`.
   - `cb/mail/views.py:49` → `record_open`, `timeout=2.0`
     (`cb/mail/relay_links.py:154`); `views.py:64` → `record_click`,
     `timeout=3.0` (`relay_links.py:162-171`).
   - One Relay round trip per open, arriving as a burst after each cohort or
     newsletter send, nothing cached. When Relay nears its timeout, about 4
     opens per second saturates a replica.
   - Fix (in `community-base`): return the GIF at once and record the open
     off-thread, or point the open URL at Relay directly; for clicks,
     redirect first and record after.

3. **Cohort unit page loads every unit's markdown and re-renders per request** **[V]**
   - Route: `/courses/<family>/<cohort>/modules/<module>/<unit>`.
   - `courses/services/unit_links.py:97-103` loads every unit of the cohort
     as full rows, `content_markdown` included, only to build a path-to-URL
     map. `courses/views/unit.py:110` runs the markdown renderer and
     sanitiser on every request.
   - Query count is constant (about 8); the cost is the volume: all lesson
     markdown of the cohort per view.
   - Uncertainty: applies to cohorts on the module curriculum format only.
     How many live cohorts use it was not determined.
   - Fix: `.only("source_path", "slug", "module__slug",
     "module__cohort__identifier", "module__cohort__course__slug")` at
     `unit_links.py:97`; defer `content_markdown` in the rail queries at
     `courses/views/module.py:44`, `:57`; cache rendered HTML keyed by unit.

4. **Leaderboard: whole cohort unpickled to show 100 rows** **[S]**
   - `courses/views/course_leaderboard_data.py:407` reads one cache entry
     holding every visible enrollment; `:50` paginates in Python; `:62-66`
     scans linearly for the current learner.
   - Anonymous GETs are page-cached. Signed-in learners pay it on every view.
   - Fix: store per-page entries plus a small id-to-position map.

5. **Wrapped share card PNG drawn on every request** **[S]**
   - Route: `/courses/wrapped/<year>/s/<token>/card.png`, `@never_cache`
     (`courses/views/wrapped.py:207`).
   - `courses/wrapped_statistics/share.py:113-154` draws a 1200×630 image and
     saves with `optimize=True` (`:153`). It is the `og:image` of every
     shared recap (`courses/templates/courses/shared_wrapped.html:15`), and
     Wrapped season is now.
   - Fix: cache the bytes keyed by share and data stamp; delete on revoke.

6. **`/internal/jobs/run` runs non-worker-owned handlers on a web thread** **[V]**
   - `core/jobs_ingress.py:147-153`: only handlers in `WORKER_OWNED_HANDLERS`
     are acknowledged as queued; all others run via `run_intent` in the
     request.
   - `slack_access.join-flow-enqueue` and `join-flow-reinstate`
     (`slack_access/enforcement.py:63-64`) are not in that set **[V]**. They
     call the Moderator client with retries and backoff
     (`slack_access/moderator.py:146-164` **[S]**), about a minute worst case.
   - The remaining handlers outside the set were not enumerated.
   - Fix: add both to the worker-owned set, or invert the rule to an
     allowlist of fast database-only handlers.

7. **Survey tree and certificate images call the banner generator with a 90 s timeout** **[S]**
   - `surveys/views.py:979`, `:1002` → `surveys/tree.py:200-226` →
     `core/banner_generator.py:119-124`; timeout from
     `website/settings/base.py:974`, equal to the gunicorn timeout.
   - Cached 30 days once rendered; nothing pre-renders, and the PNG is the
     page's social image, so preview bots trigger cold renders.
   - Fix: render in a worker job at submit; serve cache-or-503.

8. **Certificate name correction renders and uploads every certificate inside the POST** **[S]**
   - `cb/coursework/certificate_reissue.py:379` →
     `courses/services/certificate_unification.py:160-229`. Per certificate:
     two renders with up to four attempts and sleeps
     (`courses/services/certificates.py:179-198`), two `put_object` calls on
     a `boto3` client with no timeout config (`:246-251`), one CloudFront
     invalidation.
   - A retry chain can pass the 90 s gunicorn timeout and kill the worker
     mid-reissue.
   - Fix: keep the audit rows in the request, dispatch one worker job per
     item. The `PENDING` status and retry view already exist.

9. **Media routes** **[S]**
   - Cold variant: `content/media_variants.py:227-293` does an S3 GET, a
     resize and encode, and an S3 PUT on a GET request.
   - Originals: `content/public_views.py:3435` reads and hashes the whole
     file before `:3437-3441` checks `If-None-Match`, so a 304 still costs a
     full read.
   - Fix: return the 304 from the record checksum before reading; on a
     double variant miss, redirect to the original and enqueue.

10. **Referral pages: uncached cohort-wide aggregate plus a per-reward N+1** **[S]**
    - `courses/views/referrals.py:113`, `:169` are `@never_cache`;
      `courses/services/invite_links.py:551-578` runs a `GROUP BY` with
      `COUNT(DISTINCT …)` over the cohort's referred registrations on every
      request.
    - `courses/services/referral_progress.py:376` uses
      `select_related("event")` only; `event.operator_config` is then one
      query per reward.
    - Fix: cache the standings for a minute or more;
      `select_related("event__operator_config")`.

11. **`/health/ready` re-scans the events table per process every 5 minutes** **[S]**
    - `events/publication.py:154-188` iterates every non-archived event with
      its full description and filters in Python. Memoised per process
      (`core/views.py:557-558`); a failure is not memoised (`:580-581`).
    - Fix: push the predicates into SQL.

12. **Event catalogue stamp runs six whole-table aggregates after every event or registration write** **[S]**
    - `events/queries.py:679-688`, two of them `COUNT(*), MAX(updated_at)`
      over both registration tables. The code comment at `:630-632` records
      27–37 ms for the slowest.
    - Per write, not per request; peaks during registration bursts.

13. **Registration POST does a synchronous MX lookup with a per-process cache** **[S]**
    - `courses/email_validation.py:107-110`, 1.2 s limit; `_MX_CACHE` is per
      worker (`:41-43`), so it is cold after every release and recycle.
    - Fix: back it with the shared cache.

14. **`site_context` context processor repeats queries the view already ran** **[S]**
    - `core/context_processors.py:207-222` queries `Cohort` unless the view
      set `request._resolved_cohort`; seven cohort views do not.
      `:251-262` costs three queries on the registration route.
    - One to three indexed queries per signed-in render. Cheap, but it is the
      widest multiplier in the list.

15. **Lower traffic, same pattern** **[S]**
    - `/newsletter`: markdown and sanitiser per FAQ entry per request
      (`core/views.py:627-649`). Fix: memoise `render_article_faq_answer`.
    - Survey results: `surveys/views.py:884` materialises every response and
      tallies in Python on a `@never_cache` route.
    - Signed-in project stats: `get_or_create` on the primary plus a `COUNT`
      per GET (`courses/assignment_statistics.py:236-238`).
    - Remote call while holding a row lock: host "end stream"
      (`event_livestream/host_views.py:104-114`, 30 s timeout).
    - Wiki `graph.json`, `search-corpus.json` and the wiki sitemap bypass the
      page cache (`core/page_cache.py:282-283`).

16. **Operator-only N+1s** **[S]**
    - `api/views/homework_exports.py:23`: `.values()` on a prefetched
      relation rebuilds the query per submission; 2 + N queries.
    - `studio_courses/views/view_models.py:209`: whole cohort materialised,
      paginated in Python.

### 2.2 Checked and fine

- All 27 middleware entries: none queries or calls out per request beyond
  the session and user read (2 statements for a signed-in request).
- Context processors other than item 14: navigation and announcements come
  from a tiered cache.
- Anonymous page cache hit: one shared `get_many`, no database, no render.
- Home, blog, books, people, podcast, wiki, docs, FAQ, search, course list,
  family and cohort pages, project gallery, score breakdown, member home
  (cached per member for an hour), homework GET and POST, peer review, Q&A
  polling, event detail and registration.
- No Slack API call in any request path.
- Indexes confirmed present on the main lookup keys (enrollment, registration,
  cohort, homework, project uniques; user and email upper-case indexes).

### 2.3 Not covered

Studio and management-API internals beyond item 16; the cold body of
`_family_public_context` (`courses/views/course_page_context.py:2598-3140`);
`courses/views/registration_panel.py` and `slack_access/join_methods.py`
query by query.

---

## 3. Trailing-slash inconsistencies after the no-slash flip

Method: all 1,200 URL patterns were dumped through the Django resolver, and
every slash-ending internal path literal in tracked source files was resolved
in both spellings. Database-held content was not checked.

### 3.1 Established rules

- `APPEND_SLASH = False` (`website/settings/base.py:447`) **[V]**; no global
  slash normaliser.
- Owner decision of 2026-12-22: no trailing slash, the slash form 301s, home
  stays `/` (`_docs/design/canonical-urls.md:3-21`).
- `page_routes()` declares both spellings under one name so `reverse()`
  yields no-slash and GET on the slash form 301s (`core/page_routes.py:12-36`).
- Deliberately slash-form: `/`, `/admin/…`, `/studio/…`, `/accounts/…`,
  `/api/…`, onboarding and registration confirmation flows, live Q&A,
  `/p/<code>/`, health probes, static and media.

### 3.2 Result

| Group | Count |
|---|---|
| Template `href` / `action` / `hx-*` / canonical / og attributes | 0 |
| Email templates | 0 |
| Static JavaScript | 0 |
| Production `reverse()` or `{% url %}` that yields a redirecting slash route | 0 |
| Redirects whose target is slash-form (double hop) | 0 |
| Emitted or advertised URLs | 3 |
| Operator hints and stored-destination policy | 3 lines |
| Studio visible labels | 2 |
| Route-level inconsistencies | 5 |
| Import and tooling literals | about 25 in 8 files |
| Stale comments and docstrings | about 150 lines |

### 3.3 What remains

**Emitted or advertised**

- `services/course_mcp/server.py:108` **[V]**:
  `website_url="https://datatalks.club/courses/"`. Advertised in MCP server
  metadata; 301s to `/courses`.
- `content/wiki_reader.py:263` **[V]**: fallback `f"/{SECTION_WIKI}/{slug}/"`
  when a wiki row has no `public_path`. Feeds wiki card links; 301 per click
  when it fires.
- `templates/public/legal/privacy.html:227` **[V]**: link text reads
  `/academy/privacy/` while the `href` is correct. A copied URL 301s.

**Operator hints that invite slash-form data**

- `partners/services.py:130` **[V]** ("Enter a site path such as /courses/.")
  and `partners/models.py:29` **[V]** (help text with `/courses/...` and
  `/community/slack/`). The destination is stored as typed, so a partner link
  to `/courses/` is a double hop: `/p/<code>/` → `/courses/?partner=` →
  `/courses`.
- `scripts/staging/event_description_link_policy.py:227-228` **[V]**: the
  allow-list keeps `"/docs/"` and `"/faq/"`, while the same file already maps
  `/blog/`, `/podcast/`, `/courses/` and others to no-slash.

**Studio labels**: `templates/studio/survey_detail.html:9` **[V]** and
`templates/studio/surveys.html:19` show `/surveys/<slug>/` as text; the links
themselves are correct.

**Route-level**

- `certificates/name-correction/` and `…/retry/` (package include): a browser
  page that is slash-only, with no no-slash alias, although the design doc
  lists certificates as slashless. `accounts/views/account_settings.py:52`
  **[V]** prints the slash path.
- `courses/self-paced/stay/<token>/`, `…/registration/<id>/`,
  `…/continue/<id>/` (`courses/urls.py`): slash-only and not named in the
  exclusion table.
- `faq/<course_slug>/` (`website/urls.py:318`): slash-only legacy alias.
- `website/urls.py:241-252` **[V]**: the names are inverted. `mediakit/` is
  named `media-kit` and `mediakit` is named `media-kit-slash-redirect`, so
  `reverse("media-kit")` gives the slash form. No template uses it.
- `courses:course` (`website/urls.py:71-78`) reverses to `/courses/<slug>/`,
  a redirect; used only in tests.

**Spec contradiction**:
`_docs/specs/02-url-link-seo-compatibility.md:70` **[V]** still says "Docs
retain pretty trailing-slash paths under `/docs/`". That contradicts the
owner decision and the code. `_docs/specs/` is the stated authority, so this
line is the most likely source of a future regression.

**Storage still slash-form, masked at render**: docs rows are stored with a
trailing slash (`content/sync_parsers/docs.py:402`,
`content/docs_rendering.py:35`, `:110`) and stripped on output by the
`page_path` filter and `.rstrip("/")` calls. Any new consumer that skips the
filter leaks the slash form. Academy paths are normalised at parse and read.
Articles, wiki bodies, event descriptions and lessons have no normaliser, so
slash-form links inside database content pass through unchanged.

**Tests**: 487 slash-form literals for flipped routes sit in test files; none
asserts that production code emits one. Stale fixtures worth cleaning:
`academy/tests/content.py`, `core/tests/test_indexnow.py:152`,
`test_support/fixtures/public/crawler-index-v1.html:10`,
`partners/tests/test_partner_codes.py:70`, `:90` (pins slash destinations as
accepted).

---

## 4. Tests that assert implementation details: top 10

Repo-wide numbers (regex and AST heuristics, upper bounds): 1,128 test files
with about 12,080 tests; `.read_text(` 600 times in 183 test files;
CSS-declaration-shaped assertions about 387 in 101 files; `patch(` targets
that are `_private` names 328 in 106 files; `assert_called*` / `call_args`
1,130 in 206 files.

Three patterns turned out mostly fine on reading: query counts (nearly all
are named budgets, the count is the point), `dtc_cli` mocks (at the HTTP
boundary), and `hasattr` (platform guards). Deliberate lint-as-test guards
(design tokens, CSS budgets, page shell) are not ranked unless they are
brittle or give false confidence.

1. **`core/tests/test_deployment_workflow.py`: byte-hash seals and workflow text counts** **[V]**
   - `:312-326` asserts `sha256(pyproject.toml)` equals a constant; `:1146-1171`
     does the same for `uv.lock`, four `deploy/` files and two test files;
     `:468` asserts `workflow.count("id-token: write") == 7`.
   - All 35 tests in `DeploymentWorkflowContractTests` assert on `ci.yml`
     text or file hashes. `scripts/reseal_contracts.py` rewrites the expected
     hashes, so a pass proves only that the script was run.
   - 218 commits touch the file, 143 in the last 60 days **[V]**.
   - Breaks on: a comment in `pyproject.toml`, any `uv lock`, a reordered
     YAML key. Misses: a broken dependency set that was resealed.
   - Part of the pinned path is disabled: `ci.yml:1534` is `if: ${{ false }}`
     **[V]**.
   - Instead: parse `pyproject.toml` and the workflow, assert the policy and
     the job graph (`needs`, `if`, `permissions`).

2. **`core/tests/test_homepage.py::HomepageDesignReviewTests` (`:1474-1667`): layout as CSS strings** **[V]**
   - `:1525-1533` "latest cards align bylines at the bottom" means
     `"margin-top: auto;"` appears in a regex-extracted rule body. About 11 of
     14 tests in the class work this way.
   - Breaks on: moving the inline `<style>` to a stylesheet, merging
     selectors. Misses: a later rule or media query that overrides it.
   - Instead: Playwright at 390, 1440 and 1920 px asserting bounding boxes
     (titles share a `y`, bylines share a bottom edge). This is also what the
     screenshot rule in `AGENTS.md` checks by hand.

3. **`courses/tests/test_design_system_tokens.py`: CSS and JS source standing in for accessibility** **[V]**
   - `:306-323` "copy control hides at rest without leaving the tab order"
     means `"opacity: 0;"` is present and `"display: none"` is absent;
     `:406-416` asserts `'setAttribute("aria-label", "Copy code")'` is in the
     script. 8 of 9 tests.
   - Misses: a script that throws before attaching the button.
   - Instead: Playwright on a lesson page: Tab reaches a button named "Copy
     code", clicking it copies the block.

4. **`courses/tests/test_submission_design.py`: template source where a render is available** **[V]**
   - `:205` asserts `'<h1 id="submission-heading">{{ homework.title }}</h1>'`
     is in the template source; `:254` asserts `"{% csrf_token %}"` is in the
     source. 8 of 11 tests.
   - Misses: a form or token inside a branch that never renders.
   - Instead: GET the page as an enrolled learner, assert the response has a
     POST form with a CSRF input, then POST it.

5. **`event_qna/tests/test_qna_present_ui.py`: JS statements as assertions** **[V]**
   - `:169-170` asserts `"count.textContent = String(item.score);"`;
     `:200-201` asserts function names `layoutQueue`, `updateMoreNote`. 7 of
     12 tests. The file path is relative to the working directory (`:168`).
   - Breaks on: renaming a local variable. Misses: a script that paints the
     wrong field.
   - Instead: Playwright on the present page with two seeded questions.

6. **Template-wiring pins: `{% include %}` literals** **[V]**
   - `courses/tests/test_button_migrations.py:34-40`: 15 templates must
     contain `'{% include "core/_button.html"'`. Same family:
     `core/tests/test_stage_card_partial.py`,
     `courses/tests/test_certificate_section.py`,
     `courses/tests/test_content_surface_design.py`,
     `courses/tests/test_course_page_partials.py`.
   - This contradicts the rule it guards: `AGENTS.md` prescribes
     `{% button %}`, and migrating a listed template to the tag fails the
     test.
   - Instead: render each page and assert a `.cta` element with the expected
     label and target.

7. **`core/tests/test_worker_execution.py`: warm-up verified with every warmed function mocked** **[V]**
   - `:63-118` patches the catalogue, wiki and FAQ loaders and asserts 17
     `assert_called_once_with()`, including magic arguments
     (`"/images/_warmup"`, `"/wiki/_warmup"`).
   - Misses: a warm-up that calls everything and leaves the caches cold,
     because every real function is replaced.
   - Instead: run the real warm-up on seeded data, then assert the first GET
     of an FAQ, wiki and person page stays inside the warm query budget.

8. **`core/tests/test_cmp_style_deployment.py`: text assertions on a retired pipeline** **[V]**
   - `:32` asserts `"&& false"` is in `deploy-prod.yml`, that is, that the
     job is disabled. 10 of 22 tests assert substrings of ECS-era scripts.
   - Production ships through `deploy-coolify-prod.yml`. These tests keep
     dead workflow text frozen and fail if someone deletes it.
   - Instead: delete with the ECS path.

9. **`core/tests/test_interactive_surfaces.py`: enforces a class name whose behaviour was retired** **[V]**
   - `:71-81` requires the string `interactive-lift` on every `<button>` in
     six template roots; the class is now only a colour transition
     (`core/static/core/css/design-system.css:2189-2191`), and the stylesheet
     comment says cards carry it "so the contract tests can find" them.
   - The regex reads `class="…"` in source and cannot see classes produced
     by a template tag.
   - Instead: Playwright hover and focus on key pages asserting no transform
     and no box change.

10. **`courses/tests/test_project_gallery_shared_prefetch.py`: cache method names and key fragments** **[V]**
    - `:987` asserts `counting.calls == ["get_many", "set"]`; `:985` clears a
      private module global; other tests assert pickle container types.
      About 20 of 34 tests.
    - The round-trip budget is legitimate. The method names, key fragments
      and container types are the current implementation of it.
    - Instead: keep `len(calls) <= 2` and the size bound, drop the names.

Runners-up, one line each:

- `core/tests/test_page_cache_families.py:349-353`: `inspect.getsource` plus
  a regex that pins a local variable name.
- `slack_access/tests/test_pending_reminder.py:580-594` and
  `courses/tests/test_relay_client_contract.py:21-28`: AST "no send inside a
  `for`" and `source.count(…) == 1`.
- `onboarding/tests/test_primary_statements.py:389`, `:1043`, `:1070`: pins
  CTE alias names inside otherwise fair statement budgets.
- `ci/tests/test_workflows.py`: substring pins on workflow `run:` scripts.
- `core/tests/test_member_home.py`: cache hit and miss observed through a
  logger name, 19 `assertLogs`.
- `accounts/tests_account_settings.py:34-58`: JS source strings and
  `str.index` as an ordering proof.
- `content/tests/test_public_template_source.py:65-73`: asserts template
  source formatting, which no visitor sees.
- `tests_ci/test_quality_contract.py:48`: asserts the SHA-256 of its own
  checked-in fixture.
- `courses/tests/test_development_content_import.py`:
  `body.close.assert_called_once_with()` ten times.
- `event_qna/tests/test_submit_preview.py`: asserts a private topic helper on
  both sides of the comparison.

---

## 5. Background tasks that can die without an operator-visible record

### 5.1 What counts as a record here

- **No error tracker is configured.** There is no Sentry, Rollbar or
  OpenTelemetry in `pyproject.toml` or settings. Logging is one console
  handler, JSON to stdout (`website/settings/base.py:414-444`), with no
  `AdminEmailHandler`. So a log line at any level reaches nobody, and is not
  treated as a record below.
- `/health/ready` checks configuration, database and migrations only
  (`core/views.py:590-601` **[V]**). It says nothing about the worker or the
  queue.
- Records that do exist: a `DEAD` `JobIntent` or `EmailDelivery` row (pull
  only, in Studio); the hourly dead-work mail (`core/dead_work.py`,
  `deploy/monitors/`); the mail canary (stale after 100 minutes,
  `core/mail_canary.py:65`); ops-alert mails through Relay
  (`core/operator_alerts.py`).
- The queue core is sound: the intent is inserted in the caller's
  transaction, a failed submit leaves the row pending, a crash mid-job is
  recovered by the 300 s lease and the sweep, and attempts end in a terminal
  `DEAD` state (`cb/jobs/dispatch.py:31-90`, `cb/jobs/runner.py:53-240`).

### 5.2 Ranked findings

1. **Mail that ends `ambiguous`, `retryable` or `pending` is counted by no monitor** **[V]**
   - `cb/mail/backends/relay.py:75-77`: a Relay acknowledgement timeout sets
     the delivery `AMBIGUOUS` and raises a permanent error; the job is dead
     on the first attempt. `:78-80`: a retryable error sets `RETRYABLE`;
     after 12 attempts (about 2 h 25 m of backoff) the job is dead and the
     delivery stays `RETRYABLE`. A generic exception leaves it `PENDING`.
   - `core/dead_work.py:82` excludes `cb_mail.deliver` jobs with the comment
     that the dead delivery is counted below; `:88-96` counts only
     deliveries in state `DEAD`. The three states above are in neither.
   - `_docs/runbooks/newsletter-sync.md:54-56` says the dead-work alert
     reports ambiguous deliveries. The code does not.
   - Consequence: in a Relay slowdown longer than about 2.4 h, registration
     confirmations, verification links and score mails are permanently
     unsent and no notice counts them. The canary reports the outage, not
     the lost mail.

2. **Every schedule can stop with no row and a fresh heartbeat** **[V]**
   - `core/management/commands/jobs_worker.py:73-81` wraps
     `recover_launches_from_old_workers()` and `dispatch_due_schedules()` in
     one `try`. An exception in the first prevents all scheduling, every
     tick. The log carries only the exception type. The heartbeat is touched
     at `:72`, before the step, so it stays healthy.
   - `website/settings/worker.py:45` **[V]**: `RELAY_SYNC_SCHEDULES` defaults
     to true. If the worker environment lacks `=false`, the local schedule
     list is empty and nothing fires (`core/worker_schedules.py:91-94`
     **[S]**), with no log.
   - A fire older than 60 minutes is dropped (`core/worker_schedules.py:32`
     **[S]**), so a daily schedule inside a longer outage is skipped that day.
   - Consequence: deadline closing, reminders, livestream reconcile, digests
     and both health jobs stop. The health jobs are the watchers, so they
     stop too. The only backstop is the canary going stale.

3. **Studio "message event registrants" reports "sent N" through the console backend** **[V]**
   - `events/admin_services.py:1966-1973` calls `django.core.mail.send_mail`
     per recipient. `EMAIL_BACKEND` is the console backend at
     `website/settings/base.py:647`; only `test.py:38` and
     `local_review.py:22` override it, and it is not read from the
     environment.
   - The service is wired as a Studio capability
     (`events/admin_capabilities.py:312`).
   - No `EmailDelivery`, no job. The operator sees success; recipient
     addresses and the body go to container stdout, which also breaks the
     "no email addresses in logs" rule in `AGENTS.md`.
   - Caveat: a deployment could swap the backend outside the settings
     modules; nothing in the repo does.

4. **`events.expire_registration_verifications` never runs** **[V]**
   - Registered at `cb/events/jobs.py:400-405`; absent from the allowlist in
     `website/settings/worker.py:46-99`, and nothing in the site calls it.
   - Consequence as traced **[S]**: `pending_verification` seats persist and
     count against `max_participants`
     (`event_registrants/signup_events.py:95-98`).
   - Same class, not traced further: `coursework.expire_pooled_reviews` and
     `coursework.form_pooled_batches` (`cb/coursework/pooling.py:230`, `:238`).

5. **Post-commit single-attempt mail with no durable row before it** **[V]**
   - Certificate-ready mail: `api/views/enrollment_certificate_delivery.py:26-32`
     registers one `on_commit` per enrollment. A raise or a worker death
     mid-loop leaves the rest without a delivery row. A re-run does not
     repair it, because the notify check is false once the URL is stored
     (`api/views/enrollment_certificate_updates.py:219-225` **[S]**).
   - Enrollment confirmation: `courses/services/enrollment.py:45-46`,
     registered only when the enrollment was just created, so never repeated.
   - Download and course-interest confirmation:
     `accounts/services/course_interest.py:266-277` commits
     `confirmation_sent_at=now` and the token digest first; the raw token
     exists only in the `on_commit` closure. A lost callback leaves a row
     that looks mailed, and a resubmit inside the cooldown sends nothing.
   - The durable pattern already exists next to these: the homework path
     inserts the intent in the same statement
     (`courses/services/module_homework.py:1604-1627` **[S]**).

6. **Failure cause is never stored for generic handler errors** **[V]**
   - `cb/jobs/runner.py:297-309`: `last_error="handler_error"` and a warning
     with no exception class and no traceback. The dead-work mail then says
     "N jobs handler_error" and nothing anywhere says why.
     `_docs/audits/2026-12-21-dead-coursework-deadline-reminder.md` is one
     such case that needed host log archaeology.

7. **Handlers that swallow the failure and report success** **[V]** for the first, **[S]** for the rest
   - `core/mail_template_jobs.py:30-35` **[V]**: a Relay error is one warning
     and the handler returns; the intent is `SUCCEEDED`. An edited template
     is never pinned, every 5 minutes, indefinitely.
   - `event_livestream/services.py:428-441`: a prepare failure parks the row
     in `FAILED` with no next attempt, while the reconcile handler keeps
     succeeding. Thumbnail and playlist failures alert; prepare does not.
   - `event_livestream/services.py:821-835`, `:922-929`: the T-10 stream-link
     notice is retried each minute and abandoned at start time. No intent is
     ever created, so nothing can die.
   - `courses/announcement_jobs.py:28-60`: a failed campaign POST becomes
     `ambiguous` on retry and the job succeeds; per-recipient rows already
     say `submitted`.
   - `courses/scoring_jobs.py:48-61`: a failed `score_project` return is
     ignored, and the static key `project-score:{id}` (`:106-112`) makes
     later clicks return the old intent.
   - `content_sync/ci_trigger.py:631-673`: any exception is logged and the
     intent succeeds. Backstop: the GitHub workflow goes red
     (`content-sync.yml:161-174`), with no alert step.

8. **Ops alerts travel on the path they watch** **[V]** for the alert module, **[S]** for call sites
   - `core/operator_alerts.py:103-144`: `notify_operator_alert` raises when
     queueing fails, when suppressed, or when the hourly budget is spent.
     Every caller logs and continues, for example
     `courses/services/registration_contacts.py:44-48`,
     `accounts/services/newsletter_relay.py:415-419`,
     `slack_access/enforcement.py:597-600`.
   - Alerts are mail through Relay, so a Relay outage silences the alerts
     about the Relay outage.
   - `resend_dead_notices` covers only `operator-alert:` keys
     (`core/operator_alerts.py:187-222`), not health, livestream or Slack ban
     alerts.

9. **The dead-work mail has its own silent failures** **[S]**
   - If the send fails, `set -eu` exits the script and the only trace is a
     host log file (`deploy/monitors/dead-work-alert.sh:22`, `:83-84`).
   - Installation is a manual copy (`deploy/monitors/install-dead-work-alert.sh`),
     not part of deploy. A rebuilt or moved host has no cron, which looks
     the same as "nothing dead".
   - `docker ps --filter name=^worker- | head -n 1` (`:65`) can also match a
     staging worker on a shared host. Not verified.
   - One or two dead jobs wait up to 24 h for the digest
     (`core/dead_work.py:38-39`).

10. **`relay-handoffs` poller thread ends permanently on a non-`DatabaseError`** **[V]**
    - `core/job_handoffs.py:91` catches only `DatabaseError`. Django's
      `InterfaceError` ("connection already closed") is a sibling class, so
      it escapes the loop; the `finally` at `:103` closes connections and
      the daemon thread ends. Nothing restarts it or checks `is_alive()`.
    - No work is lost, since the main loop still claims those intents, but
      registration and verification mail then waits behind any long job
      until the container restarts.

11. **Handlers that can outlive the 300 s lease** **[S]**
    - `cb/jobs/runner.py:138-156`, `:313`: a completion after lease expiry
      returns False and the result is discarded; the sweep marks the row
      `lease_expired` and it re-runs or dies although the work finished.
    - At risk: `courses.certificates-reconcile`
      (`courses/certificate_jobs.py:39-65`, renders at up to 90 s × 4 with
      `boto3` on default timeouts), `events.livestream_reconcile`,
      `content_sync.ci.run` with `max_attempts=1`
      (`content_sync/ci_trigger.py:513`).

12. **Boot-time syncs always exit 0** **[S]**
    - `core/post_start_sync.py:74-93`: failures of the schedule sync, mail
      template import and certificate backfill go to stderr only, followed
      by `os._exit(0)`. `gunicorn.conf.py:75-91`, `:137-146` do the same for
      IndexNow and page-cache warm.

13. **Silent success paths that depend on flags** **[S]**
    - Deadline reminders return normally when automation is paused, the
      window has passed or dry run is on
      (`cb/coursework/deadline_reminders.py:125-135`,
      `courses/services/deadline_reminders.py:115-133`); the dedup key means
      it is never queued again.
    - Attendee reminders are capped at 500 claims per 5-minute tick
      (`event_registrants/registrant_mail.py:897`); unclaimed rows become
      `SKIPPED event_inactive` once the event starts.
    - Newsletter consent pushes create their intent after commit
      (`accounts/services/newsletter_relay.py:422-471`).
    - `queue_signup_events` swallows a failed enqueue
      (`event_registrants/signup_events.py:636-639`).

14. **`manage.py jobs_pending_check` exists and nothing runs it** **[S]**
    - `core/management/commands/jobs_pending_check.py` is referenced only by
      `core/tests/test_worker_execution.py:24`. It would automate the manual
      "recheck all claimable states" step from the November review.

### 5.3 Status of the 2026-11-15 worker queue review

| Review statement | Now |
|---|---|
| Dead mail intents were found only by manual query | Partly fixed: the dead-work mail, the canary and a resend command were added. `DEAD` deliveries are reported; ambiguous, retryable and pending ones are not (finding 1). |
| No enabled schedules for the site in Relay | True by design; replaced by worker-local firing, which has finding 2. |
| `/health/ready` verifies web availability only | Still true. |
| A healthy heartbeat does not establish image parity | Still true; only staging has a release-identity gate (`core/staging_worker_gate.py:28-67`). |
| Recheck all claimable states before any worker change | Still manual (finding 14). |
| Worker image, memory and CPU against the runbook | Not verifiable from the repo; the production worker config lives in Coolify. |

### 5.4 Not verifiable from this repository

- `OnFailure=` on the host timers `dtc-website-promote.timer` and
  `dtc-website-content-sync.timer`, which live in another repo.
- The production log driver and retention.
- Who reads the worker heartbeat file, beyond the runbook's description.

---

## Method and limits

- Five parallel read-only passes, one per section, followed by a
  line-by-line re-read of the findings tagged **[V]**.
- Nothing was executed against a server or database; no test was run.
- `community-base` findings were read from the installed `v0.5.66` package.
- Estimates of traffic and cost are judgement, stated as such. A production
  query log or `pg_stat_statements` sample would settle the ranking in
  section 2.
