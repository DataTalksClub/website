# Live website production on Coolify

Status updated 2026-12-07 (intake `49d4fac9` — `t4302u`..`t4308u`). Design
authority: `_docs/ci-cd-release-design.md`. The legacy AWS ECS workflows
(`deploy-dev.yml`, `deploy-prod.yml`, `ci.yml`) do not deploy Coolify.

## Trunk release path (`main` -> `dev <= 1m` -> instant same-digest `prod`)

1. **Trunk-only, no PR hold (`t4013u`):** Check out the commit you want to ship,
   keep the tracked tree clean, run the relevant core tests locally, and push
   straight to `main` (`git push origin HEAD:main`). The versioned `pre-push`
   hook (`scripts/prepush_gate.py`) enforces fast static checks (`ruff`, `mypy`,
   `makemigrations --check`, `manage.py check`, database portability, copy lint).
2. **Build once & sub-minute `dev` rollout (`<= 60s`):**
   `.github/workflows/deploy-coolify.yml` (`deploy` job on `[self-hosted, contabo]`)
   builds `ghcr.io/datatalksclub/website:YYYYMMDD-HHMMSS-<7sha>` once using hot
   local BuildKit layer cache, pushes the immutable digest (`sha256:...`), and
   points `website-staging` (`wodajblzizrjunwme3ossav3`, `dev.datatalks.club`)
   at that prebuilt image (`docker-compose.coolify.yaml`, zero host rebuild).
   `dev` updates monotonically forward on `main` and reaches
   `https://dev.datatalks.club/health/ready` in `<= 1 minute`.
3. **Parallel core gates & digest certification (`~1.5–2.5m`):**
   In parallel on the same `GITHUB_SHA`, `deploy-coolify.yml` runs:
   - `test` (`ruff`, `makemigrations --check`, `manage.py check`, copy lint, CI/deploy pytest contracts)
   - `core-django` (2 shards of curated `ci/core_test_gate.py` backend/integration modules with cached SQLite template DB)
   - `core-postgres` (PostgreSQL 16 locking & event completeness checks)
   - `core-playwright` (`pytest -m core_gate`, 4 essential journeys: course registration + email confirm, sign-in, course page view, homework submit)

   When `deploy` + every core gate pass, `certify-release` publishes the
   `certified-release` artifact (`version`, `source_sha`, `image_digest`). If a
   core gate fails after `dev` updated, `certify-release` automatically rolls
   `dev` back to the newest certified green digest. Cancelled runs on older
   commits never block a newer certified commit.
4. **Batched same-digest `prod` promotion every 30 minutes (zero rebuild / zero re-test):**
   `.github/workflows/deploy-coolify-prod.yml` (`deploy.coolify_promote promote-prod`)
   runs at minutes 07 and 37 of every hour and promotes the newest certified
   `ghcr.io/datatalksclub/website:<version>` digest in one rollout, so **a fix
   reaches production within 30 minutes of its certification** (plus the
   rollout, a few minutes). Inside the peak UTC hours (default 18:00-19:59
   and 01:00-03:59) the scheduled tick holds and the first off-peak tick ships
   the batch; see "Peak-hour hold for scheduled promotions" below. Certified commits that landed in between ship
   together. To release at once, dispatch it (see "Release immediately" below).
   The rollout first rolls the migrating application `nax9srpks6z7w1jgpebiuwuo`
   (`web-migrate`: `web_bootstrap` and migrations) and waits until its Coolify
   deployment finished and production served the release from it; it then
   restarts `website-production-worker` (`k7iwuoavkuajhiyhrvpgovr2`) on the same
   digest and only then rolls `d18vjytnnuq6xyzi71ulnnhk` (`web`), which would
   otherwise boot before its migrations exist and answer 503 on
   `/health/ready` until A migrated (531 such lines on 9 Dec 2026). Both are
   native health-gated rolling applications (`build_pack="dockerimage"`). It
   finally asserts `datatalks.club/health/ready` serves the exact same
   `source_sha` and `image_digest` as `dev`.

   Until 9 Dec 2026 every certified push promoted on its own (`workflow_run`),
   about 6 production rollouts and 20-26 gunicorn boots an hour on a CPU-starved
   host (intake `0f5c8c4d`).

### The 30-minute release timer

GitHub's `schedule` trigger is best effort; for this workflow the old
15-minute cron fired about twice a day. The schedule is therefore the Hetzner
user timer `dtc-website-promote.timer` (alexeygrigorev/machine-management
`deployments/`, installed with `deployments/install-dtc-website-promote.sh`).
It dispatches `deploy-coolify-prod.yml` on `main` with `scheduled=true` at
minutes 07 and 37; `scheduled=true` adds the 45-minute lag guard after the
promotion. A failed dispatch emails `dev@dtcdev.click`. The workflow's own
cron at the same minutes stays as a backup; a promotion with nothing new to
release ends `already_serving` and restarts nothing.

The timer runs machine-management's `deployments/dtc-website-dispatch.py`,
which calls `/usr/bin/gh` itself and needs no Hub session or agent shell. On
24 Dec 2026 the unit still ran `gh` through the agent push-hold guard on the
user manager's PATH; that guard's 24-hour hold cache ran out after the Hub
login on the host expired, and every dispatch was refused from 21:39 UTC until
a manual release at 01:48 UTC (the content sync and mail canary watch timers
stopped the same way). A known owner push hold on this repository still skips
the scheduled release; to stop releases with certainty set `PROD_PIN_VERSION`.
If production lags and no `workflow_dispatch` run appears at minutes 07 and 37,
read `journalctl --user -u dtc-website-promote.service` on the host first
(machine-management `deployments/dtc-website-dispatch.md`).

Check it on the operator host with
`systemctl --user list-timers dtc-website-promote.timer` and
`journalctl --user -u dtc-website-promote.service`.

### Peak-hour hold for scheduled promotions

Production traffic peaks at 18:00-19:59 UTC (18.5k-19.9k requests an hour) and
01:00-03:59 UTC (11.6k-12.3k). A rollout during a peak pushed contabo-a's load
average to 11.9-14.5 and PgBouncer's `avg_qry` to 31-58 ms. A **scheduled**
promotion (GitHub's cron, or the timer's `scheduled=true`) that starts inside
a peak hour therefore promotes nothing: `promote-prod --scheduled` ends with
`status: deferred_peak_hours` and `next_off_peak_at`, before it reads any
release or calls Coolify, and no edge refresh runs. The first off-peak tick
(20:07 or 04:07 UTC with the default hours) ships everything certified
meanwhile in one rollout.

- **Manual releases never hold.** `gh workflow run deploy-coolify-prod.yml --ref main`
  (with or without `target_version`) runs with `scheduled=false` and promotes
  at once at any hour; it does not even read the peak-hour variable, so a
  malformed value cannot block a hotfix or rollback.
- **Tune or disable** with the repository variable
  `PROD_PROMOTE_PEAK_UTC_HOURS` (UTC hours, list and/or ranges; a range may
  wrap past midnight, e.g. `22-1`). Unset means the default `18-19,1-3`
  (the same as `18,19,1,2,3`); `none` turns the hold off:
  ```bash
  gh variable set PROD_PROMOTE_PEAK_UTC_HOURS --body "18-19,1-3" -R DataTalksClub/website
  gh variable set PROD_PROMOTE_PEAK_UTC_HOURS --body "none" -R DataTalksClub/website
  gh variable delete PROD_PROMOTE_PEAK_UTC_HOURS -R DataTalksClub/website   # back to the default
  ```
  A value that is not a list of hours 0-23, or that covers all 24 hours,
  fails the scheduled promotion (and so alerts) instead of silently never
  promoting.
- **Lag guard.** Minutes inside the peak hours do not count towards the
  45-minute lag (`check-lag` reports `lag_minutes`, `effective_lag_minutes`,
  `peak_deferred_minutes` and `reason: peak_hour_deferral` when only the hold
  explains the lag). A release certified at 17:40 is not reported at 19:37
  (20 minutes outside the peak); if the 20:07 and 20:37 ticks both fail to
  bring production up to it, the 20:37 guard alerts (57 minutes). Production
  already lagging more than 45 minutes before a peak keeps alerting during it.

### Release immediately

Release at once only for an urgent fix, a rollback or an owner request. To
verify an ordinary fix, wait for the next tick (minutes 07 and 37 UTC) and
check that `curl -s https://datatalks.club/health/ready` reports your commit
(or a later one containing it): every extra dispatch is one more rollout that
restarts both production replicas, which is what the 30-minute batching
removes.

Once `Certify Green Release Digest` is green for your commit (about 3-5
minutes after the push), release the newest certified release at once:

```bash
gh workflow run deploy-coolify-prod.yml --ref main
```

For an exact release or a rollback, add `-f target_version=<YYYYMMDD-HHMMSS-sha7>`
(see "Pinning and instant rollback"). A dispatch never waits for the schedule
or the peak-hour hold; it queues only behind a promotion already in progress.

### The staging queue

`deploy` (Build & Deploy Dev) and `certify-release` (Certify Green Release
Digest) are the only two jobs in the `website-coolify-dev-queue` concurrency
group, so one staging mutation runs at a time. Both declare `queue: max`: a job
that finds the group busy waits, up to 100 jobs wait at once, and they start
first-in first-out, in the order they began waiting.

Keep `queue: max` and `cancel-in-progress: false` on both, and keep the group
to this workflow. With GitHub's default single pending slot every arrival
cancelled the job already waiting, although nothing running was cancelled. On
12 Dec 2026 (intake `4860a609`) that cost both directions:

- **Overlapping pushes:** `8faa83b` built and reached `dev`; its queued
  certification was cancelled when a newer commit's build arrived (10:28:36 to
  10:40:03 UTC). `250caf0` lost its certification to `16374d5` the same way
  (11:20:23 to 11:22:27).
- **Superseded predecessor:** `e7409b6` waited 17 minutes for the group, was no
  longer the head of `main`, and built nothing. Its certification then took the
  pending slot from `669e59a`, the newest commit (10:46:37), which never built;
  its content reached `dev` only with the next push. `16374d5`'s certification
  cancelled `8f9ff0f`'s pending build the same way (11:24:50).

Queued, the same sequence loses nothing: `8faa83b`'s certification runs, then
`669e59a` builds and reaches `dev`, then `e7409b6`'s certification takes its
turn behind it.

**Do not re-run a `Deploy Website Coolify` run created before 2026-12-12
13:00 UTC.** A re-run keeps the workflow file it was created with. Runs older
than `queue: max` still carry the single pending slot, and the first change
left them in the shared group: one re-run of a run from 08:46 cancelled four
jobs of newer commits at 12:21 and 12:32 UTC, the head's build among them.
The queue therefore moved to a group of its own, which those runs cannot
reach. A re-run of a run from between the two changes (`dce1ed4e` until the
group moved) queues correctly but lands outside this group, so GitHub does not
serialize it with current deployments; the single `contabo-web` runner still
runs them one at a time, and no second runner may serve these jobs while such
re-runs are still possible.

Read the group back to see what runs and what waits:

```bash
gh api repos/DataTalksClub/website/actions/concurrency_groups/website-coolify-dev-queue
```

One `in_progress` member is a build or a certification holding the group; the
`pending` members wait in order. A job that has just been admitted can appear
twice, once per state. Re-runs of archived runs appear under
`website-coolify-dev-env` instead. A cancelled job whose only annotation is
`Canceling since a higher priority waiting request for <group> exists` never
got a runner. In this queue that means it overflowed (100 waiters); in the old
group it is the single-slot replacement, not a failed build or certification.
The recorded sequences are in
`_docs/audits/2026-12-12-staging-deploy-queue.md`.

### Dev convergence budget and the Coolify queue

Coolify runs deployments through one serialized queue, so a dev deploy can sit
`queued` behind another deployment before it starts. Intake `89e3de43`: two
deploys reached the exact SHA/digest a few seconds after a fixed 240s deadline
and failed certification although every application gate was green.
`wait_for_health_convergence` can keep its **execution** budget but not charge time in
which every watched deployment is still `queued`, up to `DEV_QUEUE_GRACE_SECONDS`
(300s). The hard deadline is therefore at most budget + 300s (with the 1200s
`deploy_dev` budget, at most 1500s) after the
deploy request, and it never moves past that: a readiness answer that arrives
after it (the probe blocks) is rejected too, and a Coolify status request
that blocks past it stops the loop before any readiness probe starts. Unchanged: readiness still needs
the exact `source_sha` and `image_digest` from `/health/ready`; a `failed` or
`cancelled` Coolify deployment still fails at once, queued or not; certification
stays fail-closed and the `<=1m` dev performance SLO is measured separately and
is not relaxed. `promote-prod` passes no grace, so production keeps its fixed
deadline, and the same late-answer and status-call stops apply to it too: a
matching readiness answer arriving after that deadline is rejected.
A call already in flight when the deadline passes is not interrupted: the Coolify
status call (30s socket timeout) and the readiness probe (10s) can each return
after the cap, so wall time can exceed it by at most that one call's timeout, but
the late result is never accepted and no further call starts. If a deploy that was never `queued` still misses the budget, the cause is
boot time, not the queue: do not raise the budget, investigate the boot.

### Superseded staging runs

`deploy-coolify.yml` deploys every push to staging. A run whose commit is no
longer the head of `main` when its `deploy` job starts (it waited behind the
staging concurrency group) ends without building, deploying or certifying,
provided the head commit has a deploy run of its own
(`deploy.coolify_promote superseded-check`). Its core gates still run and
still fail the run when they fail.

### Staging stays quiet

Staging (`website-staging`) runs `website.settings.production` on contabo-b;
until 16 December 2026 it shared contabo-a with production web. `docker-compose.coolify.yaml` caps its web at
`cpus: "0.75"` with `cpu_shares: 256` and sets `PAGE_CACHE_WARM_ON_BOOT=false`
and `PAGE_CACHE_REFRESH=false` there, so a staging deploy no longer renders the
whole page cache (1,378 pages, up to 15 minutes, 0.3-0.45 cores on 9 Dec 2026).
Production's settings are separate (native applications) and unchanged.
The staging worker is capped at 0.50 CPU. Both services probe every 15 seconds
during startup and every 30 seconds afterwards. Web gets six minutes for
migrations and startup. The worker still requires a healthy web service.

### Production readiness during a rolling update

Production promotion allows up to 900 seconds for each of its two convergence
stages. The migrating replica must finish its Coolify deployment and serve the
certified SHA and digest before promotion starts the worker and second replica.
The final stage also requires finished Coolify deployments and four consecutive
matching readiness responses.

On 12 December 2026, runs [48977260530](https://github.com/DataTalksClub/website/actions/runs/48977260530)
and [48977841937](https://github.com/DataTalksClub/website/actions/runs/48977841937)
both saw the certified digest at the public endpoint before Coolify finished the
migrating rollout. The first rollout was draining its old container at the
300-second cutoff. The retry still had a new container in Docker health status
`starting` at that cutoff, even though production could already serve the same
release from the previous rollout. Coolify recorded both deployments as
`finished` after 328 and 576 seconds respectively, after the new container
became healthy and the old container drained and stopped.

### Promotion overlapping the Hetzner follower (issue #608)

The Hetzner `coolify-rolling-web` follower (machine-management) used to roll
`website` and `website-b` from green `deploy-coolify.yml` runs too, one app
per minute. From 9 Dec 2026 (intake `0f5c8c4d`) it no longer follows the
DTC website, so the promote workflow is the only thing that releases
production; do not add the website back to its configuration, or every push
rolls production again. The dedupe handling below stays for any other
overlapping deploy (for example a manual one). When it
starts one app a few seconds before `promote-prod`, Coolify 4.4.7 skips the
promote's `POST /api/v1/deploy` for that app ("Deployment already queued for
this commit.") yet returns a new uuid it never stores. Polling that uuid 404s
forever, so the first attempt used to time out at 180s although production was
already serving the certified digest about 100s in (runs 47943271285,
47958628383, 47968649509). `promote-prod` now watches the app's in-flight
deployment instead; the exact `source_sha`/`image_digest` readiness check is
unchanged, and a timeout message names the last served sha/digest and any
unfinished deployments.

## Fast-lane hotfix path (AC10)

Never bypass the core tests (`--no-verify` is forbidden). For an urgent hotfix:

1. If `pyproject.toml`, `uv.lock`, or management commands changed, auto-reseal in
   one command (or let the advisory check continue — seals do not block pushes):
   ```bash
   uv run python scripts/reseal_contracts.py
   ```
2. Push straight to `main`: `dev` is live in `<= 1m`, parallel core gates certify
   the digest in `~1.5–2m`, and the next 30-minute tick of
   `deploy-coolify-prod.yml` promotes it. For a hotfix, trigger the promotion
   immediately once `certify-release` is green:
   ```bash
   gh workflow run deploy-coolify-prod.yml --ref main
   ```
3. Immediately dispatch the full heavy regression suite against **that exact
   hotfix SHA** so full Django, full Playwright, contract/seal, and screenshot
   coverage verify the shipped commit asynchronously:
   ```bash
   gh workflow run scheduled-heavy.yml --ref main -f target_sha="$(git rev-parse origin/main)" -f force_run=true
   ```

## Pinning and instant rollback (AC17d, AC18)

- **Freeze / pin production** at a specific certified version (blocks automatic
  promotions while keeping `dev` live):
  ```bash
  gh variable set PROD_PIN_VERSION --body "20261207-140000-abcdef0" -R DataTalksClub/website
  ```
- **Unpin production** to resume the scheduled promotion of the newest certified green
  digest:
  ```bash
  gh variable delete PROD_PIN_VERSION -R DataTalksClub/website
  ```
- **Instant zero-rebuild rollback** to any earlier certified release version (takes
  `~20s`, pulls the cached immutable GHCR image on the production host with zero downtime):
  ```bash
  gh workflow run deploy-coolify-prod.yml --ref main \
    -f target_version="20261207-130046-ca4110e" \
    -f ignore_pin=true
  ```
  (Combine with `PROD_PIN_VERSION` above if `main` has newer certified commits
  you want to hold back while investigating.)

For event Q&A, roll back the application image and leave
`event_qna.0002_series_rooms` applied. The expanded schema supports
occurrence-room writes from the previous image. Series-owned rooms and their
questions have no occurrence-only representation, so Django refuses to
reverse this migration. Keep the expanded schema throughout the rollback.

## Scheduled heavy verification & alerting (AC3, AC4, AC19)

- `.github/workflows/scheduled-heavy.yml` runs every 3 hours (skipping idle
  windows with no new commits): full 4-shard Django suite (`6,200+` tests), full
  4-shard Playwright suite (`440+` tests), quality/seal/adoption contracts, and
  screenshots.
- Any heavy-suite failure immediately emails `dev@dtcdev.click` (`ci/heavy_failure_alert.py`
  via Relay `ops-alert` + `msmtp` fallback) and opens/updates a single
  deduplicated GitHub issue (`[CI] Scheduled heavy regression suite failing`),
  closing it automatically when a subsequent run on `main` recovers.
- Every scheduled promotion is followed by `python3 -m deploy.coolify_promote check-lag --max-lag-minutes 45`,
  which emails `dev@dtcdev.click` if unpinned production still lags the newest
  certified green release by more than 45 minutes (a release waits up to 30
  minutes for its tick, plus the rollout). Minutes inside the peak UTC hours,
  in which scheduled promotion holds on purpose, do not count.

## Zero downtime and one-off jobs

Production web retains its two health-gated rolling Coolify Applications
(`nax9srpks6z7w1jgpebiuwuo` and `d18vjytnnuq6xyzi71ulnnhk`) on `contabo-c` with
`/opt/rolling-launch.py` and Traefik `8099/ready` pre-stop drain. Since
15 December 2026 the gate is a deployment-only HTTP check of the candidate, and
the running containers carry no Docker healthcheck
(`zero-downtime-deploys.md`). Run production imports and one-off commands with
`deploy/oneoff.sh` (it targets `contabo-c` by default), never `docker exec` in a
serving web container. Never change
DNS or CloudFront during an application rollback, and never delete production
job rows or credentials.

## Moving production to another host

Production web and the worker run on `contabo-c` since 16 December 2026
(`PRODUCTION_HOST` in `deploy/oneoff.sh`). The Relay edge accepts request
bodies above 8 KB only from the addresses in its trusted-caller IP sets, and
that move left the new host out: every large mail got a 403 for two days.

Before switching traffic or the worker to a new host:

1. In aws-infra, add the host's IPv4 and IPv6 to
   `main/edge-live/relay_api_callers.json` with the role
   `dtc-website-production` and update the DTC website row in
   `docs/architecture/contabo-ci.md`; `python3 main/edge-live/check_relay_callers.py`
   must pass (it runs in that repository's CI too).
2. Apply `main/edge-live` (an open aws-gate MAIN window; see its README).
3. Run the live probe from the new host and require `OK` on both address
   families: `python3 main/edge-live/probe_relay_callers.py --host <new-host>`.
   A 403 means the edge still refuses the host.
4. Update `PRODUCTION_HOST` in `deploy/oneoff.sh`.
5. After the switch, `curl -s https://datatalks.club/health/mail-canary` must
   read `ok` within the hour (`mail-canary.md`). Keep the old host in the
   inventory until nothing sends from it.

## Wave 22 Direct-to-Main Record

These three Wave 22 fixes landed directly on `main` and passed all required CI
checks (`Deploy Website Coolify (Contabo)`):

- `71d20427-c89f-4fe0-9da9-3645c53354a4` (`admin-events-auth-people-speed`):
  merged directly on `main` at `7eb15a4c4ade8d4cc12340fb5abb2c3effa84814`.
- `8edfd06c-dcf0-40ce-8f25-82c5d8f84bdd` (`monitor-slack-joins-lighten`):
  merged directly on `main` at `1bf041cec1d19219779b3687b7c0c6a15166fa8f`.
- `731f29f2-fcca-4e19-a2c6-243d9b6f7e17` (`deploy-peak-hour-batching`):
  merged directly on `main` at `820326ece1daff47e0abc68bfc6b6ca86d8db91b`.

## IndexNow after promotion

The production workflow pings IndexNow after the edge refresh job finishes.
The management command inherits its key and database settings from a ready
production web container. A ping failure is visible in the step log and the
promotion can still succeed.

The Contabo CI runner connects to contabo-c over SSH. Install
`deploy/indexnow-prod.sh` as root-owned, mode 0755 at
`/usr/local/sbin/dtc-indexnow-ping` on contabo-c. The dedicated SSH public key
in Alexey's authorized keys is restricted to the CI host's source IP
and forced to run `sudo -n /usr/local/sbin/dtc-indexnow-ping`. Store the
matching private key as `INDEXNOW_SSH_KEY` and the verified production SSH host
key entry as `INDEXNOW_SSH_KNOWN_HOSTS` in the workflow's `indexnow-production`
environment. Reinstall the script and re-pin the host key when replacing the
production host.
