"""Curated Core CI gate manifest and qualification policy.

Every push to ``main`` builds the immutable release image, deploys ``dev``
immediately, and runs the parallel core backend and core Playwright gates in
``deploy-coolify.yml`` on that exact image digest before ``deploy-prod.yml`` can
promote it to production.  Everything outside this gate runs every 3 hours (and
on demand for hotfix verification) in ``.github/workflows/scheduled-heavy.yml``
without dropping any test coverage.

Qualification rule
------------------
A backend, integration, or Playwright test belongs in the **Core CI Gate** if
and only if a regression in that behavior would break an essential live
production journey or data-safety boundary before the next scheduled heavy run:

1. Runtime health, readiness, and database migration/role preflight.
2. Authentication and account entry (sign-in, sign-up, OAuth entry, no loops).
3. Course viewing and course registration with email confirmation / enrollment.
4. Core learner homework draft/review/submission and project submission flow.
5. Public event viewing/registration and Academy signup flow.
6. Transactional mail idempotency, dry-run suppression, and ops-alert routing.

Heavy suites (full 6,200+ Django regression, full 440+ Playwright regression,
accessibility visual captures, screenshot diffs, pip-audit scans, full strict
typecheck sweep, container smoke, and repository seal/adoption inventory pins)
run in ``scheduled-heavy.yml`` and alert ``dev@dtcdev.click`` plus a
deduplicated GitHub tracking issue on any failure.
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
from collections.abc import Iterable, Sequence
from pathlib import Path, PurePosixPath
from typing import Final

from ci.ownership import impact_for_paths, load_graph

PROJECT_ROOT: Final = Path(__file__).resolve().parents[1]
_SHA_RE: Final = re.compile(r"^[0-9a-f]{7,40}$")
_ZERO_SHA: Final = "0" * 40

CORE_GATE_QUALIFICATION_RULE: Final = (
    "Gates only P0 live production journeys and safety boundaries: "
    "(1) /health/live, /health/ready, and Coolify DB preflight; "
    "(2) sign-in, sign-up, OAuth start, and redirect-loop guards; "
    "(3) viewing course pages and registering with email confirmation; "
    "(4) saving, reviewing, and submitting homework/projects; "
    "(5) public event lifecycle and Academy signups; "
    "(6) transactional mail dry-run/idempotency and ops-alert routing; "
    "(7) SQL, cache, and render-cost budgets on hot paths plus any SQL/cache "
    "budget test modules touched by the push."
)

#: Always-gated SQL, cache, and render-cost budget modules on public and
#: signed-in hot paths (intake c8d35ffa).
REQUIRED_SQL_CACHE_BUDGET_MODULES: Final[tuple[str, ...]] = (
    "core.tests.test_lesson_render_costs",
    "core.tests.test_shared_public_cache",
    "core.tests.test_tour",
    "courses.tests.test_course_leaderboard_score_breakdown",
    "courses.tests.test_registration_post_latency",
    "courses.tests.test_signed_in_shared_cache_home",
)

#: Top-level directories that hold pytest/CLI/harness suites rather than
#: ``manage.py test`` Django app modules.
_NON_DJANGO_TEST_ROOTS: Final[frozenset[str]] = frozenset(
    {
        "ci",
        "dtc_cli",
        "e2e",
        "playwright_tests",
        "scripts",
        "test_support",
        "tests_ci",
        "website",
    }
)

#: Module-stem substrings and TestCase class-name suffixes identifying
#: SQL query, cache round-trip, and latency budget Django test modules.
_BUDGET_STEM_TOKENS: Final[tuple[str, ...]] = (
    "budget",
    "cost",
    "latency",
    "speed",
    "cache",
    "round_trip",
    "statement",
    "query",
    "phases",
)
_BUDGET_CLASS_TOKENS: Final[tuple[str, ...]] = (
    "BudgetTests",
    "CostTests",
    "SpeedTests",
    "CacheTests",
    "QueryTests",
    "RoundTripTests",
    "StatementTests",
)
_BROADCAST_RISK_FLAGS: Final[frozenset[str]] = frozenset(
    {
        "dependency_toolchain",
        "global_fixture",
        "schema_migration",
        "shared_runtime",
    }
)

#: Curated backend & integration Django test modules run on every push in
#: ``deploy-coolify.yml`` (sharded across parallel runners via ``TEST_SHARD_COUNT``).
CORE_DJANGO_TEST_MODULES: Final[tuple[str, ...]] = (
    # 1. Health, readiness, and Coolify DB preflight
    "api.tests.test_health",
    "core.tests.test_db_preflight",
    # 2. Authentication, sign-in, sign-up, and loop guards
    "accounts.tests.test_account_entry",
    "accounts.tests.test_password_accounts",
    "accounts.tests.test_email_authentication_lookup",
    "accounts.tests.test_login_never_loops_a_signed_in_user",
    "studio_courses.tests.test_signed_in_access_has_no_redirect_loop",
    # 3. Course pages, registration with email confirm, and enrollment
    "courses.tests.test_course_family_landing",
    "courses.tests.test_registration_flow",
    "courses.tests.test_registration_email_confirmation",
    "courses.tests.test_enrollment_confirmation_paths",
    "courses.tests.test_enrollment_mutation_safety",
    # 4. Homework & project submission core learner journeys
    "courses.tests.test_homework_steps",
    "courses.tests.test_homework_learner_state",
    "courses.tests.test_project_form_adapter",
    "courses.tests.test_scoring_async",
    "courses.tests.test_deadline_automation",
    "courses.tests.test_deadline_reminder_automation",
    # 5. Events & Academy core flows
    "events.tests.test_lifecycle",
    "academy.tests.test_signups",
    # 6. Mail idempotency, dry-run suppression, and ops-alert routing
    "courses.tests.test_package_mail_flows",
    "core.tests.test_mail_preference_resolver",
    "accounts.tests.test_newsletter_reconcile",
    # 7. SQL, cache, CSS bundle, and render-cost budgets on public & signed-in hot paths
    "core.tests.test_css_guardrails",
    "core.tests.test_lesson_render_costs",
    "core.tests.test_shared_public_cache",
    "core.tests.test_tour",
    "courses.tests.test_course_leaderboard_score_breakdown",
    "courses.tests.test_registration_post_latency",
    "courses.tests.test_signed_in_shared_cache_home",
)

#: PostgreSQL-only regression modules run in ``deploy-coolify.yml``'s
#: ``core-postgres`` job so SQLite-invisible ``SELECT ... FOR UPDATE``
#: outer-join bugs and event completeness constraint triggers remain gated.
#: The signup-event modules race real jobs on PostgreSQL row locks
#: (one seat per event, one mail per course registration).
CORE_POSTGRES_TEST_MODULES: Final[tuple[str, ...]] = (
    "courses.tests.test_registration_email_confirmation",
    # The confirm link's conditional UPDATE and its locked fallback
    # (intake 8fe34533).
    "courses.tests.test_registration_confirm_latency",
    "courses.tests.test_registration_flow",
    "events.tests.test_event_completeness",
    # The course series backfill against the real completeness triggers
    # (intake 5e92fca7).
    "events.tests.test_course_event_series_backfill",
    "event_registrants.tests.test_signup_events",
    "event_registrants.tests.test_signup_events_concurrency",
    # The Slack rate counter's raw ON CONFLICT upsert and the one-read
    # standing check run on the deployed engine too (intake 1c6399a0).
    "slack_access.tests.test_post_round_trips",
    # Approval reads the nullable sponsor but may lock only the application.
    "slack_access.tests.test_management_parity.ManagementParityTests."
    "test_reviewer_api_approves_a_pending_vouch_renewal_once",
    # Overlapping course-download Weekly signups race on the row lock: one
    # confirmation token and email per cooldown (intake ac98c9c5).
    "accounts.tests.test_course_interest",
    # The registration POST's one-statement address claim, job intent and
    # profile upserts, and two simultaneous claims for one address (intake
    # 921b7eb3).
    "courses.tests.test_registration_primary_statements",
    # The reminder send's row lock (its seat's account is an outer join
    # PostgreSQL refuses to lock), the default hosts' seats and their scoped
    # reminder claim (intake 6b7301bf).
    "event_registrants.tests.test_registrant_mail",
    # The sign-in session write as one data-modifying WITH, the sign-up and
    # first-link budgets and their takeover guards (intake 921b7eb3).
    "accounts.tests.test_signin_primary_statements",
    # The onboarding confirm's address and answers upserts, its statement
    # budgets and two parallel confirms of one link (intake 3ce11420).
    "onboarding.tests.test_primary_statements",
)

#: Fast offline pytest CI/deploy contract modules run in ``deploy-coolify.yml``'s
#: ``core-checks`` job (<3s total) to guard the deploy verdict/promote gate,
#: Coolify token check, pre-push hook parity, alert transport, and zero-dropped
#: coverage invariants.
CORE_PYTEST_CONTRACT_MODULES: Final[tuple[str, ...]] = (
    "ci/tests/test_deploy_ci_gate.py",
    "ci/tests/test_coolify_token_guard.py",
    "ci/tests/test_pgbouncer_service.py",
    "ci/tests/test_heavy_failure_alert.py",
    "ci/tests/test_coolify_promote.py",
    "tests_ci/test_prepush_gate.py",
    "tests_ci/test_copy_lint.py",
    "tests_ci/test_core_gate_coverage.py",
    "ci/tests/test_adoption_gate_coverage.py",
    "tests_ci/test_makefile.py",
    "tests_ci/test_top_level_directory_guard.py",
    "tests_ci/test_ownership.py",
)

#: Pytest marker selecting the minimal gating Playwright user journeys (AC6).
CORE_PLAYWRIGHT_MARKER: Final = "core_gate"

#: Exact expected gating Playwright test node IDs (4 core user journeys:
#: course registration with email confirm, sign-in, viewing a course page,
#: and homework submit).  Any addition must be justified and recorded here.
CORE_PLAYWRIGHT_EXPECTED_NODES: Final[frozenset[str]] = frozenset(
    {
        "playwright_tests/test_core_user_journeys.py::"
        "test_course_registration_with_email_confirm_journey[chromium]",
        "playwright_tests/test_core_user_journeys.py::test_sign_in_journey[chromium]",
        "playwright_tests/test_core_user_journeys.py::test_view_course_page_journey[chromium]",
        "playwright_tests/test_homework_steps.py::"
        "test_homework_steps_save_resume_and_submit_at_desktop_and_mobile[chromium]",
    }
)


def _is_django_discoverable_module(rel_path: Path, root: Path) -> ast.Module | None:
    parts = rel_path.parts
    if (
        len(parts) < 3
        or parts[0] in _NON_DJANGO_TEST_ROOTS
        or rel_path.suffix != ".py"
        or not parts[-1].startswith("test_")
    ):
        return None
    cur = root
    for part in parts[:-1]:
        cur = cur / part
        if not (cur / "__init__.py").is_file():
            return None
    full_path = root / rel_path
    if not full_path.is_file():
        return None
    tree = ast.parse(full_path.read_text(encoding="utf-8"), filename=rel_path.as_posix())
    if not any(isinstance(node, ast.ClassDef) and node.bases for node in tree.body):
        return None
    return tree


def _is_sql_cache_budget_module(rel_path: Path, dotted: str, tree: ast.Module) -> bool:
    if dotted in REQUIRED_SQL_CACHE_BUDGET_MODULES:
        return True
    if any(token in rel_path.stem for token in _BUDGET_STEM_TOKENS):
        return True
    return any(
        isinstance(node, ast.ClassDef) and any(token in node.name for token in _BUDGET_CLASS_TOKENS)
        for node in tree.body
    )


def discover_sql_cache_budget_modules(root: Path = PROJECT_ROOT) -> tuple[str, ...]:
    """Return every Django test module on disk that pins SQL, cache, or speed budgets."""

    discovered: list[str] = []
    for path in sorted(root.glob("*/tests/test_*.py")):
        rel_path = path.relative_to(root)
        tree = _is_django_discoverable_module(rel_path, root)
        if tree is None:
            continue
        dotted = ".".join(rel_path.with_suffix("").parts)
        if _is_sql_cache_budget_module(rel_path, dotted, tree):
            discovered.append(dotted)
    return tuple(discovered)


def _is_test_only_path(posix_path: str) -> bool:
    parts = PurePosixPath(posix_path).parts
    if not parts:
        return False
    if parts[0] in {"tests_ci", "playwright_tests", "e2e"}:
        return True
    return "tests" in parts or parts[-1] == "conftest.py"


def select_sql_cache_budget_modules(
    changed_paths: Iterable[str],
    *,
    root: Path = PROJECT_ROOT,
) -> tuple[str, ...]:
    """Select SQL/cache budget Django modules touched directly or via ownership impact."""

    normalized = tuple(
        cleaned for raw in changed_paths if (cleaned := raw.strip().removeprefix("./"))
    )
    if not normalized:
        return ()

    budget_modules = discover_sql_cache_budget_modules(root)
    budget_set = frozenset(budget_modules)
    selected: list[str] = []
    runtime_paths: list[str] = []

    for path in normalized:
        if _is_test_only_path(path):
            rel = Path(path)
            if rel.suffix == ".py":
                dotted = ".".join(rel.with_suffix("").parts)
                if dotted in budget_set and dotted not in selected:
                    selected.append(dotted)
            continue
        runtime_paths.append(path)

    if not runtime_paths:
        return tuple(selected)

    graph = load_graph(root / "ci" / "ownership.json")
    impact = impact_for_paths(runtime_paths, graph)
    if impact.documentation_only:
        return tuple(selected)

    if (
        impact.unknown_paths
        or "surface.test_support" in impact.owners
        or bool(set(impact.risk_flags) & _BROADCAST_RISK_FLAGS)
    ):
        for module in budget_modules:
            if module not in selected:
                selected.append(module)
        return tuple(selected)

    impacted_apps: set[str] = {label.split(".", 1)[0] for label in impact.test_labels}
    impacted_apps.update(
        owner.removeprefix("app.") for owner in impact.owners if owner.startswith("app.")
    )
    if "events" in impacted_apps:
        impacted_apps.add("event_livestream")

    for module in budget_modules:
        if module.split(".", 1)[0] in impacted_apps and module not in selected:
            selected.append(module)
    return tuple(selected)


def select_core_django_modules(
    changed_paths: Iterable[str] = (),
    *,
    root: Path = PROJECT_ROOT,
) -> tuple[str, ...]:
    """Return ``CORE_DJANGO_TEST_MODULES`` plus SQL/cache budget modules for ``changed_paths``."""

    ordered = list(CORE_DJANGO_TEST_MODULES)
    seen = set(ordered)
    for module in select_sql_cache_budget_modules(changed_paths, root=root):
        if module not in seen:
            ordered.append(module)
            seen.add(module)
    return tuple(ordered)


def _git_commit_exists(rev: str, *, root: Path) -> bool:
    result = subprocess.run(
        ["git", "cat-file", "-e", f"{rev}^{{commit}}"],
        cwd=root,
        check=False,
        capture_output=True,
    )
    return result.returncode == 0


def changed_paths_between(
    base_sha: str | None,
    head_sha: str | None,
    *,
    root: Path = PROJECT_ROOT,
) -> tuple[str, ...]:
    """Return changed paths between ``base_sha`` and ``head_sha`` (fail-safe on shallow history)."""

    base = (base_sha or "").strip().lower()
    head = (head_sha or "").strip().lower()
    if not head or not _SHA_RE.fullmatch(head) or not _git_commit_exists(head, root=root):
        return ("__unknown_diff__",)

    resolved_base = ""
    if base and base != _ZERO_SHA and base != head and _SHA_RE.fullmatch(base):
        if _git_commit_exists(base, root=root):
            resolved_base = base
    if not resolved_base:
        parent = f"{head}^1"
        if _git_commit_exists(parent, root=root):
            resolved_base = parent
        else:
            return ("__unknown_diff__",)

    diff = subprocess.run(
        ["git", "diff", "--name-only", "-z", resolved_base, head],
        cwd=root,
        check=False,
        capture_output=True,
    )
    if diff.returncode != 0:
        return ("__unknown_diff__",)
    raw = diff.stdout.decode("utf-8", errors="surrogateescape")
    return tuple(entry for entry in raw.split("\0") if entry)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--django-modules", action="store_true")
    group.add_argument("--sql-cache-budget-modules", action="store_true")
    group.add_argument("--postgres-modules", action="store_true")
    group.add_argument("--pytest-contracts", action="store_true")
    group.add_argument("--playwright-marker", action="store_true")
    parser.add_argument(
        "--base-sha",
        default="",
        help=(
            "Optional push before-SHA used with --django-modules to add touched "
            "SQL/cache budget modules."
        ),
    )
    parser.add_argument(
        "--head-sha",
        default="",
        help=(
            "Optional push head-SHA used with --django-modules to add touched "
            "SQL/cache budget modules."
        ),
    )
    parser.add_argument(
        "--changed-path",
        action="append",
        default=[],
        help="Explicit changed repository path (repeatable) for change-selective --django-modules.",
    )
    args = parser.parse_args(argv)
    if args.django_modules:
        changed: list[str] = list(args.changed_path)
        if args.base_sha or args.head_sha:
            changed.extend(changed_paths_between(args.base_sha, args.head_sha))
        modules = select_core_django_modules(changed) if changed else CORE_DJANGO_TEST_MODULES
        print("\n".join(modules))
    elif args.sql_cache_budget_modules:
        print("\n".join(discover_sql_cache_budget_modules()))
    elif args.postgres_modules:
        print("\n".join(CORE_POSTGRES_TEST_MODULES))
    elif args.pytest_contracts:
        print("\n".join(CORE_PYTEST_CONTRACT_MODULES))
    elif args.playwright_marker:
        print(CORE_PLAYWRIGHT_MARKER)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
