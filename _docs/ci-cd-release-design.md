# CI/CD & Release Architecture Design (`DataTalksClub/website`)

Status: Accepted & Implementing (2026-12-07, intake `49d4fac9` — `t4302u`, `t4303u`, `t4304u`, `t4306u`, `t4307u`, `t4308u`).

---

## 1. Deploy-Failure Pattern Analysis (Last 14 Days: `2026-11-23` .. `2026-12-07`)

### 1.1 Data Sources Mined

1. **GitHub Actions 14-day run history (`DataTalksClub/website`, `created>=2026-11-23`):**
   - `ci.yml`: **453 runs** (`451` `push` on `main`, `2` `workflow_dispatch`) — **281 cancelled (`62.3%` of pushes)**, **110 success (`24.4%`)**, **58 failure (`12.9%`)**, `2` active/pending (plus `2` cancelled dispatches).
   - `deploy-coolify.yml`: **452 runs** (`450` `push` on `main`, `2` `workflow_dispatch`) — **173 cancelled (`38.4%`)**, **161 failure (`35.8%`)**, **114 success (`25.3%`)**, `2` active/pending (plus `1` success and `1` cancelled dispatch).
   - `scheduled-full-regression.yml`: **39 runs** — `30` success (`24` scheduled, `6` dispatch), **9 failure (`23.1%`: `5` scheduled, `4` dispatch)** with **0 emails to `dev@dtcdev.click`** and **0 tracking issues opened**.
2. **Last ~25 `main` push baseline (`2026-12-06` .. `2026-12-07`):**
   - Developer baseline window (`25` `main` runs): `9` success, `10` cancelled, `4` failure, `2` in progress; green CI wall `9.7–22.8 min` (median `11.1 min`); commit-to-deploy `14.5–26.3 min`.
   - Freshly regenerated `25`-run `main` window at `2026-12-07T14:04Z` (including the midday incident burst): `6` success, `13` cancelled, `4` failure, `2` active; green CI wall `9.70–37.42 min` (median `14.13 min`); commit-to-deploy `13.78–41.95 min` (median `18.40 min`).
   - Slowest baseline jobs (median / max): `deploy:ci-verdict` `856s` (`14.3m`) / `2265s` (`37.8m`); `playwright` `727s` (`12.1m`) / `1274s` (`21.2m`); `django` `561.5s` (`9.4m`) / `685s` (`11.4m`); `quality` `441s` (`7.4m`) / `490s` (`8.2m`); `deploy:deploy` `238.5s` (`4.0m`) / `243s`.
3. **Hub website intake & alert audit history:**
   - Cross-referenced website CI/deploy intakes (`735a4399`, `b3b71dc7`, `2535243e`, `9390d25f`, `c3c60c3a`, `38a2e33a`, `2caf605f`, `cfedb168`, `6551ff63`, `03eba4a2`, `44e283d8`, `02899fd9`, `62f78b5d`, `e43a0cd7`, `d2a7fb82`) and the 2026-12-07 Alert Coverage Audit (`fe7b26b8` / `GAP-14`). *(Note: worker RBAC denies `hub intake list` with HTTP 403 `missing scope intake:read`; project-level intake IDs were cross-checked from the Developer evidence dossier and Hetzner `~/tmp/agent-reports/`.)*
4. **Hetzner oncall inbox (`~/tmp/agent-reports/oncall/inbox`):**
   - Scanned `1,682` markdown files (`863` non-watchdog items): `6` website escalations were `[principal-ping] Hub could not recover intake ...` alerts (including `20261207T130652625065074-625630.md` for failed course-registration recovery intake `62f78b5d`). **Zero** automated alerts existed for scheduled regression failures or multi-hour production deploy lag.

### 1.2 Ranked Root-Cause Patterns

| Rank | Root-Cause Pattern | 14-Day Count / Frequency | Concrete Evidence |
| --- | --- | --- | --- |
| **#1** | **Single-pending CI queue starvation & cancellation amplification on trunk pushes** | **281 / 451 (`62.3%`)** `ci.yml` pushes cancelled; **173 / 450 (`38.4%`)** `deploy-coolify.yml` pushes cancelled | `ci.yml` (`concurrency: website-development-release`, `cancel-in-progress: false`) holds 1 running + 1 pending slot for a 10–37 min suite. Concurrent agent pushes cancel queued runs (`c8b1f2ae..efbad28f` on Dec 7), starving `deploy-coolify.yml` and leaving prod stuck on `5e78a53` for 3h24m (`11:27Z`–`14:51` Berlin). Intakes `735a4399`, `2535243e`. |
| **#2** | **Non-core heavy/flaky suites & repository seal pins gating every urgent deploy** | **58** `ci.yml` failures -> **161** `deploy-coolify.yml` `ci-verdict` failures (`28/45` sampled in full `django`, `26/45` in full `playwright`) | Urgent fixes blocked by non-core checks: Playwright a11y CEST dateline (`test_named_chromium_blink_accessibility_tree_contracts`, runs `47817464861`, `47821165759`), 2-byte CSS budget drift (`78602 > 78600`, runs `47670467786`, `47671030935`), parallel traceback pickling (`47831860174`), flaky Playwright (`test_survey_browser_submit` `6551ff63`, `c3c60c3a`), and `STUDIO_COURSES_PYPROJECT_SHA256` + `EXPECTED_COMMANDS` seals delaying registration hotfix PR #602 (`47816078033`). |
| **#3** | **Quadruple Docker builds & host git-build drift instead of single immutable digest promotion** | **100%** of releases (`4x` Docker builds per commit; `deploy:deploy` median `238.5s`) | `deploy-coolify.yml` pushed `ghcr.io/datatalksclub/website:<dated-tag>` and `ci.yml` built ARM64, **neither of which was pulled**. `website-staging` (`dockercompose` with `build:`) rebuilt `dtc-website:<sha>` from git on `contabo-a`, and `coolify-rolling-web` (`rollout_mode: git-commit`, `dockerfile`) rebuilt twice more for `website-production-rolling-web` and `-b` — spiking `contabo-a` `dockerd` CPU (`44e283d8`) and letting container code drift from `SOURCE_SHA` env (`05f2d8db` container reporting `ca4110e2`). |
| **#4** | **Silent scheduled-suite failures & unmonitored prod-vs-green lag** | **9 / 39 (`23.1%`)** `scheduled-full-regression.yml` runs failed (`8/9` Playwright, `4/9` Django) with **0 alerts** | No email to `dev@dtcdev.click` and no deduplicated GitHub tracking issue on scheduled failures; no alert when prod lags the newest green commit for >3 hours (`GAP-14`). |
| **#5** | **Shared API/token & infrastructure fragility in the critical path** | Recurrent episodes across Dec 6–7 | Shared `gh` token (5,000 req/h) exhausted by 30s verdict polling + multi-agent runs; Coolify 401 token expiry (`cfedb168`); Playwright `apt`/browser download stalls up to `1,052s` (`38a2e33a`); GHA minute burn (`2caf605f`). *(Hub-side 2h `native_deadline`, `master` merge-check, and headless updates are tracked in separate `agent-hub` intakes.)* |

---

## 2. Release & Promotion Model Comparison (AC17)

| Criterion | (a) Separate `release` / `deploy` Branch or Tag | (b) Newest-Green-Image Digest Promote (`main` as Trunk) **[RECOMMENDED]** | (c) GitHub Merge Queue | (d) Standalone Manual Rollback & Pin Only |
| --- | --- | --- | --- | --- |
| **Trunk velocity (`t4013u`, no PRs)** | Poor — requires extra branch fast-forward/tag ceremony on every agent push; easy to forget commits on `main`. | **Excellent** — agents push straight to `main` after local `pre-push` checks; zero extra git branches. | Incompatible — requires PRs (`pull_request` + branch protection queue), violating `AC11` (`no PRs`). | N/A alone — operational safety control, not a forward release pipeline; **must be embedded into (b)**. |
| **`push -> dev` in `<= 1 min` (`AC14`)** | Slow if gated before branch move, or requires two separate pipelines (`main -> dev`, `release -> prod`). | **Yes (`~35–50s`)** — `[self-hosted, contabo]` builds once with hot BuildKit cache, pushes GHCR digest, and swaps `website-staging` directly to that prebuilt image (no host rebuild). | Slow — merge queue holds commits until speculative CI finishes before `main` even moves. | Does not accelerate `dev` delivery. |
| **Cancelled / superseded runs (`AC19`)** | Can still stall if `release` branch pushes overlap. | **Never block** — per-commit parallel core verification runs without single-pending queue starvation; newest commit with green `core-backend` + `core-playwright` certifies its immutable digest. | Re-runs speculative batches on any red commit in the batch, multiplying latency and runner burn. | N/A |
| **Same-digest instant `prod` promote (`AC15`, `AC16`)** | Only if re-engineered around image digests rather than git refs. | **Exact** — `prod` (`nax9srpks6z7w1jgpebiuwuo` & `d18vjytnnuq6xyzi71ulnnhk`, `dockerimage` mode) promotes the **exact `image_digest` (`YYYYMMDD-HHMMSS-<7sha>`)** already running on `dev` and certified by both parallel core gates, in seconds, with zero rebuild/re-test. | Still requires separate image promotion plumbing after queue merge. | Provides instant rollback/freeze when paired with (b)'s certified digest ledger. |
| **Rollback & freeze control (`AC17d`, `AC18`)** | Force-pushing a `release` branch risks git history confusion and triggers rebuilds under git mode. | **Built-in (Option b + d)** — `deploy.coolify_promote` supports `PROD_PIN_VERSION` and instant `--target-version <version|sha>` rollback to any previously certified GHCR digest in seconds without rebuilding. | Revert PR must wait through the entire merge queue again during an outage. | Instant when backed by immutable GHCR digests. |

### Recommendation

Adopt **Option (b) + (d): Newest-Green-Image Digest Promotion with `main` as Trunk, First-Class Rollback & Pinning, and Scheduled Heavy Verification**.

- `main` remains the single trunk (push straight to `main`, `pre-push` hook enforces fast static/lint/type/check parity).
- **Build once, never rebuild:** `[self-hosted, contabo]` builds `ghcr.io/datatalksclub/website:YYYYMMDD-HHMMSS-<7sha>` once using local Docker layer cache, captures its immutable `sha256` digest, and deploys `dev.datatalks.club` immediately (`<= 60s`, monotonic forward-only on `main`).
- **Parallel core gates on the same build (`AC16`):** `core-backend` (`core-checks` + sharded `core-django` + `core-postgres`) and `core-playwright` (`pytest -m core_gate`, 4 core user journeys) start at `t=0` in parallel with `build-and-deploy-dev` on the exact same `GITHUB_SHA`.
- **Certified green digest & automatic `dev` self-healing (`AC17`, `AC19`):**
  - Only when `build-and-deploy-dev`, `core-backend`, and `core-playwright` are **all green** does `certify-release` publish the certified `green-release` record (`version`, `source_sha`, `image_digest`) for promotion.
  - Cancelled or failed runs on another commit never block a newer (or older unpromoted) green commit.
  - If a commit fails a core gate after landing on `dev` (and no newer commit has superseded it), `reconcile-dev` automatically rolls `dev` back to the newest certified green digest so `dev` never stays broken.
- **Instant production promote, pin, and rollback (`AC15`, `AC17d`):**
  - Production rolling apps (`website-production-rolling-web` + `-b`, switched from `dockerfile` host-rebuild to `dockerimage` GHCR pull like `cmp` and `relay`) promote the **exact same `image_digest`** certified on `dev` — automatically via `deploy-coolify-prod.yml` (`python3 -m deploy.coolify_promote promote-prod`) or on demand (honoring any active `PROD_PIN_VERSION` operator pin).
- **Scheduled heavy suite + immediate `dev@` email + lag alert (`AC3`, `AC4`, `AC19`):**
  - `.github/workflows/scheduled-heavy.yml` runs every 3 hours (skip-if-unchanged, plus on-demand `workflow_dispatch` for post-hotfix verification on an exact SHA): full sharded Django (`6,200+` tests), full sharded Playwright (`440+` tests), quality/seal/adoption contracts, screenshots, and container checks.
  - Any heavy failure immediately emails `dev@dtcdev.click` (via Relay/SMTP alert transport) **and** creates/updates one deduplicated GitHub issue (`[CI] Scheduled heavy regression suite failing`), auto-closing on recovery.
  - A lag guard alerts `dev@dtcdev.click` whenever `datatalks.club/health/ready` lags the newest certified green `main` release by `> 45 minutes` (15 until 9 Dec 2026, when production moved to a 30-minute promotion schedule) while unpinned.

---

## 3. Target Pipeline Architecture

```mermaid
flowchart LR
    Push["Push to main"] --> BuildDev["build-and-deploy-dev (contabo-web, <=60s)"]
    Push --> CoreBackend["core-backend (checks + sharded core-django + core-postgres)"]
    Push --> CorePW["core-playwright (4 core_gate journeys)"]
    BuildDev --> DevLive["dev.datatalks.club /health/ready (new source_sha + image_digest)"]
    BuildDev --> Certify["certify-release (requires build + core-backend + core-playwright green)"]
    CoreBackend --> Certify
    CorePW --> Certify
    Certify -->|"Green release artifact + pointer"| ProdPromote["Instant Prod Promote (same GHCR image_digest, 0 rebuild)"]
    Certify -.->|"If core gate red & head unchanged"| DevHeal["Auto-rollback dev to newest green digest"]
```

---

## 4. Concrete Implementation Plan

1. **Core Gate Manifest, Sharding, DB Template Cache & Zero-Drop Audit (`AC6`, `AC7`, `AC8`):**
   - Finalize `ci/core_test_gate.py` (`CORE_DJANGO_TEST_MODULES`, `CORE_POSTGRES_TEST_MODULES`, `CORE_PYTEST_CONTRACT_MODULES`, `CORE_PLAYWRIGHT_MARKER = "core_gate"` with the 4 core browser journeys in `playwright_tests/test_core_user_journeys.py` and `playwright_tests/test_homework_steps.py`).
   - Keep `test_support/django_runner.py` deterministic `TEST_SHARD_COUNT` / `TEST_SHARD_INDEX` sharding and `DTC_TEST_DB_TEMPLATE_CACHE` SQLite backup-API template cloning.
   - Add `tests_ci/test_core_gate_coverage.py` proving every Django test module and every Playwright test node is executed in either the Core Gate or `scheduled-heavy.yml` (zero tests dropped).
2. **Seal / Contract Decoupling & Auto-Reseal Command (`AC9`):**
   - Add `scripts/reseal_contracts.py` (`uv run python scripts/reseal_contracts.py [--check]`) to update `STUDIO_COURSES_PYPROJECT_SHA256`, `SECURITY_REMEDIATED_UV_LOCK_SHA256`, and `EXPECTED_COMMANDS` in one command, update failure messages to print that exact fix command, remove seal tests from `scripts/prepush_gate.py` blocking hotfixes, and run the full seal/contract suite in `scheduled-heavy.yml`.
3. **Sub-Minute `dev` Deploy & Parallel Core Gates (`AC8`, `AC14`, `AC16`, `AC19`):**
   - Switch `docker-compose.coolify.yaml` from host `build:` to prebuilt `ghcr.io/datatalksclub/website:${VERSION}@${IMAGE_DIGEST}` so Coolify staging starts containers immediately from the already-built local/GHCR image without rebuilding on `contabo-a`.
   - Overhaul `.github/workflows/deploy-coolify.yml`:
     - `deploy` on `[self-hosted, contabo]` builds with local BuildKit cache, pushes `YYYYMMDD-HHMMSS-<7sha>` to GHCR, enforces forward-only ancestry on `main` (never clobbering a newer commit or pinned state), updates `website-staging` (`wodajblzizrjunwme3ossav3`), and polls `https://dev.datatalks.club/health/ready` at `1s` intervals (`<= 60s` end-to-end).
     - `test`, `core-django` (2 shards with cached SQLite template DB), `core-postgres` (PostgreSQL 16 via `website.settings.test_postgres`), and `core-playwright` (cached Playwright Chromium, `-m core_gate`) run **in parallel** on the same `GITHUB_SHA` without cross-commit cancellation.
     - `certify-release` binds `(version, source_sha, image_digest)` into the `certified-release` artifact (only when `dev` actually booted that image and all core gates passed) and reconciles `dev` back to the newest certified green release if any core gate failed.
   - Remove the `push` trigger from legacy AWS Gate-B `.github/workflows/ci.yml` (retaining `workflow_dispatch` so historical AWS Gate-B contract tests remain intact without burning 25–40 minutes on every push).
4. **Instant Same-Digest Production Promote, Rollback, Pin & Lag Alert (`AC10`, `AC15`, `AC18`, `AC19`):**
   - Implement `deploy/coolify_promote.py` (`deploy-dev`, `certify`, `reconcile-dev`, `promote-prod`, `check-lag`) and `.github/workflows/deploy-coolify-prod.yml` (`workflow_run` post-certification + `workflow_dispatch` rollback + `*/15 * * * *` lag guard).
   - Transition `website-production-rolling-web` (`nax9srpks6z7w1jgpebiuwuo`), `website-production-rolling-web-b` (`d18vjytnnuq6xyzi71ulnnhk`), and `/home/alexey/.config/coolify-rolling-web.json` from `dockerfile` (`git-commit` host rebuild) to `dockerimage` (`ghcr.io/datatalksclub/website:<dated-tag>`), gated strictly on certified green releases so `prod` runs the **exact same `image_digest`** as `dev` in seconds.
   - Alert `dev@dtcdev.click` if unpinned production lags the newest certified green release by `> 45 minutes` (production promotes every 30 minutes since 9 Dec 2026).
   - Document the trunk release flow, fast-lane hotfix path (`core` gate -> instant promote -> `scheduled-heavy.yml` dispatch on same SHA), pin, and rollback in `_docs/runbooks/coolify-production-deployments.md`.
5. **Scheduled Heavy Suite & Immediate `dev@` Alerting (`AC3`, `AC4`, `AC10`):**
   - Add `.github/workflows/scheduled-heavy.yml` (every 3h + `workflow_dispatch` with `target_sha` and `deliberate_failure_drill` inputs) and `ci/heavy_failure_alert.py`.
   - Verify live from Hetzner: 3 real pushes reaching `dev` in `<= 1 min`, 3 instant same-digest `prod` promotions with recorded digest equality, simulated cancelled-run & red-heavy-test non-blocking proof, deliberate heavy-failure email arrival at `dev@dtcdev.click`, core Playwright journeys against live `prod`, and independent design/coverage review (`AC12`, `AC13`).
