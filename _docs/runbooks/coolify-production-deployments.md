# Live website production on Coolify

Status updated 2026-12-07 (intake `49d4fac9` — `t4302u`..`t4308u`). Design
authority: `_docs/ci-cd-release-design.md`. The legacy AWS ECS workflows
(`deploy-dev.yml`, `deploy-prod.yml`, `ci.yml`) do not deploy Coolify.

## Trunk release path (`main` -> `dev <= 1m` -> instant same-digest `prod`)

1. **Trunk-only, no PR hold (`t4013u`):** Check out the commit you want to ship,
   keep the tracked tree clean, run the relevant core tests locally, and push
   straight to `main` (`git push origin HEAD:main`). The versioned `pre-push`
   hook (`scripts/prepush_gate.py`) enforces fast static checks (`ruff`, `mypy`,
   `makemigrations --check`, `manage.py check`, database portability).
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
   - `test` (`ruff`, `makemigrations --check`, `manage.py check`, CI/deploy pytest contracts)
   - `core-django` (2 shards of curated `ci/core_test_gate.py` backend/integration modules with cached SQLite template DB)
   - `core-postgres` (PostgreSQL 16 locking & event completeness checks)
   - `core-playwright` (`pytest -m core_gate`, 4 essential journeys: course registration + email confirm, sign-in, course page view, homework submit)

   When `deploy` + every core gate pass, `certify-release` publishes the
   `certified-release` artifact (`version`, `source_sha`, `image_digest`). If a
   core gate fails after `dev` updated, `certify-release` automatically rolls
   `dev` back to the newest certified green digest. Cancelled runs on older
   commits never block a newer certified commit.
4. **Instant same-digest `prod` promotion (`~20s`, zero rebuild / zero re-test):**
   `.github/workflows/deploy-coolify-prod.yml` (`deploy.coolify_promote promote-prod`)
   promotes the exact certified `ghcr.io/datatalksclub/website:<version>` digest
   to the native health-gated rolling production applications
   (`nax9srpks6z7w1jgpebiuwuo` and `d18vjytnnuq6xyzi71ulnnhk`,
   `build_pack="dockerimage"`) and `website-production-worker`
   (`k7iwuoavkuajhiyhrvpgovr2`), then asserts
   `datatalks.club/health/ready` serves the exact same `source_sha` and
   `image_digest` as `dev`.

### Promotion overlapping the Hetzner follower (issue #608)

The Hetzner `coolify-rolling-web` follower also rolls `website` and
`website-b` from green `deploy-coolify.yml` runs, one app per minute. When it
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
   the digest in `~1.5–2m`, and `deploy-coolify-prod.yml` promotes the exact
   digest to `prod` in `~20s` (or trigger instant manual promote immediately once
   `certify-release` is green):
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
- **Unpin production** to resume automatic promotion of newest certified green
  digests:
  ```bash
  gh variable delete PROD_PIN_VERSION -R DataTalksClub/website
  ```
- **Instant zero-rebuild rollback** to any earlier certified release version (takes
  `~20s`, pulls the cached immutable GHCR image on `contabo-a` with zero downtime):
  ```bash
  gh workflow run deploy-coolify-prod.yml --ref main \
    -f target_version="20261207-130046-ca4110e" \
    -f ignore_pin=true
  ```
  (Combine with `PROD_PIN_VERSION` above if `main` has newer certified commits
  you want to hold back while investigating.)

## Scheduled heavy verification & alerting (AC3, AC4, AC19)

- `.github/workflows/scheduled-heavy.yml` runs every 3 hours (skipping idle
  windows with no new commits): full 4-shard Django suite (`6,200+` tests), full
  4-shard Playwright suite (`440+` tests), quality/seal/adoption contracts, and
  screenshots.
- Any heavy-suite failure immediately emails `dev@dtcdev.click` (`ci/heavy_failure_alert.py`
  via Relay `ops-alert` + `msmtp` fallback) and opens/updates a single
  deduplicated GitHub issue (`[CI] Scheduled heavy regression suite failing`),
  closing it automatically when a subsequent run on `main` recovers.
- Every scheduled tick also runs `python3 -m deploy.coolify_promote check-lag --max-lag-minutes 15`
  and emails `dev@dtcdev.click` if unpinned production lags the newest certified
  green release by more than 15 minutes.

## Zero downtime and one-off jobs

Production web retains its two health-gated rolling Coolify Applications
(`nax9srpks6z7w1jgpebiuwuo` and `d18vjytnnuq6xyzi71ulnnhk`) with `/opt/rolling-launch.py`,
`/opt/coolify-healthcheck.py`, and Traefik `8099/ready` pre-stop drain
(`zero-downtime-deploys.md`). Run production imports and one-off commands with
`deploy/oneoff.sh`, never `docker exec` in a serving web container. Never change
DNS or CloudFront during an application rollback, and never delete production
job rows or credentials.
