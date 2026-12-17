# Agent notes

Only what an agent cannot get from the code. Everything else lives with the
thing it describes — if a rule can be a test or a spec, it belongs there, not
here.

- `_docs/PROCESS.md` owns the issue lifecycle and who may commit. `_docs/specs/`
  is the product and architecture authority.
- Use `uv`, or the `uv`-backed Make targets, for every Python command.
- Pre-push gate: `scripts/githooks/pre-push` runs the fast CI checks (ruff
  `check` and `format --check`, mypy, `makemigrations --check`,
  `manage.py check`, the quality contract, the copy lint, the deploy
  "Lint and Django checks" step, and the fast protected owner-behaviour
  Django suite) before any push to `main`, and blocks the push if one fails.
  It also rejects merge commits, requires the push to be rebased on the
  latest `origin/main`, and blocks a push that reverses lines another commit
  touched in the last 48h unless the commit message carries a
  `Supersedes: <sha>` trailer naming the reversed commit.
  Install it once per clone with `uv run python scripts/ci.py install-git-hooks`
  (`scripts/ci.py setup` does it too); it lives in the shared git config, so it covers every worktree. Never
  push with `--no-verify`, never loosen a rule or skip a check to get past it:
  a failing quality job cancels the whole CI run and blocks the deploy. Check
  out the commit you push and keep the tracked tree clean. The gate does not
  run the test suites — run the relevant `scripts/ci.py test*` task (and
  Playwright for UI changes) before pushing. Logic: `scripts/prepush_gate.py`.
  Run the gate by hand with `timeout 600 uv run python scripts/prepush_gate.py`
  (no hook args: it gates HEAD as a push to main and never reads stdin, so it
  never blocks on a tty and an empty stdin never silently passes); `--help`
  prints usage.
- Production releases are batched: a pushed fix is live on dev.datatalks.club
  within minutes and reaches production within 30 minutes of its
  certification, when the 30-minute release timer (Hetzner
  `dtc-website-promote.timer`) runs `deploy-coolify-prod.yml`, which promotes
  the newest certified release in one rollout. Do not dispatch a promotion
  just to verify your own fix: wait for the next tick (minutes 07 and 37
  UTC) and check `curl -s https://datatalks.club/health/ready` for your
  commit; every extra rollout restarts both production replicas. Release at
  once only for an urgent fix, a rollback or an owner request (once
  `Certify Green Release Digest` is green for your commit):
  `gh workflow run deploy-coolify-prod.yml --ref main`; for an exact release
  or a rollback add `-f target_version=<YYYYMMDD-HHMMSS-sha7>`. Details:
  `_docs/runbooks/coolify-production-deployments.md`.
- One learner-project gallery: `/courses/projects`, filtered by query params
  (`?course=&cohort=&project=&sort=`). No per-course or per-cohort project
  pages or views; old per-course paths only 301 there (owner, 2026-09-17,
  restated 2026-12-09; spec 02).
- Screenshots, downloads, previews and scratch data go in the project-local
  `.tmp/`.
- A UI change is not done until you have screenshotted every page it touches
  at phone (390px), 1440px and 1920px or wider, looked at each screenshot
  yourself, and fixed any empty side, half-empty card, mismatched section
  width or sideways scrollbar before claiming done. The owner should not have
  to point these out. The rules and their guard are in
  `_docs/design/design-system.md` ("Filling the box").
- For illustration generation, use the `imagegen` skill and its built-in tool.
  Never ask this user to configure `OPENAI_API_KEY` for image generation, or
  inspect credentials to select a model. If the built-in model version is not
  exposed, record it as unverified and continue. The full workflow and quality
  checks live in `.agents/skills/website-illustrations/SKILL.md`.
- Keep secrets, tokens, registration data and production data out of logs,
  screenshots, issues and reports. In a log, identify a person by user id, never
  by email address.
- Logic lives in scripts — a production-injection script pushes data from a
  legacy/upstream source into production and holds none of it itself. Data
  lives in the database (what a public request reads) or in `~/prod`, outside
  the repo — raw ingestion input and its staged/prepped-for-ingestion form
  alike. Never a checked-in or staged file inside the repo in between.
  Public website content in particular is database-owned: runtime code must
  never read it from hardcoded Python values, checked-in JSON, or a
  file-backed projection/fallback. A live sync straight from a source
  checkout into the database (e.g. the `community_base.content_sync` engine
  and its `SyncedDocument` rows) is the database-owned pattern and is fine —
  the violation is a build step that writes a checked-in or staged
  *projection* (an intermediate JSON tree something else reads later), not a
  synced row. See `_docs/architecture/database-only-content.md` for the
  current violation inventory and removal plan.
- Legacy concepts belong only at import boundaries. Runtime apps, models,
  services, routes, templates, and public reads must use the current domain
  directly; do not add compatibility shims, legacy projections, parallel
  historical models, or fallback read paths. When legacy runtime code is
  encountered, remove it and move any still-required translation into the
  relevant ingest script.
- `community-base` (`~/git/community-base`) is a shared package consumed by
  this site and by AI Shipping Labs (`~/git/ai-shipping-labs`). If you change
  anything in `community-base`, run the test suite in both consuming projects,
  not just this one, before considering the change done.
- Never use `git stash` when other agents may be working in this repo
  concurrently: `refs/stash` is one shared stack across every worktree of the
  same repository, not per-worktree, so a `stash pop` can pull in a different
  agent's uncommitted changes. Use a throwaway `git worktree` for a clean
  baseline comparison instead.

Where the rest went: app and service boundaries are in
`_docs/architecture/app-boundaries.md`; the page shell is in
`_docs/design/design-system.md` and enforced by
`courses/tests/test_content_page_shell.py`; the development host is in
`deploy/development_target.py`; the prod ingest pipeline — every source, its
run order, and what `scripts/production_data.py` does — is in
`_docs/runbooks/data-ingest.md`.

## Design tokens and controls

Before styling anything, consult `_docs/design/tokens.md` (every token: value, purpose, use count); if the value you need is missing, add the token to `core/static/core/css/design-system.css` and rebuild the reference (`uv run python scripts/build_design_tokens_reference.py`) in the same change — never write it inline.

Approved tokens only: every value a page needs comes from the canonical
library `core/static/core/css/design-system.css` plus the shared controls it
defines (`.cta` via `{% button %}` / `core/_button.html`, search row, copy
field); their rules are `_docs/design/design-system.md`. Never define a
`--shadow-*`/`--border-*`/`--radius-*`-style token or invent a raw value
outside the canonical partial — that forks the vocabulary. And never draw a
raised hard shadow: the `--shadow-cta*` family is retired under any name and
a shadow is `none`, the soft `--shadow-popover` blur, a zero-offset ring
(focus, full-bleed layout spreads), or drawn art (the `--art-u` pattern) —
nothing else.

The guards are tests, not memory: border/radius/shadow/outline tokens in
`core/tests/test_design_border_tokens.py`, CSS budgets and legacy ratchets in
`core/tests/test_css_guardrails.py`, and the reintroduction guard
`core/tests/test_design_control_lint.py` — retired `--shadow-cta*`
definitions (any suffix), `var(--shadow-cta*)` references and hard offset
shadows always fail (no arming gate, no skip; soft raw shadow and alias debt
in the seeded legacy sheets keeps a one-sided ratchet), plus `--shadow-*`
style token aliases outside the canonical partial, inline `style="..."` CSS
in templates, and local button classes (use `{% button %}`). When a check
fails, the fix is a token or a shared control — never a new exception without
a reason in the test. The on-demand explorer for all of it is
`uv run python scripts/ui_deslop_check.py --summary`.

## Page goals

Before creating or changing any page, define its single primary goal and the
roles it plays (see `_docs/design/page-goals.md`). One primary CTA per page
that serves that goal; everything else is secondary or moved elsewhere. Course
pages: the primary goal is registration.

## Forms

Every signup, registration, download and newsletter form uses the shared include
`core/templates/forms/_signup_form.html` (the course registration form). No
one-off form markup for lead forms; see "Forms" in `_docs/design/design-system.md`.

## Throwaway containers

Use `docker run --rm` for throwaway/test containers and add a unique
`--label agent.session=<Hub session id>` (or native session id registered in Hub).
Label `docker create` and Compose test containers the same way. Install a shell
`trap` or `try/finally` cleanup before creation, and remove all resources you
create before the session exits, including failed starts. Preserve other
sessions' resources, production data/volumes and Coolify-managed containers.
