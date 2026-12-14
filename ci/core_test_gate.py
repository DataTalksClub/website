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
from collections.abc import Sequence
from typing import Final

CORE_GATE_QUALIFICATION_RULE: Final = (
    "Gates only P0 live production journeys and safety boundaries: "
    "(1) /health/live, /health/ready, and Coolify DB preflight; "
    "(2) sign-in, sign-up, OAuth start, and redirect-loop guards; "
    "(3) viewing course pages and registering with email confirmation; "
    "(4) saving, reviewing, and submitting homework/projects; "
    "(5) public event lifecycle and Academy signups; "
    "(6) transactional mail dry-run/idempotency and ops-alert routing."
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
    # 7. SQL, cache, and render-cost budgets on public & signed-in hot paths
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


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--django-modules", action="store_true")
    group.add_argument("--postgres-modules", action="store_true")
    group.add_argument("--pytest-contracts", action="store_true")
    group.add_argument("--playwright-marker", action="store_true")
    args = parser.parse_args(argv)
    if args.django_modules:
        print("\n".join(CORE_DJANGO_TEST_MODULES))
    elif args.postgres_modules:
        print("\n".join(CORE_POSTGRES_TEST_MODULES))
    elif args.pytest_contracts:
        print("\n".join(CORE_PYTEST_CONTRACT_MODULES))
    elif args.playwright_marker:
        print(CORE_PLAYWRIGHT_MARKER)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
