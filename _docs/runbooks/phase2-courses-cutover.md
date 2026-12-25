# Phase 2 — move `courses.datatalks.club` onto the website

Status: **audit and staging done 2026-12-05; no production write and no DNS/proxy change has been made.**
Phase one (the apex move) must pass live acceptance first, and the operator coordinates one
phase-two switch. Hub intake `83188c2a`.

Companions: [`data-ingest.md`](data-ingest.md) §11–12 (the importers), [`production-data-migration.md`](production-data-migration.md)
(ordering constraints), [`coolify-production-deployments.md`](coolify-production-deployments.md) (release path and rollback),
[`../migration-checklist.md`](../migration-checklist.md) (the freeze-and-final-delta items this makes concrete).

## 1. What the audit measured (2026-12-05, aggregate counts only)

Sources compared, both read-only:

| | Source | Taken |
| --- | --- | --- |
| CMP | Coolify nightly `pg_dump` `contabo-b:/var/backups/coolify-postgres/cmp-pg-shared-20261205T0230+0100.dump.gz`, converted by `~/rds-export/contabo_dump_to_sqlite.py` to `~/prod/rds-export/cmp-20261205-phase2/rds-prod-20261205-142523.db` (53 tables, 1,073,127 rows) | 2026-12-05 02:30 CET |
| Website production | `~/prod/rds-export/website/rds-dtc_website-20261204-200011.db` (the daily dump) | 2026-12-04 20:00 UTC |

| Table | CMP | Website prod | Gap |
| --- | ---: | ---: | --- |
| accounts | 27,722 | 30,609 (includes non-CMP accounts) | email addresses: CMP 27,716 vs 26,556; the account-email import is **not complete** (`account_emailaddress` progress `completed=0` at source id 15,003) |
| course registrations | 45,176 | 44,587 | 589 behind, still growing — CMP is live |
| enrollments | 29,689 | 34,027 (includes pre-CMP history) | 354 CMP rows unresolved to a cohort (see §2) |
| submissions | 41,842 | 14,522 | **missing** |
| answers | 250,909 | 85,591 | **missing** |
| project submissions | 4,975 | 1,646 | **missing** |
| peer reviews | 15,240 | 0 | **missing** |
| criteria responses | 128,163 | 0 | **missing** |
| project evaluation scores | 42,267 | 0 | **missing** |
| per-user Wrapped | 4,219 | 0 | **missing** |

Cause: `CmpHistoryImportProgress` marks seven history tables `completed` with 0 rows (the
2026-11-15 run read an empty source); the 2026-12-02 run only advanced registrations and
enrollments. `scripts/prod/import_cmp_learner_history.py --rescan-source` resets the watermarks
and keeps every existing claim, so a run against the fresh snapshot fills exactly the missing rows.

## 2. Rehearsal result (migrated copy of the prep dataset, 2026-12-05 snapshot)

`import_cmp_content` → `import_cmp_learners --rescan-source` → `import_cmp_learner_profiles --apply` →
`import_cmp_learner_history --rescan-source`, then the history importer again. All exit 0, the
replay created **0** rows.

Rows left unresolved are only these, by design (`production-hosting-and-dns-migration.md` D25,
`cmp_content_import.SKIPPED_COHORTS`) and test fixtures:

| CMP course | enrollments | submissions | project submissions |
| --- | ---: | ---: | ---: |
| `ai-bootcamp-2025` | 39 | 75 | 8 |
| `ai-buildcamp-2` | 30 | 49 | 7 |
| `ai-buildcamp-3` | 46 | 103 | 16 |
| `ai-hero-2025` | 32 | – | 14 |
| `ai-hero-2026` | 29 | – | 25 |
| test campaigns (`notification-verification-…`, `regconfirm-…`) | 1 | – | – |

Plus 2 registrations of those test campaigns. Their answers, peer reviews and scores follow
their parent submissions. Owner decision still required: confirm these five AI Shipping Labs
cohorts stay on CMP/AISL and are **not** part of what `courses.datatalks.club` redirects away
(CMP must keep serving them, or each needs a destination).

The `unresolved` counters in the importer summary are cumulative across runs on one database;
read the per-table `created` and the claim counts, not a replay's `unresolved`.

### Gap found and fixed (commit `71de7f4f`)

The 4,219 per-user Wrapped pages had no `WrappedStatistics` parent, so none imported. The native
calculator does not reproduce CMP's published figures (4,580 participants / 105,872 hours against
CMP's published 4,219 / 1,619,768), and specification 04 keeps historical Wrapped readable as CMP
left it. The history importer now carries CMP's own 2025 row across, closed (`is_final`) with
sharing off, before the per-user rows. A year the database already holds is left untouched.

## 3. Old URLs

Measured against `dev.datatalks.club` with the real course and homework slugs from the snapshot
(153 paths): only `/<cohort-slug>/` redirected (18 of 153); every deeper path — leaderboard,
homework, project, dashboard, enrollment, `calendar.ics`, `/register/<campaign>/`,
`/wrapped/<year>/` — was a 404.

Fixed in `37d710ac` and `509c3163` (`courses/views/course_aliases.py`,
`courses/tests/test_legacy_cmp_paths.py`): `/<cohort>/<page>`, `/<family>/<identifier>/<page>`,
`/register/…` and `/wrapped/…` take one permanent hop to the same path behind `/courses/`, query
string kept, only when a real page serves the target (the catch-all `cohort`/`shared_lesson`
routes are refused as proof, and a cohort identifier must exist). A POST gets **308** so a
submission started on the old host keeps its method and body, and the view is CSRF-exempt (the
token belongs to the old host). When the request arrives on the `CMP_BASE_URL` host the
`Location` is absolute on the canonical origin.

The original cutover plan assumed a running CMP service, old-host API consumers and an app
proxy route. For the retired host, use §3a. Its Traefik 3.7 redirects preserve POST methods.

### 3a. Redirect-only routing for the retired host

The proxy on `contabo-ci-2` answers for the old host. The legacy IP
(`169.58.119.163`) forwards ports 80 and 443 to that node over HAProxy with PROXY protocol.
The site runs on `contabo-c`. The control-node proxy uses Traefik's file provider and
can answer redirects itself without a Docker service on either host.

`scripts/render_courses_host_routing.py` generates `courses-host-website.yml`. It upgrades
HTTP to HTTPS, then sends known links to the apex. Course, registration campaign, Wrapped,
certificate and API links that require a lookup use the apex's `/_retired-courses/` route.
It reuses the site's course aliases, API URLconf and certificate lookup. A path without a
destination goes to `/courses`. This includes the five D25 cohorts unless they are migrated
in a separate, reviewed change. Root links keep their query. The general fallback discards it.

Legacy registration confirmation links use the native confirmation page, which offers a resend
flow for invalid or expired links. The old unsubscribe link carries a Relay token, so the path is
translated to the apex Relay unsubscribe page. Calendar links use the same course alias as
other course links. Certificate mail used the stored certificate URL. Old-host
`/certificates/<course>/<year>/<id>.pdf` links can reach an existing certificate page,
and unrecognized certificate paths go to the catalogue. The old admin landing page goes to Studio.

#### 3a.1 Render and install on the old host's control-node proxy

First confirm production `/health/ready` serves a revision containing the apex lookup route.
Render from a current local SQLite snapshot:

    uv run --frozen python scripts/render_courses_host_routing.py \
        --database .tmp/current.sqlite3 > .tmp/courses-host-website.yml

When using the deployed database, run the renderer read-only through the documented
[one-off runner](coolify-production-deployments.md), then copy the job's `out/output.log`
to `.tmp/courses-host-website.yml` after the job exits 0. The output contains routing rules
derived from public slugs.

    deploy/oneoff.sh run --name courses-host-routing --target production \
        --session <session-id> --follow -- \
        python scripts/render_courses_host_routing.py --runtime-database

On `contabo-ci-2`, back up the active
`/data/coolify/proxy/dynamic/courses-host-website.yml` to a unique filename ending in
`.bak` in the same directory. Stage the reviewed file in that directory with a `.pending`
suffix, and rename it over the active file. Traefik hot-reloads it. Check HTTP and HTTPS
old-host URLs with `curl --location`, including unknown links and the login, registration,
course and calendar routes. To roll back, copy the backup into a new `.pending` file and
rename it over the active file.

`qna-socket.yml` (the Q&A websocket route, `Host(datatalks.club) && PathPrefix(/ws/qna/)` to
`http://dtc-qna-relay:8002`) belongs only on the host that runs `dtc-qna-relay` and is the
`origin.website.datatalks.club` origin: today `contabo-c`, whose copy is the live one. The website
production owner (Developer) owns it there. No other host keeps an active copy. The control node
had a copy from the move whose routers never loaded (`rolling-retry@docker` missing) and whose
service had no reachable server, so the OBS rule `F4_all_backends_down` paged an `OUTAGE` for
`qna-socket@file` on `contabo-ci-2` every ~4 h from 2026-12-16 22:31 UTC although the public
socket answered 101. On 2026-12-18 19:42 UTC (Hub intake `4f537050`) it was removed from the
control node's dynamic directory; the copy is kept beside it as
`qna-socket.yml.bak-20261218-hub4f537050` (Traefik loads only `.yml`/`.yaml`/`.toml`) and in
`/root/backups/`. Do not restore it there: no relay runs on the control node.

The legacy IP host (`169.58.119.163`) runs no Traefik and no containers, only the haproxy TCP
forward above, so its old `/data/coolify/proxy/dynamic/qna-socket.yml` is never loaded and emits
no metric. It was left untouched, together with its `/data/dtc-qna-relay` directory and website
images, as part of that host's rollback material. A rollback that brings the Q&A relay back to a
host must bring this route file with it on the same host.

### 3b. Sign-in continuity is a readiness gate (OAuth)

Live finding: CMP `/accounts/login/` offers Google, GitHub and Slack; the website offers
email/password only, and every provider route 404s on it. `SocialApp` credentials are
intentionally not imported, and no credential record dedicated to website production OAuth exists.
This was a migration-time finding. The retired host now uses the redirect policy in §3a.
The historical OAuth readiness checklist required all four of the following:

1. legitimate provider credentials created for the website production origin (Google, GitHub,
   Slack) and stored through the approved secret store;
2. the callback URLs registered with each provider for the production host;
3. a canary: an operator-owned test account signs in through each provider on the website and
   resolves to the intended existing account (`production-data-migration.md` §5), with the
   email-reauth fallback shown to work;
4. only then is `/accounts/` moved, as its own reviewed routing change.

Phase one is unaffected: it proceeds on its public and email/reauth checks once old URL
acceptance passes.

## 4. Registration proof

Rehearsed locally (scripted, migrated copy of the production-shaped data, test address
`phase2-proof+20261205@example.com`, signed-in member with a confirmed profile, the real view):
`GET /courses/register/de-zoomcamp/` → 200; `POST` → 200; one `CourseRegistration` row (status
`approved`, bound to the account); the page then shows the registered state. Side effects:
exactly two `cb_jobs_jobintent` rows (contact queueing) and nothing in the mail outbox; no worker
runs in production (`coolify-production-deployments.md`), so nothing is sent until one is
started. That is the appropriate side-effect set; it is **not** yet the live proof.

Live proof, after the switch, with a sanctioned `@example.com` address only: register through
`https://courses.datatalks.club/register/<campaign>/` (follow the redirect), then read back the
row by count (`CourseRegistration` for that campaign +1) in Studio, and check the job intents
queued without being claimed. Delete the proof registration afterwards.

## 5. Production import — exact procedure (not yet run)

Preconditions, all required:

- Phase one has passed live acceptance and the operator has scheduled the window.
- A production backup exists and its restore was rehearsed (`production-data-migration.md` §8).
- CMP is **write-frozen** (maintenance or read-only mode on the CMP app, so registrations,
  submissions and API writes are refused). The mechanism is an owner decision — it is not
  documented in this repository and I have not verified one.
- A final CMP snapshot is taken **after** the freeze: an on-demand Coolify backup of the CMP
  database, then `contabo_dump_to_sqlite.py --remote contabo-b:<that file>` into a fresh
  directory. The nightly dump is not a final delta: it is up to 24 h old.

Run, from the production web container, with the two flags that must agree
(`--deployment-target website-production --allow-production-write website-production`), in this
order, each against the same final snapshot and **with `--dry-run` first**:

1. `scripts/prod/sync_course_repositories.py` — pull every course repository (data-ingest §11 step 0).
2. `scripts/prod/import_cmp_content.py --source <snapshot>`
3. `scripts/prod/import_cmp_learners.py --source <snapshot> --rescan-source`
4. `scripts/prod/import_cmp_learner_profiles.py --source <snapshot>` then `--apply`
5. `scripts/prod/import_cmp_learner_history.py --source <snapshot> --rescan-source`
6. Run step 5 a second time; it must create **0** rows.
7. Pull the course repositories once more.

No email is sent: the importers suppress outbound notifications, and production has no worker.
No secrets are copied: `socialaccount_*` and password hashes stay on the never-import list.
Because `import_cmp_learner_history` binds to the snapshot's SHA-256, the SHA of the final
snapshot is the identifier to record.

Counters to record before and after, **by course**, aggregate only: accounts, registrations,
enrollments, submissions, answers, project submissions, peer reviews, criteria responses,
evaluation scores, Wrapped rows, certificates (`Enrollment.certificate_url` non-empty), and the
per-course leaderboard top-1 score. Acceptance: CMP counts equal website counts for every
in-scope course, minus exactly the rows in §2. No duplicate: for every table the claim count
equals the created count and the second run is a no-op.

### Recovery point and delta

- Today's best RPO is the nightly dump: 02:30 CET, up to 24 h of CMP writes behind.
- With the freeze and an on-demand dump, RPO is **0** for everything CMP accepted before the
  freeze. Nothing is accepted between the freeze and the switch, because CMP is frozen.
- The delta is idempotent: claims (`CmpHistoryClaim`, `CmpLearnerClaim`) map source id → target
  row, so a re-run attaches or skips and never duplicates.

## 6. Historical CMP data-cutover checklist

Use §3a.1 for changes to the retired host's routing file.

1. [ ] Phase one live acceptance recorded; the operator names the switch window.
2. [ ] `courses.datatalks.club` added to the website app (§3.1); old host still pointing at CMP.
3. [ ] Backup of the website production database taken; restore rehearsed.
4. [ ] CMP write-frozen; freeze time recorded.
5. [ ] Final snapshot taken and converted; SHA-256 recorded.
6. [ ] §5 steps 1–7 run through the authorised production path; counters recorded by course.
7. [ ] Counters reconcile (§5); second history run created 0 rows.
8. [ ] `/health/ready` reports the expected source SHA; homepage and one course page return 200.
9. [ ] Parity probes from the old URL list return one 301 (GET) to a 200 page: leaderboard,
       homework, project, dashboard, calendar, register, wrapped, for every in-scope cohort.
10. [ ] Authentication continuity: a staff member and a learner sign in with Google/GitHub as on
        CMP (`production-data-migration.md` §5); an in-flight homework answer saved before the
        freeze is visible after the switch.
11. [ ] Switch: point `courses.datatalks.club` at the website app (§3.1–3.3). Time recorded.
12. [ ] Live proof: sanctioned test registration through the old host (§4); homework/project POST
        to an old URL returns 308 and lands.
13. [ ] CMP stays read-only and **not deleted** through the rollback window; no migration mail sent.

## 7. Historical CMP data-cutover rollback

Use §3a.1 to restore the prior retired-host routing file.

Triggers (from the roadmap): unexplained URL failures, elevated 5xx, registration or enrollment
failure, authentication failure, score or data corruption, email duplication.

- **Before step 11:** nothing to undo on the live host. CMP is only frozen — unfreeze it. The
  imported rows stay (the importers are additive and keyed by claims); they are inert until the
  switch.
- **After step 11:** point `courses.datatalks.club` back at CMP (the old Coolify app is untouched
  and still holds all of its data) and unfreeze it. Do **not** restore the website database over
  the new writes, and do not reverse the imported data.
- **Writes the website accepted after the switch** (registrations, enrollments, submissions) are
  not in CMP. Before re-pointing, export their counts by course and the rows through the
  reviewed path (not a manual shell dump), and the operator decides per course whether to replay
  them into CMP or keep the website authoritative and re-point only the unaffected routes.
- Hold the website's email jobs and reconcile Relay before resuming (the roadmap's rollback rules);
  never run two senders.
- Application rollback of the website image uses the follower's verifier
  (`coolify-production-deployments.md`); it does not touch DNS.

## 8. Not yet verified (be explicit)

- Authenticated CMP behaviour and in-flight submissions on the live site (no production
  credentials were used; the route contract itself records that probes were not performed).
- Protected webhooks and automation: which external producers write to CMP (Datamailer events,
  GitHub course-repository webhook, scoring/automation clients) and that each has a new target.
  `/api/webhooks/github` exists on the site (405 on GET); the Datamailer routes
  `/api/datamailer/events` and `/api/datamailer/send-audits` are **404** on dev — the roadmap
  retires Datamailer in favour of Relay, so each consumer needs an explicit disposition.
- Notification and approval policies per active cohort (approval-gated campaigns).
- Hub intakes `15779627` (CMP parity) and `d67c2747` (history import): not readable from this
  worker (403, not referenced by this intake); an operator should append their facts to `83188c2a`.
