from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tempfile
from argparse import Namespace
from copy import deepcopy
from dataclasses import replace
from itertools import permutations
from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock, patch

import yaml  # type: ignore[import-untyped]
from django.test import SimpleTestCase

from deploy import cli as deployment_cli
from deploy.aws_gateway import (
    CONTROLLED_MIGRATION_FAILURE_COMMAND,
    MAX_RECOVERY_PHASE_TIMEOUT_SECONDS,
    MAX_STAGE_TIMEOUT_SECONDS,
    MAX_WEB_RECOVERY_TIMEOUT_SECONDS,
    MAX_WEB_STABILIZATION_TIMEOUT_SECONDS,
    MAX_WORKER_RECOVERY_TIMEOUT_SECONDS,
    MAX_WORKER_STABILIZATION_TIMEOUT_SECONDS,
    RECOVERY_PHASE_TIMEOUT_SECONDS,
    WEB_RECOVERY_TIMEOUT_SECONDS,
    WEB_STABILIZATION_TIMEOUT_SECONDS,
    WORKER_RECOVERY_TIMEOUT_SECONDS,
    WORKER_STABILIZATION_TIMEOUT_SECONDS,
    AwsReleaseConfig,
    AwsReleaseGateway,
)
from deploy.contracts import (
    CAPTURE_REASON_CODES,
    CAPTURE_REASON_SCHEMA_VERSION,
    ActiveServicePair,
    CaptureContractError,
    ReleaseContractError,
    ReleaseIdentity,
    ServicePredecessor,
    ServiceSnapshot,
    ServiceTarget,
    ServiceUpdateReceipt,
)
from deploy.deployment_targets import (
    CPU_ARCHITECTURES,
    DEPLOYMENT_TARGETS,
    SELECTED_TARGET,
    DeploymentTargetError,
    architecture_fields,
    registered_target,
)
from deploy.release import capture_current_service_pair, capture_recovery_context
from deploy.task_definitions import (
    FIXED_NONSECRET_ENVIRONMENT,
    TaskDefinitionConfig,
    assert_normalized_service_pair,
    build_task_definitions,
)

ROOT = Path(__file__).resolve().parents[2]
CHECKOUT_V4 = "actions/checkout@11d5960a326750d5838078e36cf38b85af677262"
SETUP_UV_V6 = "astral-sh/setup-uv@d0cc045d04ccac9d8b7881df0226f9e82c39688e"
CACHE_V4 = "actions/cache@0057852bfaa89a56745cba8c7296529d2fc39830"
UPLOAD_ARTIFACT_V4 = "actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02"
DOWNLOAD_ARTIFACT_V4 = "actions/download-artifact@d3f86a106a0bac45b974a628896c90dbdf5c8093"
AWS_CREDENTIALS_V4 = (
    "aws-actions/configure-aws-credentials@7474bc4690e29a8392af63c5b98e7449536d5c3a"
)
HISTORICAL_WORKFLOW_COMMIT = "91490f0d3f172327a400c9edf5b441265890f897"
HISTORICAL_WORKFLOW_SHA256 = "d6730d36c41866adcfd933ef733132e26ea67d292ddd0334caf42f9b2524850d"
# Issue #116 mechanically moves the copied legacy package and therefore retargets only
# the Ruff and mypy exclusions to studio_courses. Issue #141 additionally raises
# cryptography to >=50,<51 after pip-audit reported four advisories in 46.0.7, and the
# sqlparse bump to 0.6.0 clears four 2026 advisories the same way; the Django 6.0.8
# bump for issue #201 clears PYSEC-2026-3717 the same way. Issue #332 (D0.1a) adds the
# shared DataTalksClub/community-base dependency pinned to the released git tag v0.3.0
# (fae109b4e34c0afe20c935c6778a476eb968e9cb) with a fail-closed source guard, plus a
# mypy ignore_missing_imports override because that release ships no py.typed marker.
# Keep both workflow-isolation seals pinned to this exact reviewed dependency policy.
# 7a1b3f04 retired the jobs lineage from typecheck opt-ins (config only, no
# dependency change); the seal below moves with that reviewed commit.  The
# lint-gate repair f3520742 reformatted pyproject metadata without a dependency
# change, so the seal moves with that commit too.
# D4.1 moved the shared dependency twice, and both seals move with it: 4b84c772
# pinned community-base v0.4.6 for the shared events app, and c1514285 replaced
# it with the v0.4.7 release (e98c3381) so installing the shared events app does
# not also require the shared accounts app. The same wave added a mypy
# ignore_missing_imports override for `events.models` -- the Django plugin
# resolves the `events` label to that module name, which community_base.events
# owns since D4.1 -- and a run of quality-gate opt-ins, both configuration only.
# D2.1a moved the pin again, from v0.4.7 to the v0.5.4 release (444538cd).
# D1.2ca/D1.2cb then edit pyproject config-only (mypy overrides, ruff exclude
# of the retired data app). Issue #430 adds six strict account/course modules;
# the post-pull review also enrolls the new Luma event reader that the upstream
# runtime-removal merge left outside the adoption gate. Issue #432 updates its
# community-base v0.5.5 homework-step pin to v0.5.10; these reviewed bytes move
# both dependency seals without weakening Gate B. It also adds strict homework
# and gallery modules.
# Issue #433 adds the registration-campaign
# company-stats test module to the strict mypy override (configuration only,
# no dependency change) and the pyproject seal moves with that reviewed
# pyproject. The local submission-URL normalization enrolls
# courses.views.submission_urls and its test the same way. Removing the retired
# projection-loader mypy entries moves the pyproject seal the same way.
# Issue #449 raises the PyJWT floor and adds an explicit urllib3 floor for the
# reviewed advisory fixes. The targeted lock changes only those two packages,
# so both reviewed dependency seals move without changing community-base.
# Issue #446 adds only its strict-mypy source-route test module; the combined
# pyproject seal moves again while the reviewed #449 lock seal stays fixed.
# Issue #451 enrolls five account/history modules in strict mypy; only the
# configuration-only pyproject seal moves, preserving the dependency and lock seals.
# Issue #453 enrolls only its statistics-display contract test in strict mypy;
# the reviewed configuration-only seal preserves every dependency and lock seal.
# Issue #456 enrolls the shared project-form adapter and its test in strict mypy;
# the reviewed configuration-only seal preserves every dependency and lock seal.
# Issue #462 moves only the community-base pin from v0.5.28 to v0.5.29 (the
# dot-directory symlink rule for content sync); no other dependency changes.
# Issue #460 enrolls the live enrollment service and its submission-path test in
# strict mypy; the configuration-only seal moves, preserving the dependency and lock seals.
# Issue #468 adds strict-mypy batch launch modules and carries the reviewed
# device-login community-base v0.5.31 pin from 054f233; this seal tracks both.
# Private homework solutions enroll four new strict-mypy modules (configuration
# only); dependency and lock seals remain unchanged.
# The course-launch device-login wiring moves community-base v0.5.31 to v0.5.33
# (0e820369); the reviewed configuration-only seal tracks the pin bytes.
# The tip CI repair enrolls the application-gate registration test and the
# Production AI campaign bootstrap script in strict mypy (configuration only,
# no dependency change); the reviewed configuration-only seal moves the same way.
# Issue #469 enrolls the approval helper and public-audit contract test in
# strict mypy only; dependencies and the lock seal remain unchanged.
# Registration double opt-in (mirror of CMP c2f7d87) adds dnspython for MX
# checks and enrolls the new confirmation modules in strict mypy; the
# reviewed configuration-only seal tracks the pyproject bytes.
# Community-base v0.5.35 adopts the immutable template version selection
# (2ec90c67); the reviewed configuration-only seal tracks the pin bytes.
# Registration notices (912a3e6d) and contact sync (5c70f547) subsequently
# enrolled five modules in strict mypy. Reseal those reviewed configuration
# bytes only: d308a7fb already sealed v0.5.34 correctly, and uv.lock is unchanged.
# Async scoring (intake 66c82804) enrolls courses.scoring_jobs and its test in
# strict mypy; dependencies and the lock seal are unchanged. Reseal those
# reviewed configuration bytes only.
# Fast pages (intake bf001b67, commit f73b473c) enrolls
# accounts.tests.test_oauth_callback_budget in strict mypy (configuration
# only); dependencies and the lock seal are unchanged. Reseal those reviewed
# configuration bytes only.
# Fast pages (intake bf001b67, this commit) enrolls
# accounts.tests.test_logged_in_page_budgets the same way (configuration
# only); dependencies and the lock seal are unchanged.
# The t1832u audit (intake cee97881) drops the deleted, unimported
# course_management.audit_redaction from strict mypy (configuration only);
# dependencies and the lock seal are unchanged.
# The same audit removes the unused django-q2 runtime and pandas dev
# dependencies (no imports; JOBS_BACKEND is never django_q).
# Cross-sell (t1841u, 2f423190) enrolls courses.services.cross_sell and its
# tests in strict mypy (configuration only); the lock seal is unchanged.
# Intake 623a5c59 (t1832u follow-up) drops the unused python-json-logger
# runtime dependency and tqdm dev dependency after retiring
# course_management/settings.py and scripts/load_project_data.py.
# Intake f74583be enrolls courses.tests.test_course_family_warmup in strict mypy
# (configuration only, no dependency change); the pyproject seal moves with
# that reviewed pyproject.
# If this seal fails after editing pyproject.toml, review the diff, then reseal:
#   sha256sum pyproject.toml
# and update STUDIO_COURSES_PYPROJECT_SHA256 below with the reviewed bytes.
# Intake 81995d56 enrolls the retirement-surface measurement script and its
# test in strict mypy (configuration only, no dependency change); the
# pyproject seal moves with that reviewed pyproject.
# Intake baa84282 enrolls the GenMedia eligibility and approval integration
# in strict mypy (configuration only, no dependency change); the pyproject
# seal moves with that reviewed pyproject.
# Intake 850d5985 enrolls course_management.relay_campaigns and
# courses.tests.test_relay_client_contract in strict mypy (configuration only,
# no dependency change); the pyproject seal moves with that reviewed pyproject.
# The account-entry fix enrolls accounts.account_entry, accounts.checks and
# their tests in strict mypy, and the event merge tool enrolls its script and
# tests (configuration only, no dependency change); the pyproject seal moves
# with that reviewed pyproject.
# The course-landing layout enrolls courses.views.registration_marketing and its
# test, and issue #515 enrolls scripts.convert_academy_source, in strict mypy
# (configuration only, no dependency change); the pyproject seal moves with
# that reviewed pyproject.
# Intake bedef4ea (site feedback 3.1) enrolls courses.catalog_facets, its test
# and scripts.prod.import_course_catalog_facets in strict mypy (configuration
# only, no dependency change); the pyproject seal moves with that reviewed pyproject.
# Migration intake 842c: reviewed strict-mypy test/checker opt-ins only;
# dependencies and the lock seal are unchanged.
# The 2026-11-25 prod-ingest plan enrolls scripts.prod.import_event_backfill and
# its test in strict mypy (configuration only, no dependency change).
# The community-base pin moves to v0.5.39 (learner attempt flow, review autosave).
# CI unblock 2026-11-25 enrolls courses.services.attempt_flow, courses.views.homework_states,
# courses.views.project_criteria, courses.templatetags.attempt_rail and two tests
# in strict mypy (configuration only).
# The email audience merge script and its tests join strict mypy (configuration
# only, no dependency change); the pyproject seal moves with that reviewed pyproject.
# The learner-profile gate enrolls its gate service, registration questions,
# signup email consent, CMP learner-profile reconciler and their tests in
# strict mypy (configuration only, no dependency change).
# Intake 09a9a574 (the Academy PDFs) adds reportlab, the library that draws the
# public overview and the syllabus PDFs, and enrolls
# scripts.build_academy_syllabus_pdfs in strict mypy.
# Cutover routing and registrant import enroll six modules in strict mypy.
# The homepage course band enrolls courses.services.course_catalog_cards in
# strict mypy (configuration only, no dependency change).
# The daily operator application digest enrolls its job, model, command and
# test in strict mypy (configuration only, no dependency change).
# The event-cohort ingest enrolls scripts.prod.import_event_cohorts in strict
# mypy (configuration only, no dependency change).
# The signed-in Studio redirect-loop fix enrolls its regression tests in
# strict mypy (configuration only, no dependency change).
# The pre-push gate modules (scripts.prepush_gate, scripts.install_git_hooks) enroll in
# strict mypy (configuration only, no dependency change).
# The transparent article image report enrolls its script and test in strict
# mypy (configuration only, no dependency change).
# Attaching waiting registrations enrolls its command, service and tests in
# strict mypy (configuration only, no dependency change).
# The Academy signup import and the legacy project-link repair enroll their
# scripts and tests in strict mypy (configuration only, no dependency change).
# The project gallery query-budget and shared-cache tests join strict mypy
# (configuration only, no dependency change).
# The share-to-X helper and the cohort "Get set up" list enroll four modules in
# strict mypy (configuration only, no dependency change).
# Personal invite links enroll their model, service and tests in strict mypy
# (configuration only, no dependency change).
# The CMP registration-referral reconciler enrolls its service, script and test
# in strict mypy (configuration only, no dependency change).
# The course family release modules and the project enrichment generator join
# strict mypy (configuration only, no dependency change).
# Registration on the course page enrolls its pending-registration model,
# flow service, panel view and tests in strict mypy (configuration only, no
# dependency change).
# Issue 596 enrolls accounts.services.confirmed_accounts in strict mypy
# (configuration only, no dependency change).
# The course hub Academy next-step test joins strict mypy (configuration only,
# no dependency change).
# The newsletter reconcile and sync-health modules join strict mypy
# (configuration only, no dependency change).
# Intake beb93767 adds the resvg-py 0.3.2 runtime dependency (in-app social cards).
# Intake bc7fe144 adds core.request_phases to strict mypy (configuration only).
# Intake f47af4b3 renames the operator digest to the registration digest and
# enrolls its service module in strict mypy (configuration only).
# Intake fd400b73 enrolls the signed-in shared-cache tests in strict mypy (configuration only).
# Embedded homework enrolls its three modules in strict mypy (configuration only).
# Course-family sponsors (courses.CourseSponsor, dtc courses sponsors) join
# strict mypy (configuration only, no dependency change).
# Intake 5e92fca7: the course event series backfill joins strict mypy (configuration only).
# Intake 763286ac enrolls the family page's Course schema module and its test in
# strict mypy (configuration only, no dependency change). This seal also covers
# #704's five deadline-automation opt-ins and its community-base v0.5.53 pin,
# which reached main without one.
# Reviewed diffs since 0cec31d4: strict-mypy opt-ins (ed33e630, ed4a247d,
# 6b92d172/9e18a066) and community-base v0.5.53 -> v0.5.55 (5fa93d4e).
# Intake 5e31c40e enrolls scripts.copy_lint in strict mypy (configuration only,
# no dependency change). The seal also covers what reached main after
# 02b7e517f without one: the zerosearch runtime dependency and the strict-mypy
# opt-ins of 5c1e97768, 0a0691e51, 50a39843a and 0f4c56d7c.
# Issue #801 adds pypdf 7.4.x–7.x for separate PDF background-image replacement
# and declares the existing Pillow dependency directly for preview encoding.
STUDIO_COURSES_PYPROJECT_SHA256 = "0adb555bda67c016f950a0e74f64c16a0bc945ead4b5e89c616ba47b5b28a009"
# Issue #456's cb v0.5.28 pin bump moved the lock one advisory step
# (urllib3 2.7.0 -> 2.8.0). Issue #462's v0.5.29 pin bump changes only the
# community-base entry (tag and commit 22d5fcd0); the reviewed remediation
# seal tracks it.
# Issue #468's reviewed device-login v0.5.31 update changes only the community-base
# entry and pin reference; the lock seal tracks those bytes.
# The course-launch device-login wiring moves community-base v0.5.31 to v0.5.33
# (0e820369); the reviewed lock seal tracks the entry and pin reference bytes.
# The certifi 2026.7.22 -> 2026.10.19 upgrade remediates PYSEC-2026-4320; the
# reviewed lock seal tracks that entry's bytes.
# Registration double opt-in adds dnspython 2.9.0 to the lock; the reviewed
# lock seal tracks that entry's bytes.
# Community-base v0.5.34 adopts the Relay mail recipient preservation
# (46595f9b); the reviewed lock seal tracks the entry and pin reference bytes.
# The t1832u audit (intake cee97881) drops django-q2 and pandas, removing
# django-q2, django-picklefield, pandas and numpy from the lock.
# Community-base v0.5.35 adopts the immutable template version selection
# (2ec90c67); the reviewed lock seal tracks the entry and pin reference bytes.
# Intake 623a5c59 drops python-json-logger and tqdm from the lock.
# Certificates intake aa1a414f adds segno (QR codes) to pyproject and the lock.
# Community-base v0.5.39 (learner attempt flow, review autosave) moves the pin.
# Intake 09a9a574 adds reportlab 4.5.1 and its one dependency, pillow 13.0.0,
# to the lock; nothing else in it moves.
# Intake beb93767 adds resvg-py 0.3.2 (in-app social cards, no transitive
# dependency) to the lock; nothing else in it moves.
# Intake 5e92fca7: the community-base v0.5.45 -> v0.5.46 pin moves only the
# community-base entry (tag and commit 7e9c0a62); nothing else in it moves.
# Intake 5e92fca7: v0.5.46 -> v0.5.48 (Relay queued-not-sent status, f430d482)
# moves only the community-base entry; nothing else in it moves.
# Intake 14588913: v0.5.48 -> v0.5.48.1 (device-login pending polls from the
# cache, c6be5b8e) moves only the community-base entry; nothing else in it moves.
# Issue #704: v0.5.52 -> v0.5.53 (deadline automation, 72b9372a) moves only the
# community-base entry; nothing else in it moves. It reached main without a
# seal and is sealed with intake 763286ac's pyproject opt-ins.
# Commit 5fa93d4e: v0.5.53 -> v0.5.55 (relative markdown link rewrite, a08f1dd8)
# moves only the community-base entry; nothing else in uv.lock moves.
# Commit 50a39843a adds zerosearch 0.5.0 (FAQ search) to the lock; nothing else
# in it moves. It reached main without a seal and is sealed with intake
# 5e31c40e's pyproject opt-in.
# Issue #801 locks pypdf 7.4.2 and leaves the Pillow version unchanged.
SECURITY_REMEDIATED_UV_LOCK_SHA256 = (
    "8ca84f81eac9930979eb857fb010e940825e1ad3d3de36ad0000741891ae8303"
)
SECRET_PREFIX = (
    f"arn:aws:secretsmanager:{SELECTED_TARGET.aws_region}:{SELECTED_TARGET.aws_account_id}"
    f":secret:{SELECTED_TARGET.resource_namespace}"
)
DATABASE_SECRET_ARN = f"{SECRET_PREFIX}/database-url-Ab12Cd"
DJANGO_SECRET_ARN = f"{SECRET_PREFIX}/django-secret-key-Ef34Gh"


class DeploymentWorkflowContractTests(SimpleTestCase):
    def test_pyproject_seal_rejects_synthetic_unreviewed_drift(self) -> None:
        reviewed = (ROOT / "pyproject.toml").read_bytes()
        synthetic_drift = reviewed + b"\n# unreviewed synthetic drift\n"

        self.assertEqual(
            hashlib.sha256(reviewed).hexdigest(),
            STUDIO_COURSES_PYPROJECT_SHA256,
            "pyproject.toml changed without resealing: review `git diff pyproject.toml`, "
            "then auto-fix in one command: `uv run python scripts/reseal_contracts.py` "
            "(updates STUDIO_COURSES_PYPROJECT_SHA256 in core/tests/test_deployment_workflow.py).",
        )
        self.assertNotEqual(
            hashlib.sha256(synthetic_drift).hexdigest(),
            STUDIO_COURSES_PYPROJECT_SHA256,
        )

    def test_django_gate_fetches_history_for_frozen_evidence_tests(self) -> None:
        document = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
        checkout = next(
            step for step in document["jobs"]["django"]["steps"] if step.get("uses") == CHECKOUT_V4
        )
        self.assertEqual(checkout["with"]["fetch-depth"], 0)
        self.assertEqual(checkout["with"]["path"], ".tmp/release-source")

    def test_prior_capture_validates_every_physical_value_before_oidc(self) -> None:
        document = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
        steps = document["jobs"]["auto-capture-prior"]["steps"]
        validation = next(
            step
            for step in steps
            if step.get("name") == "Validate automatic prior-capture configuration"
        )
        self.assertEqual(
            set(validation["env"]),
            {
                "AWS_REGION",
                "DEPLOYER_ROLE_ARN",
                "ECR_REPOSITORY_URI",
                "ECS_CLUSTER_ARN",
                "WEB_TARGET_GROUP_ARN",
                "WEB_SERVICE_NAME",
                "WORKER_SERVICE_NAME",
                "WEB_FAMILY",
                "WORKER_FAMILY",
                "MIGRATION_FAMILY",
                "CONTAINER_NAMES",
                "TASK_ROLE_ARN",
                "EXECUTION_ROLE_ARN",
                "ECS_SUBNET_IDS",
                "ECS_SECURITY_GROUP_IDS",
                "ASSIGN_PUBLIC_IP",
                "WEB_DESIRED_COUNT",
                "WORKER_DESIRED_COUNT",
            },
        )
        validation_index = steps.index(validation)
        oidc_index = next(
            index for index, step in enumerate(steps) if step.get("uses") == AWS_CREDENTIALS_V4
        )
        self.assertLess(validation_index, oidc_index)

    def test_capture_paths_preserve_redacted_diagnostics_before_release_mutation(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        auto_capture = workflow.split("  auto-capture-prior:\n", maxsplit=1)[1].split(
            "\n  publish:\n", maxsplit=1
        )[0]
        deploy = workflow.split("\n  deploy:\n", maxsplit=1)[1].split(
            "\n  probe-contract:\n", maxsplit=1
        )[0]
        self.assertIn(
            "--evidence-path .tmp/deployment/capture-evidence.json",
            auto_capture,
        )
        self.assertIn("Preserve redacted automatic capture evidence", auto_capture)
        self.assertIn(
            "--evidence-path .tmp/deployment/controller-evidence.json",
            deploy,
        )
        self.assertLess(
            deploy.index("--evidence-path .tmp/deployment/controller-evidence.json"),
            deploy.index("Preserve the exact pre-mutation incident checkpoint"),
        )

    def test_every_compatibility_validator_runs_after_checkout_and_uv_setup(self) -> None:
        document = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
        validators = 0
        for job_name, job in document["jobs"].items():
            steps = job.get("steps", [])
            for index, step in enumerate(steps):
                if "deploy.legacy_development_compatibility" not in step.get("run", ""):
                    continue
                validators += 1
                prior = steps[:index]
                self.assertTrue(
                    any(item.get("uses") == CHECKOUT_V4 for item in prior),
                    job_name,
                )
                self.assertTrue(
                    any(item.get("uses") == SETUP_UV_V6 for item in prior),
                    job_name,
                )
                self.assertTrue(
                    any(item.get("run") == "uv sync --locked" for item in prior),
                    job_name,
                )
        self.assertEqual(validators, 8)

    def test_workflow_reads_the_complete_development_variable_contract_only(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        names = set(re.findall(r"vars\.(DEVELOPMENT_[A-Z0-9_]+)", workflow))
        self.assertEqual(
            names,
            {
                "DEVELOPMENT_AWS_REGION",
                "DEVELOPMENT_BASE_URL",
                "DEVELOPMENT_DEPLOYER_ROLE_ARN",
                "DEVELOPMENT_ECR_REPOSITORY_NAME",
                "DEVELOPMENT_ECR_REPOSITORY_URI",
                "DEVELOPMENT_ECS_ASSIGN_PUBLIC_IP",
                "DEVELOPMENT_ECS_CLUSTER_ARN",
                "DEVELOPMENT_ECS_CONTAINER_NAMES",
                "DEVELOPMENT_ECS_EXECUTION_ROLE_ARN",
                "DEVELOPMENT_ECS_MIGRATION_TASK_FAMILY",
                "DEVELOPMENT_ECS_SECURITY_GROUP_IDS",
                "DEVELOPMENT_ECS_SUBNET_IDS",
                "DEVELOPMENT_ECS_TASK_ROLE_ARN",
                "DEVELOPMENT_ECS_WEB_SERVICE_NAME",
                "DEVELOPMENT_ECS_WEB_TASK_FAMILY",
                "DEVELOPMENT_ECS_WORKER_SERVICE_NAME",
                "DEVELOPMENT_ECS_WORKER_TASK_FAMILY",
                "DEVELOPMENT_KMS_KEY_ARN",
                "DEVELOPMENT_PUBLISHER_ROLE_ARN",
                "DEVELOPMENT_RESOURCE_ENVIRONMENT_TAG",
                "DEVELOPMENT_RESOURCE_PROJECT_TAG",
                "DEVELOPMENT_ROUTE53_HOSTED_ZONE_ID",
                "DEVELOPMENT_WEB_RELEASE_DESIRED_COUNT",
                "DEVELOPMENT_WEB_TARGET_GROUP_ARN",
                "DEVELOPMENT_WORKER_RELEASE_DESIRED_COUNT",
            },
        )
        self.assertNotIn("vars." + "SANDBOX_", workflow)

    def test_workflow_is_serialized_main_only_and_disabled_without_explicit_dispatch(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()

        self.assertNotIn("pull_request", workflow)
        self.assertIn("group: website-development-release", workflow)
        self.assertIn("cancel-in-progress: false", workflow)
        self.assertIn("deploy_development:", workflow)
        self.assertIn("probe_development:", workflow)
        self.assertNotIn("deploy_" + "sandbox", workflow)
        self.assertNotIn("probe_" + "sandbox", workflow)
        self.assertNotIn("vars." + "SANDBOX_", workflow)
        self.assertIn("default: false", workflow)
        self.assertIn("github.event_name == 'workflow_dispatch'", workflow)
        self.assertIn("github.ref == 'refs/heads/main'", workflow)
        self.assertEqual(workflow.count("id-token: write"), 7)
        self.assertIn(f"name: {SELECTED_TARGET.github_environment}", workflow)

    def test_failure_injection_is_dispatch_only_default_none_and_promotion_only(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()

        dispatch = workflow.split("workflow_dispatch:", maxsplit=1)[1].split(
            "\npermissions:", maxsplit=1
        )[0]
        self.assertIn("failure_injection:", dispatch)
        self.assertIn("default: none", dispatch)
        self.assertIn("options: [none, migration, post_mutation_smoke]", dispatch)
        self.assertIn("Controlled failure injection is promotion-only", workflow)
        self.assertIn("Controlled failure injection requires exact accepted release B", workflow)
        self.assertIn(
            "Controlled failure injection requires exact accepted release A as prior",
            workflow,
        )
        self.assertIn("RELEASE_A_SHA: 0f0ae208526fa2e76848cf4f5a87bd4aa26687ec", workflow)
        self.assertIn("RELEASE_B_SHA: e2b93beb1544170b6177ba55ea8fd6530b2e57a3", workflow)
        self.assertIn('if [[ "$prior_source" != "$RELEASE_A_SHA" ]]', workflow)
        self.assertEqual(workflow.count('--failure-injection "$FAILURE_INJECTION"'), 1)

    def test_exact_a_b_drill_sequence_and_build_once_reuse_are_fail_closed(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        dispatch = workflow.split("workflow_dispatch:", maxsplit=1)[1].split(
            "\npermissions:", maxsplit=1
        )[0]
        resolve = workflow.split("\n  resolve-release:\n", maxsplit=1)[1].split(
            "\n  quality:\n", maxsplit=1
        )[0]

        self.assertIn("reuse_existing_image:", dispatch)
        self.assertIn("published_image_record:", dispatch)
        self.assertIn("default: false", dispatch)
        self.assertIn("Initial release A requires no prior release", resolve)
        self.assertIn("reuse requires a published-image record", resolve)
        self.assertIn(
            "published_image_record is accepted only when reuse_existing_image=true", resolve
        )
        self.assertIn(
            "The controlled B post-mutation failure must reuse the published B image",
            resolve,
        )
        self.assertIn("Every B run after its migration drill must reuse", resolve)
        self.assertIn("Rollback requires reuse with no failure injection", resolve)
        self.assertIn("deploy.release_identity inspect-published", resolve)
        self.assertIn("identity_schema", resolve)
        # The reused record's platform is compared against the selected
        # deployment target's declared architecture, not a literal, so a
        # target that moves architecture cannot leave a stale pin behind.
        self.assertIn(
            "deploy.deployment_targets architecture --field build_platform",
            resolve,
        )
        self.assertIn(".platform == $build_platform", resolve)
        self.assertNotIn('.platform == "linux/', resolve)
        self.assertIn('.user == "10001:10001"', resolve)

    def test_schema2_identity_is_constructed_once_and_propagated_without_new_aws_access(
        self,
    ) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        document = yaml.safe_load(workflow)

        # Two construction sites: the first-attempt seal and the safe rerun
        # re-seal when attempt 1 was cancelled before uploading the artifact.
        # Both construct exactly one identity per run (either/or), never a
        # second timestamp alongside a restored one.
        self.assertEqual(workflow.count("deploy.release_identity construct"), 2)
        self.assertNotIn("get-download-url-for-layer", workflow)
        self.assertNotIn('--env "APP_VERSION=', workflow)

        resolve = document["jobs"]["resolve-release"]
        self.assertEqual(
            set(resolve["outputs"]),
            {
                "release_sha",
                "version",
                "constructed_at",
                "identity_schema",
                "resealed",
            },
        )
        upload = next(
            step
            for step in resolve["steps"]
            if step.get("name") == "Preserve the one sealed source identity"
        )
        self.assertEqual(upload["with"]["name"], "release-source-identity-${{ github.run_id }}")
        self.assertIn("github.run_attempt == 1", upload["if"])
        self.assertIn("steps.release.outputs.resealed == 'true'", upload["if"])

        build = next(
            step
            for step in document["jobs"]["container"]["steps"]
            if step.get("name")
            == "Build the production image once for the deployment target architecture"
        )["run"]
        for label in (
            "org.opencontainers.image.version=$VERSION",
            "org.opencontainers.image.revision=$RELEASE_SHA",
            "org.opencontainers.image.created=$CONSTRUCTED_AT",
        ):
            self.assertIn(label, build)

        fresh_publish = next(
            step
            for step in document["jobs"]["publish"]["steps"]
            if step.get("name") == "Push once and write the non-release published-image record"
        )["run"]
        self.assertIn('docker image push "$ECR_REPOSITORY_URI:$RELEASE_SHA"', fresh_publish)
        self.assertIn('docker image push "$ECR_REPOSITORY_URI:$VERSION"', fresh_publish)
        self.assertIn("aws ecr put-image \\", fresh_publish)
        self.assertIn('test "$version_digest" = "$image_digest"', fresh_publish)
        self.assertIn('test "$remote_config_digest" = "$local_config_digest"', fresh_publish)

        reuse = next(
            step
            for step in document["jobs"]["publish"]["steps"]
            if step.get("name") == "Verify and preserve the recorded immutable image without Docker"
        )["run"]
        self.assertIn('test "$version_digest" = "$recorded_digest"', reuse)
        self.assertIn(".config.digest) == $config", reuse)

    def test_automatic_rerun_restores_exact_sealed_identity_cache_and_can_never_rebuild(
        self,
    ) -> None:
        workflow_text = (ROOT / ".github/workflows/ci.yml").read_text()
        document = yaml.safe_load(workflow_text)
        # Rerun of a run whose first attempt never sealed the identity must
        # not fail silently: it either re-seals safely for the same SHA or
        # fails with an explicit ::error::. No bare `test -f` exit.
        bare_restore = "\n              test -f .tmp/prior-release/source-identity.json\n"
        self.assertNotIn(bare_restore, workflow_text)
        self.assertIn("No sealed source identity artifact found", workflow_text)
        self.assertIn("safely re-sealing the source identity", workflow_text)
        self.assertIn(
            "Rerun cannot safely re-seal the source identity",
            workflow_text,
        )
        self.assertIn("Restored source identity does not match", workflow_text)
        self.assertIn("::error::", workflow_text)
        # The safe re-seal is allowed only when nothing was published/deployed
        # by a prior attempt; otherwise the rerun fails closed.
        self.assertIn("development-published-image-", workflow_text)
        self.assertIn("release-image-", workflow_text)
        resolve_run = next(
            step
            for step in document["jobs"]["resolve-release"]["steps"]
            if step.get("id") == "release"
        )["run"]
        self.assertIn("if [[ -f .tmp/prior-release/source-identity.json ]]", resolve_run)
        self.assertIn('echo "resealed=false"', resolve_run)
        self.assertIn('echo "resealed=true"', resolve_run)
        steps = document["jobs"]["container"]["steps"]
        cache = next(step for step in steps if step.get("id") == "image-cache")
        self.assertEqual(cache["uses"], CACHE_V4)
        self.assertEqual(
            cache["with"]["key"],
            "tested-release-image-${{ needs.resolve-release.outputs.identity_schema }}-"
            "${{ needs.resolve-release.outputs.release_sha }}-"
            "${{ needs.resolve-release.outputs.version }}-"
            "${{ needs.resolve-release.outputs.constructed_at }}",
        )
        rejection = next(step for step in steps if step.get("name", "").startswith("Reject"))
        self.assertIn("github.run_attempt > 1", rejection["if"])
        self.assertIn("cache-hit != 'true'", rejection["if"])
        # A safe re-seal (no prior publish/deploy) produces a fresh identity
        # with a fresh cache key, so the rerun is allowed to build once.
        self.assertIn("needs.resolve-release.outputs.resealed != 'true'", rejection["if"])
        self.assertIn("::error::", rejection["run"])
        build = next(step for step in steps if "Build the production image" in step.get("name", ""))
        save = next(
            step for step in steps if "Preserve the one tested image" in step.get("name", "")
        )
        self.assertIn("cache-hit != 'true'", build["if"])
        self.assertIn("cache-hit != 'true'", save["if"])
        load = next(
            step for step in steps if "Load the immutable tested image" in step.get("name", "")
        )
        self.assertIn("cache-hit == 'true'", load["if"])
        handoff = next(step for step in steps if step.get("uses") == UPLOAD_ARTIFACT_V4)
        self.assertEqual(
            handoff["with"]["name"],
            "release-image-${{ needs.resolve-release.outputs.release_sha }}",
        )
        self.assertTrue(handoff["with"]["overwrite"])
        publish_steps = document["jobs"]["publish"]["steps"]
        download = next(
            step
            for step in publish_steps
            if step.get("uses") == DOWNLOAD_ARTIFACT_V4
            and step.get("with", {}).get("name", "").startswith("release-image-")
        )
        self.assertEqual(download["with"]["name"], handoff["with"]["name"])

    def test_terminal_artifacts_are_attempt_qualified_bounded_and_recover_on_failure(self) -> None:
        document = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
        deploy_steps = document["jobs"]["deploy"]["steps"]
        by_id = {step["id"]: step for step in deploy_steps if "id" in step}
        for step_id in ("evidence_upload", "smoke_upload", "success_record_upload"):
            step = by_id[step_id]
            self.assertTrue(step["continue-on-error"])
            self.assertEqual(step["timeout-minutes"], 2)
            self.assertIn("github.run_attempt", step["with"]["name"])
        success = by_id["success_record_upload"]
        self.assertIn("steps.evidence_upload.outcome == 'success'", success["if"])
        self.assertIn("steps.smoke_upload.outcome == 'success'", success["if"])
        recovery = by_id["finalization_recovery"]
        self.assertIn("steps.release.outcome == 'success'", recovery["if"])
        self.assertIn("restore-finalization", recovery["run"])
        self.assertIn("recovery-context.json", recovery["run"])
        self.assertIn("--evidence-path .tmp/deployment/deployment-evidence.json", recovery["run"])
        self.assertLess(
            deploy_steps.index(by_id["evidence_upload"]),
            deploy_steps.index(by_id["success_record_upload"]),
        )
        builder = by_id["evidence_builder"]
        self.assertEqual(builder["env"]["CONTROLLER_OUTCOME"], "${{ steps.release.outcome }}")
        self.assertIn(
            'os.environ.get("CONTROLLER_OUTCOME") == "success"',
            builder["run"],
        )
        self.assertIn("deployer_before_checkpoint", builder["run"])
        checkpoint_capture = next(
            step
            for step in deploy_steps
            if step.get("name") == "Capture the exact pre-mutation recovery checkpoint"
        )
        checkpoint_upload = next(
            step
            for step in deploy_steps
            if step.get("name") == "Preserve the exact pre-mutation incident checkpoint"
        )
        release = by_id["release"]
        self.assertIn("deploy.cli capture-recovery", checkpoint_capture["run"])
        self.assertIn("github.run_attempt", checkpoint_upload["with"]["name"])
        self.assertEqual(checkpoint_upload["timeout-minutes"], 2)
        self.assertLess(deploy_steps.index(checkpoint_upload), deploy_steps.index(release))
        self.assertNotIn("continue-on-error", checkpoint_upload)

    def test_workflow_uses_uv_on_runner_and_direct_python_in_image(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        for line in workflow.splitlines():
            if "python " in line or line.rstrip().endswith("python - <<'PY'"):
                if (
                    '"$image" -c ' in line
                    or "docker exec dtc-web " in line
                    or "scripts.verify_static_manifest" in line
                ):
                    self.assertNotIn("uv run", line, line)
                else:
                    self.assertIn("uv run", line, line)

    def test_deployer_session_preserves_a_bounded_recovery_reserve(self) -> None:
        document = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
        deploy_steps = document["jobs"]["deploy"]["steps"]
        assume = next(step for step in deploy_steps if step.get("uses") == AWS_CREDENTIALS_V4)
        self.assertEqual(assume["with"]["role-duration-seconds"], 3600)
        release = next(step for step in deploy_steps if step.get("id") == "release")
        self.assertIn("--timeout-seconds 180", release["run"])
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        self.assertEqual(workflow.count("--timeout-seconds 180"), 2)
        self.assertEqual(
            workflow.count("--web-stabilization-timeout-seconds 240"),
            2,
        )
        self.assertEqual(
            workflow.count("--worker-stabilization-timeout-seconds 420"),
            2,
        )
        self.assertEqual(workflow.count("--web-recovery-timeout-seconds 240"), 2)
        self.assertEqual(workflow.count("--worker-recovery-timeout-seconds 420"), 2)
        self.assertEqual(workflow.count("--recovery-phase-timeout-seconds 720"), 2)
        dispatch = workflow.split("workflow_dispatch:", maxsplit=1)[1].split(
            "\npermissions:", maxsplit=1
        )[0]
        self.assertNotIn("stabilization-timeout", dispatch)
        self.assertNotIn("recovery-timeout", dispatch)
        recovery = next(step for step in deploy_steps if step.get("id") == "finalization_recovery")
        self.assertEqual(recovery["timeout-minutes"], 12)
        critical_upload_minutes = sum(
            step.get("timeout-minutes", 0)
            for step in deploy_steps
            if step.get("id") in {"evidence_upload", "smoke_upload", "success_record_upload"}
        )
        self.assertEqual(critical_upload_minutes, 6)
        worst_case_seconds = (
            180
            + 120
            + WEB_STABILIZATION_TIMEOUT_SECONDS
            + 180
            + WORKER_STABILIZATION_TIMEOUT_SECONDS
            + 180
            + critical_upload_minutes * 60
            + recovery["timeout-minutes"] * 60
        )
        self.assertEqual(worst_case_seconds, 2400)
        self.assertGreaterEqual(3600 - worst_case_seconds, 20 * 60)

    def test_reuse_path_cannot_build_load_login_or_push_and_keeps_publish_artifact(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        container = workflow.split("\n  container:\n", maxsplit=1)[1].split(
            "\n  publish:\n", maxsplit=1
        )[0]
        publish = workflow.split("\n  publish:\n", maxsplit=1)[1].split(
            "\n  deploy:\n", maxsplit=1
        )[0]
        reuse = publish.split(
            "- name: Verify and preserve the recorded immutable image without Docker",
            maxsplit=1,
        )[1].split("- id: image", maxsplit=1)[0]

        build_condition = (
            "if: github.event_name != 'workflow_dispatch' || inputs.reuse_existing_image == false"
        )
        self.assertGreaterEqual(container.count(build_condition), 3)
        self.assertIn(
            "if: github.event_name == 'workflow_dispatch' && inputs.reuse_existing_image == true",
            reuse,
        )
        for forbidden in (
            "docker buildx build",
            "docker image load",
            "docker login",
            "docker image push",
            "docker pull",
        ):
            self.assertNotIn(forbidden, reuse)
        self.assertIn("aws ecr describe-images", reuse)
        self.assertIn("aws ecr batch-get-image", reuse)
        self.assertIn("imageManifest | fromjson | .config.digest", reuse)
        self.assertIn("development-published-image-", publish)
        self.assertIn("retention-days: 90", publish)
        self.assertLess(
            publish.index("Preserve the published-image record independently of deployment"),
            workflow.index("\n  deploy:\n"),
        )

    def test_auto_cd_is_always_on_for_push_stale_safe_and_captures_prior_under_deployer(
        self,
    ) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        publish = workflow.split("\n  publish:\n", maxsplit=1)[1].split(
            "\n  deploy:\n", maxsplit=1
        )[0]
        deploy = workflow.split("\n  deploy:\n", maxsplit=1)[1].split(
            "\n  probe-contract:\n", maxsplit=1
        )[0]

        capture = workflow.split("\n  auto-capture-prior:\n", maxsplit=1)[1].split(
            "\n  publish:\n", maxsplit=1
        )[0]
        self.assertNotIn("DEVELOPMENT_AUTO_DEPLOY", workflow)
        self.assertIn("github.event_name == 'push'", publish)
        self.assertIn("github.event_name == 'push'", deploy)
        for section, label in (
            (capture, "Verify current-main controller immediately before prior-capture OIDC"),
            (publish, "Verify current-main controller immediately before publisher OIDC"),
            (deploy, "Verify current-main controller immediately before deployer OIDC"),
        ):
            stale = section.index(label)
            assume = section.index(f"- uses: {AWS_CREDENTIALS_V4}")
            self.assertLess(stale, assume)
            between = section[stale:assume]
            self.assertIn("refs/remotes/origin/main", between)
            self.assertIn("$GITHUB_SHA", between)
        self.assertIn("deploy.cli capture-current", capture)
        self.assertNotIn("aws ecr", capture)
        self.assertNotIn("docker image push", capture)
        self.assertIn("needs.auto-capture-prior.result == 'success'", publish)
        self.assertIn("needs.auto-capture-prior.result == 'skipped'", publish)
        self.assertIn("--active-service-pair .tmp/deployment/active-service-pair.json", deploy)
        self.assertNotIn("deploy.cli capture-current", deploy)
        self.assertIn("always()", publish)
        self.assertIn("always()", deploy)

    def test_probe_is_current_main_only_and_skips_every_release_mutation_job(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()

        dispatch = workflow.split("workflow_dispatch:", maxsplit=1)[1].split(
            "\npermissions:", maxsplit=1
        )[0]
        self.assertIn("probe_development:", dispatch)
        self.assertIn("options: [promote, rollback, probe]", dispatch)
        self.assertIn("Workflow controller is not the current main commit", workflow)
        self.assertIn("OIDC probes run only from the current main source", workflow)
        self.assertIn("probe-contract:", workflow)
        self.assertIn("probe-publisher:", workflow)
        self.assertIn("probe-deployer:", workflow)
        self.assertIn("probe-wrong-main-claims:", workflow)
        self.assertIn("probe-wrong-environment-claim:", workflow)
        self.assertGreaterEqual(workflow.count("inputs.operation != 'probe'"), 6)

        probe_jobs = workflow.split("\n  probe-contract:\n", maxsplit=1)[1]
        for forbidden in (
            "docker buildx build",
            "docker image push",
            "deploy.cli promote",
            "deploy.cli rollback",
            "actions/upload-artifact",
        ):
            self.assertNotIn(forbidden, probe_jobs)
        self.assertIn("core.tests.test_deployment_oidc_probe", probe_jobs)

    def test_wrong_claim_jobs_validate_exact_nonsecret_role_inputs_first(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()

        wrong_claims = workflow.split("\n  probe-wrong-main-claims:\n", maxsplit=1)[1]
        self.assertIn("Select and validate exact wrong-claim probe inputs", wrong_claims)
        self.assertIn("deploy.legacy_development_compatibility", wrong_claims)
        self.assertNotIn("website-" + "sandbox-github-deployer", wrong_claims)
        self.assertNotIn("continue-on-error: true", wrong_claims)
        self.assertIn("deploy.development_oidc_claim_probe", wrong_claims)
        self.assertIn("--audience dtc.invalid.example", wrong_claims)
        self.assertIn("AWS_EC2_METADATA_DISABLED: true", wrong_claims)

    def test_every_oidc_request_is_immediately_preceded_by_current_main_verification(self) -> None:
        document = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
        jobs = document["jobs"]
        configured_jobs = (
            "auto-capture-prior",
            "publish",
            "deploy",
            "probe-publisher",
            "probe-deployer",
        )
        for job_name in configured_jobs:
            steps = jobs[job_name]["steps"]
            assume_indexes = [
                index for index, step in enumerate(steps) if step.get("uses") == AWS_CREDENTIALS_V4
            ]
            self.assertEqual(len(assume_indexes), 1)
            previous = steps[assume_indexes[0] - 1]
            self.assertIn("Verify current-main controller immediately before", previous["name"])
            self.assertIn("refs/remotes/origin/main", previous["run"])

        for job_name in ("probe-wrong-main-claims", "probe-wrong-environment-claim"):
            steps = jobs[job_name]["steps"]
            token_indexes = [
                index
                for index, step in enumerate(steps)
                if "deploy.development_oidc_claim_probe" in step.get("run", "")
            ]
            self.assertTrue(token_indexes)
            for index in token_indexes:
                previous = steps[index - 1]
                self.assertIn("Verify current-main controller immediately before", previous["name"])
                self.assertIn("refs/remotes/origin/main", previous["run"])
                self.assertIn('test "$RELEASE_SHA" = "$controller"', previous["run"])

    def test_deployer_probe_rejects_any_nonwebsite_target_group_before_assumption(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        deployer_probe = workflow.split("\n  probe-deployer:\n", maxsplit=1)[1].split(
            "\n  probe-wrong-main-claims:\n", maxsplit=1
        )[0]
        validation = deployer_probe.split(
            "- name: Validate exact deployer probe inputs", maxsplit=1
        )[1].split(f"- uses: {AWS_CREDENTIALS_V4}", maxsplit=1)[0]

        self.assertIn(
            "deploy.legacy_development_compatibility deployer-probe",
            validation,
        )
        self.assertNotIn('test -n "$WEB_TARGET_GROUP_ARN"', validation)

    def test_route53_zone_is_exactly_validated_for_both_probe_roles_only(self) -> None:
        workflow_path = ROOT / ".github/workflows/ci.yml"
        workflow = workflow_path.read_text()
        document = yaml.safe_load(workflow)
        jobs = document["jobs"]
        variable_expression = "${{ vars.DEVELOPMENT_ROUTE53_HOSTED_ZONE_ID }}"

        for job_name, role in (
            ("probe-publisher", "publisher"),
            ("probe-deployer", "deployer"),
        ):
            steps = jobs[job_name]["steps"]
            validation = next(
                step for step in steps if step.get("name") == f"Validate exact {role} probe inputs"
            )
            credential_index = next(
                index for index, step in enumerate(steps) if step.get("uses") == AWS_CREDENTIALS_V4
            )
            self.assertLess(steps.index(validation), credential_index)
            self.assertEqual(validation["env"]["HOSTED_ZONE_ID"], variable_expression)
            self.assertIn("deploy.legacy_development_compatibility", validation["run"])

            probe = next(
                step
                for step in steps
                if f"python -m deploy.development_oidc_probe {role}" in step.get("run", "")
            )
            self.assertEqual(probe["env"]["HOSTED_ZONE_ID"], variable_expression)
            self.assertIn('--hosted-zone-id "$HOSTED_ZONE_ID"', probe["run"])

        self.assertEqual(workflow.count("vars.DEVELOPMENT_ROUTE53_HOSTED_ZONE_ID"), 4)
        for job_name, job in jobs.items():
            if job_name not in {"probe-publisher", "probe-deployer"}:
                self.assertNotIn("DEVELOPMENT_ROUTE53_HOSTED_ZONE_ID", str(job))

    def test_kms_key_is_exactly_validated_and_wired_once_for_both_probe_roles_only(self) -> None:
        workflow_path = ROOT / ".github/workflows/ci.yml"
        workflow = workflow_path.read_text()
        document = yaml.safe_load(workflow)
        jobs = document["jobs"]
        variable_expression = "${{ vars.DEVELOPMENT_KMS_KEY_ARN }}"
        for job_name, role in (
            ("probe-publisher", "publisher"),
            ("probe-deployer", "deployer"),
        ):
            with self.subTest(job_name=job_name):
                steps = jobs[job_name]["steps"]
                validation = next(
                    step
                    for step in steps
                    if step.get("name") == f"Validate exact {role} probe inputs"
                )
                credential_index = next(
                    index
                    for index, step in enumerate(steps)
                    if step.get("uses") == AWS_CREDENTIALS_V4
                )
                self.assertLess(steps.index(validation), credential_index)
                self.assertEqual(validation["env"]["KMS_KEY_ARN"], variable_expression)
                self.assertIn("deploy.legacy_development_compatibility", validation["run"])

                probe = next(
                    step
                    for step in steps
                    if f"python -m deploy.development_oidc_probe {role}" in step.get("run", "")
                )
                self.assertEqual(probe["env"]["KMS_KEY_ARN"], variable_expression)
                self.assertEqual(probe["run"].count('--kms-key-arn "$KMS_KEY_ARN"'), 1)

        self.assertEqual(workflow.count("vars.DEVELOPMENT_KMS_KEY_ARN"), 4)
        self.assertEqual(workflow.count('--kms-key-arn "$KMS_KEY_ARN"'), 2)
        for job_name, job in jobs.items():
            if job_name not in {"probe-publisher", "probe-deployer"}:
                self.assertNotIn("DEVELOPMENT_KMS_KEY_ARN", str(job))

    def test_gate_b_operator_contract_is_exact_and_workflow_isolated(self) -> None:
        seed_path = ROOT / "deploy/gate_b_binding_seed.json"
        contract_path = ROOT / "deploy/gate_b_execution_contract.json"
        seed = json.loads(seed_path.read_text())
        contract = json.loads(contract_path.read_text())

        self.assertEqual(seed["schema_version"], 1)
        self.assertEqual(seed["seed_id"], "website-sandbox-gate-b-binding-v1")
        self.assertEqual(contract["schema_version"], 1)
        self.assertEqual(contract["contract_id"], "website-sandbox-gate-b-execution-v1")
        self.assertEqual(seed["source_binding"], contract["source_binding"])
        self.assertEqual(
            hashlib.sha256(seed_path.read_bytes()).hexdigest(),
            contract["bindings"]["seed_file_sha256"],
        )
        canonical_seed = json.dumps(seed, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(
            hashlib.sha256(canonical_seed).hexdigest(),
            contract["bindings"]["seed_canonical_sha256"],
        )
        canonical_dns = json.dumps(
            seed["dns_records"], sort_keys=True, separators=(",", ":")
        ).encode()
        self.assertEqual(hashlib.sha256(canonical_dns).hexdigest(), seed["dns_records_sha256"])
        canonical_full_dns = json.dumps(
            seed["normalized_dns_full_records"], sort_keys=True, separators=(",", ":")
        ).encode()
        self.assertEqual(
            hashlib.sha256(canonical_full_dns).hexdigest(),
            seed["normalized_dns_full_records_sha256"],
        )
        self.assertEqual(seed["source_dns_full_records_bytes"], 1242)
        self.assertEqual(
            seed["source_dns_full_records_sha256"],
            "4cadb0505d61e04a7e652b7f2c2e303bfa573407a65dffc30d9fbf6d2708b0e7",
        )
        self.assertEqual(len(seed["secret_arns"]), 6)
        self.assertEqual(len(seed["dns_records"]), 6)
        self.assertEqual(len(seed["normalized_dns_full_records"]), 6)
        self.assertEqual(len(seed["github_repository_variables"]), 7)
        self.assertEqual(len(seed["github_environment_variables"]), 18)
        self.assertEqual(seed["github_repository_variables"]["SANDBOX_AUTO_DEPLOY"], "false")
        self.assertEqual(
            seed["operator_parent"],
            {
                "account_id": "817685572750",
                "forbidden_role_names": [
                    "website-sandbox-github-publisher",
                    "website-sandbox-github-deployer",
                    "website-sandbox-task-application",
                    "website-sandbox-task-execution",
                ],
                "role_arn": "arn:aws:iam::817685572750:role/phone-aws-sandbox-role",
                "role_id": "AROA34YO3VSHI2OCVBKTW",
                "session_name_pattern": "^phone-sandbox-[0-9a-f]{8}$",
            },
        )

        graph = contract["graph"]
        operations = graph["operations"]
        self.assertEqual(graph["provider_operation_count"], 174)
        self.assertEqual(graph["non_simulator_operation_count"], 84)
        self.assertEqual(graph["aws_readback_operation_count"], 58)
        self.assertEqual(graph["github_operation_count"], 26)
        self.assertEqual(graph["simulator_operation_count"], 90)
        self.assertEqual(graph["expected_nonzero_count"], 5)
        self.assertEqual(len(operations), 84)
        self.assertEqual([item["sequence"] for item in operations], list(range(1, 85)))
        self.assertEqual(len({item["id"] for item in operations}), 84)
        self.assertEqual(operations[0]["id"], "sts-caller")
        self.assertEqual(operations[0]["phase"], "identity")
        self.assertEqual(
            operations[0]["argv"][1:],
            ["sts", "get-caller-identity", "--no-cli-pager", "--output", "json"],
        )
        self.assertEqual(sum(item["provider"] == "aws" for item in operations), 58)
        self.assertEqual(sum(item["provider"] == "github" for item in operations), 26)
        self.assertEqual(
            sum(item["expected"]["exit_code"] == "nonzero" for item in operations),
            5,
        )
        expected_absences = {
            "s3-policy": "NoSuchBucketPolicy",
            "s3-lock-object": "404",
            "ecr-zero-digest": "ImageNotFoundException",
            "ecr-repository-policy": "RepositoryPolicyNotFoundException",
            "ecr-registry-policy": "RegistryPolicyNotFoundException",
        }
        self.assertEqual(
            {
                item["id"]: item["expected"]["error_code"]
                for item in operations
                if item["expected"]["exit_code"] == "nonzero"
            },
            expected_absences,
        )
        self.assertEqual(
            graph["simulator_recipe"]["source_sha256"],
            "838fa6daca8b0760350e13a60e5e42fa059cbf51f5526749098b5a6aeafd9ad1",
        )
        self.assertEqual(graph["simulator_recipe"]["count"], 90)
        self.assertEqual(contract["credential_process"]["resolve_count"], 1)
        self.assertEqual(contract["credential_process"]["minimum_ttl_seconds_at_start"], 840)
        self.assertEqual(contract["credential_process"]["hard_reserve_seconds"], 120)
        self.assertFalse(contract["credential_process"]["refresh_allowed"])
        self.assertEqual(
            contract["child_environments"]["aws_fixed_values"]["AWS_CONFIG_FILE"],
            "/dev/null",
        )
        self.assertEqual(
            contract["child_environments"]["aws_fixed_values"]["AWS_SHARED_CREDENTIALS_FILE"],
            "/dev/null",
        )
        self.assertFalse(contract["limits"]["resume_allowed"])
        self.assertEqual(contract["limits"]["retry_count"], 0)
        self.assertTrue(contract["limits"]["require_owner_euid"])
        self.assertTrue(contract["limits"]["require_single_link"])
        self.assertEqual(contract["limits"]["success_stderr"], "empty")
        self.assertEqual(contract["limits"]["accepted_error_stdout"], "empty")

        commands = "\n".join(" ".join(item["argv"]) for item in operations).lower()
        for forbidden in (
            " s3api get-object ",
            " secretsmanager get-secret-value ",
            "terraform ",
            "workflow run",
            "--debug",
            "--policy-input-list",
            "--resource-policy",
            "--caller-arn",
        ):
            self.assertNotIn(forbidden, commands)

        frozen_hashes = {
            "deploy/gate_b_evidence.py": (
                "52d93e9b2757c75c4ec633ac2d903fdce658b107481382025c22bf0f9d276b68"
            ),
            "deploy/gate_b_manifest.json": (
                "c96f710091adfc0e9c85ed02329238f374118766f46f630ea956794015987985"
            ),
            "core/tests/test_gate_b_evidence.py": (
                "4dd65a576f3bd3d3bd2dff41170ee161f45ffe5362a4e4e1f8af0feabc081027"
            ),
            "deploy/oidc_probe.py": (
                "10f38b3c3df04c763f0e09ffe6128fc9d9fe174c4f3f7f161600992fcd84e2ff"
            ),
            "deploy/oidc_claim_probe.py": (
                "693b1844e5e1c40709ce368ecb6bef22814a5912ceaa635288f0d0204a75ba28"
            ),
            "core/tests/test_deployment_oidc_probe.py": (
                "58b447bc72ddfd11359f801087ba5a2f896f0d56bff7a832c6a2768d34f74b92"
            ),
            "pyproject.toml": STUDIO_COURSES_PYPROJECT_SHA256,
            "uv.lock": SECURITY_REMEDIATED_UV_LOCK_SHA256,
        }
        for relative_path, expected_hash in frozen_hashes.items():
            self.assertEqual(
                hashlib.sha256((ROOT / relative_path).read_bytes()).hexdigest(),
                expected_hash,
                f"{relative_path} changed without resealing: review the diff, then "
                "`sha256sum <file>` and update the frozen hash in "
                "core/tests/test_deployment_workflow.py in the same commit.",
            )
        historical_workflow = subprocess.run(
            [
                "git",
                "show",
                f"{HISTORICAL_WORKFLOW_COMMIT}:.github/workflows/ci.yml",
            ],
            cwd=ROOT,
            check=True,
            capture_output=True,
        ).stdout
        self.assertEqual(
            hashlib.sha256(historical_workflow).hexdigest(), HISTORICAL_WORKFLOW_SHA256
        )

        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        self.assertNotIn("gate_b_operator", workflow)
        self.assertNotIn("gate_b_assembler", workflow)

    def test_source_selection_is_exact_reachable_and_separate_from_controller(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()

        self.assertIn("^[0-9a-f]{40}$", workflow)
        self.assertIn('git cat-file -e "${candidate}^{commit}"', workflow)
        self.assertIn("git merge-base --is-ancestor", workflow)
        self.assertGreaterEqual(
            workflow.count("ref: ${{ needs.resolve-release.outputs.release_sha }}"), 4
        )
        self.assertGreaterEqual(workflow.count("path: .tmp/release-source"), 4)
        deploy_section = workflow.split("\n  deploy:\n", maxsplit=1)[1]
        self.assertIn(f"- uses: {CHECKOUT_V4}", deploy_section)
        self.assertNotIn("path: .tmp/release-source", deploy_section)

    def test_one_image_is_built_tested_and_published_only_after_all_gates(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()

        self.assertEqual(workflow.count("docker buildx build"), 1)
        # One image, built for the architecture the deployment target declares.
        # The platform is resolved from the target rather than pinned here, so a
        # literal cannot outlive a change to task_cpu_architecture.
        self.assertIn('--platform "$build_platform"', workflow)
        self.assertNotIn("--platform linux/", workflow)
        self.assertIn("org.opencontainers.image.revision=$RELEASE_SHA", workflow)
        self.assertIn("10001:10001", workflow)
        self.assertIn(
            "needs: [resolve-release, quality, django, playwright, container, screenshots]",
            workflow,
        )
        self.assertIn("ImageNotFoundException", workflow)
        self.assertIn("Rollback requires reuse with no failure injection", workflow)
        self.assertIn("published-image record independently of deployment", workflow)
        self.assertNotIn("terraform apply", workflow)

    def test_container_jobs_build_and_run_on_the_declared_target_architecture(self) -> None:
        """The image, the runner, and the plan all follow one declared value.

        ECS starts a task whose image was built for the other architecture and
        it dies without a useful log, so the pipeline must not hold a literal
        that can outlive ``task_cpu_architecture``.  The container jobs also
        *run* the image they build, so their runner has to execute the target
        architecture natively rather than under emulation.
        """

        for name in (".github/workflows/ci.yml", ".github/workflows/scheduled-full-regression.yml"):
            with self.subTest(workflow=name):
                text = (ROOT / name).read_text()
                document = yaml.safe_load(text)
                container = document["jobs"]["container"]

                self.assertEqual(container["runs-on"], SELECTED_TARGET.runner_label)
                self.assertEqual(
                    document["env"]["VERIFICATION_CONTAINER_ARCHITECTURE"],
                    SELECTED_TARGET.runner_machine,
                )
                # GitHub builds the pinned runner label from its own hosted
                # image, so authorizing only the machine leaves the plan bound to
                # the planner's image and rejects the job it authorized.  A
                # moving label runs the planner's own image and declares nothing.
                self.assertEqual(
                    document["env"].get("VERIFICATION_CONTAINER_RUNNER_IMAGE"),
                    SELECTED_TARGET.runner_image,
                )
                steps = "\n".join(str(step.get("run", "")) for step in container["steps"])
                self.assertIn(
                    "deploy.deployment_targets architecture --field build_platform", steps
                )
                self.assertIn(
                    "deploy.deployment_targets architecture --field image_architecture", steps
                )
                self.assertIn(
                    "docker image inspect --format '{{.Architecture}}' "
                    '"$image")" = "$image_architecture"',
                    steps,
                )
                self.assertIn("image_architecture_matches_deployment_target", steps)
                self.assertNotIn("image_architecture_amd64", text)
                self.assertNotIn('= "amd64"', text)

    def test_every_environment_scoped_job_names_the_selected_target_environment(self) -> None:
        """The GitHub environment is the OIDC subject, so it cannot be a stale literal.

        A job declaring ``environment: <name>`` receives the subject
        ``repo:<immutable-repo>:environment:<name>`` and the deployer role's
        trust policy admits exactly one value.  When the two disagree, STS
        rejects the token at the trust boundary and reports only ``Not
        authorized to perform sts:AssumeRoleWithWebIdentity`` -- it never says
        which claim differed -- so every prior job is green and the failure
        reads as a missing IAM permission.  That is what happened when the
        target was re-pointed away from the destroyed sandbox stack and these
        four literals stayed behind.  The literal must therefore fail a test,
        not a deploy.
        """

        document = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
        environments = {
            job_name: job["environment"]
            for job_name, job in document["jobs"].items()
            if "environment" in job
        }

        self.assertEqual(
            sorted(environments),
            ["auto-capture-prior", "deploy", "probe-deployer", "probe-wrong-environment-claim"],
        )
        for job_name, environment in environments.items():
            with self.subTest(job=job_name):
                name = environment["name"]
                self.assertEqual(name, SELECTED_TARGET.github_environment)
                # The authorisation boundary stays statically auditable in the
                # workflow: an expression would let a job output decide which
                # role the deploy job can reach.
                self.assertNotIn("${{", name)

    def test_no_reviewed_environment_other_than_the_selected_one_is_reachable(self) -> None:
        """No workflow may mint a token for another target's environment.

        Environment-scoped variables shadow repository ones, so a job that names
        a wrong-but-reviewed environment reads that stack's identifiers even
        after the correct repository variables are set.
        """

        others = {
            target.github_environment
            for target in DEPLOYMENT_TARGETS.values()
            if target.github_environment != SELECTED_TARGET.github_environment
        }
        self.assertTrue(others, "the drift guard needs at least one other reviewed environment")

        for workflow_name in (
            ".github/workflows/ci.yml",
            ".github/workflows/scheduled-full-regression.yml",
        ):
            document = yaml.safe_load((ROOT / workflow_name).read_text())
            for job_name, job in document["jobs"].items():
                with self.subTest(workflow=workflow_name, job=job_name):
                    environment = job.get("environment")
                    if environment is None:
                        continue
                    self.assertNotIn(environment["name"], others)

    def test_the_probe_operation_is_pinned_to_a_retired_target_and_cannot_pre_flight(self) -> None:
        """The `probe` path is retired, and this records that as a fact, not a hope.

        ``deploy/oidc_probe.py`` refuses any account, region or repository that
        is not the destroyed sandbox stack's, and it is content-frozen by the
        Gate-B attestation in
        ``test_gate_b_operator_contract_is_exact_and_workflow_isolated`` -- so it
        cannot be re-pointed in place, and the workflow passes it the sandbox
        account literal to match.  The consequence is that there is no working
        non-mutating pre-flight before the first production deploy; the offline
        claim comparison in the production bootstrap runbook is the substitute.

        This test fails the moment the sandbox profile is retired out of
        existence, which is deliberate: re-pointing the probe at the selected
        target is the work that unblocks removing the profile, and neither
        should be able to happen quietly without the other.
        """

        retired = registered_target("website-sandbox")
        self.assertTrue(retired.retired)
        self.assertNotEqual(retired.aws_account_id, SELECTED_TARGET.aws_account_id)

        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        account_literals = set(re.findall(r"--account-id ([0-9]{12})", workflow))
        self.assertEqual(account_literals, {retired.aws_account_id})

        document = yaml.safe_load(workflow)
        for job_name, job in document["jobs"].items():
            steps = "\n".join(str(step.get("run", "")) for step in job.get("steps", []))
            if "--account-id" not in steps:
                continue
            with self.subTest(job=job_name):
                # Only the dispatch-only probe path may carry it, so no push or
                # deploy job can reach the destroyed account.
                self.assertIn("inputs.operation == 'probe'", str(job["if"]))

    def test_publish_records_the_declared_platform_of_the_image_it_pushes(self) -> None:
        document = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
        push = next(
            step
            for step in document["jobs"]["publish"]["steps"]
            if step.get("name") == "Push once and write the non-release published-image record"
        )["run"]

        self.assertIn(
            '--platform "$(uv run --frozen python -m deploy.deployment_targets '
            'architecture --field build_platform)"',
            push,
        )
        self.assertIn(
            "docker image inspect --format '{{.Architecture}}' "
            '"dtc-website:$RELEASE_SHA")" = "$image_architecture"',
            push,
        )

    def test_reviewed_targets_map_their_architecture_to_one_set_of_names(self) -> None:
        arm, intel = CPU_ARCHITECTURES["ARM64"], CPU_ARCHITECTURES["X86_64"]

        self.assertEqual(arm.build_platform, "linux/arm64")
        self.assertEqual(arm.image_architecture, "arm64")
        self.assertEqual(arm.runner_machine, "aarch64")
        self.assertEqual(arm.runner_label, "ubuntu-24.04-arm")
        self.assertEqual(arm.runner_image, "ubuntu24-arm64")
        self.assertEqual(intel.build_platform, "linux/amd64")
        self.assertEqual(intel.image_architecture, "amd64")
        self.assertEqual(intel.runner_machine, "x86_64")
        # ``ubuntu-latest`` is a moving alias: it resolves to the same image the
        # planner runs, so there is no separate family to authorize.
        self.assertIsNone(intel.runner_image)
        self.assertEqual(
            architecture_fields(),
            {
                "task_cpu_architecture": SELECTED_TARGET.task_cpu_architecture,
                "build_platform": SELECTED_TARGET.build_platform,
                "image_architecture": SELECTED_TARGET.image_architecture,
                "runner_machine": SELECTED_TARGET.runner_machine,
                "runner_label": SELECTED_TARGET.runner_label,
            },
        )
        with self.assertRaises(DeploymentTargetError):
            replace(SELECTED_TARGET, task_cpu_architecture="RISCV64")

    def test_release_refuses_a_task_definition_of_another_architecture(self) -> None:
        source_sha, image_digest = "a" * 40, "sha256:" + "b" * 64
        identity = ReleaseIdentity(
            source_sha,
            image_digest,
            SELECTED_TARGET.ecr_repository_uri,
            f"20260809-143205-{source_sha[:7]}",
        )
        config = TaskDefinitionConfig(
            families={
                "web": SELECTED_TARGET.web_task_family,
                "worker": SELECTED_TARGET.worker_task_family,
                "migration": SELECTED_TARGET.migration_task_family,
            },
            container_names={"web": "web", "worker": "worker", "migration": "migration"},
            task_role_arn=SELECTED_TARGET.task_role_arn,
            execution_role_arn=SELECTED_TARGET.execution_role_arn,
        )
        base = {
            "family": "web",
            "taskRoleArn": SELECTED_TARGET.task_role_arn,
            "executionRoleArn": SELECTED_TARGET.execution_role_arn,
            "runtimePlatform": {
                "cpuArchitecture": SELECTED_TARGET.task_cpu_architecture,
                "operatingSystemFamily": "LINUX",
            },
            "containerDefinitions": [
                {
                    "name": "web",
                    "image": identity.image,
                    "user": "10001:10001",
                    "essential": True,
                    "command": ["web"],
                    "environment": [
                        {"name": name, "value": value}
                        for name, value in sorted(
                            {
                                **SELECTED_TARGET.fixed_nonsecret_environment,
                                "VERSION": identity.version,
                                "SOURCE_SHA": identity.source_sha,
                                "IMAGE_DIGEST": identity.image_digest,
                            }.items()
                        )
                    ],
                    "secrets": [
                        {
                            "name": "DATABASE_URL",
                            "valueFrom": (
                                f"arn:aws:secretsmanager:{SELECTED_TARGET.aws_region}:"
                                f"{SELECTED_TARGET.aws_account_id}:secret:"
                                f"{SELECTED_TARGET.resource_namespace}/database-url-AbCdEf"
                            ),
                        },
                        {
                            "name": "DJANGO_SECRET_KEY",
                            "valueFrom": (
                                f"arn:aws:secretsmanager:{SELECTED_TARGET.aws_region}:"
                                f"{SELECTED_TARGET.aws_account_id}:secret:"
                                f"{SELECTED_TARGET.resource_namespace}/django-secret-key-AbCdEf"
                            ),
                        },
                    ],
                }
            ],
        }

        def as_worker(task: dict[str, Any]) -> dict[str, Any]:
            worker = deepcopy(task)
            worker["family"] = SELECTED_TARGET.worker_task_family
            container = worker["containerDefinitions"][0]
            container["name"] = "worker"
            container["command"] = ["worker"]
            return worker

        base["family"] = SELECTED_TARGET.web_task_family
        assert_normalized_service_pair(
            {"web": deepcopy(base), "worker": as_worker(base)}, identity, config
        )

        for mutation in (
            {"cpuArchitecture": "X86_64", "operatingSystemFamily": "LINUX"},
            {"operatingSystemFamily": "LINUX"},
            {
                "cpuArchitecture": SELECTED_TARGET.task_cpu_architecture,
                "operatingSystemFamily": "WINDOWS_SERVER_2019_CORE",
            },
        ):
            with self.subTest(runtime_platform=mutation):
                web = deepcopy(base)
                web["runtimePlatform"] = mutation
                with self.assertRaises(ReleaseContractError):
                    assert_normalized_service_pair(
                        {"web": web, "worker": as_worker(base)}, identity, config
                    )

        without_platform = deepcopy(base)
        without_platform.pop("runtimePlatform")
        with self.assertRaises(ReleaseContractError):
            assert_normalized_service_pair(
                {"web": without_platform, "worker": as_worker(base)}, identity, config
            )

    def test_release_image_builds_and_verifies_the_runtime_static_manifest(self) -> None:
        dockerfile = (ROOT / "Dockerfile").read_text()
        dockerignore = (ROOT / ".dockerignore").read_text().splitlines()
        collectstatic_settings = (ROOT / "website/settings/collectstatic.py").read_text()
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        manifest_gate = workflow.split(
            "- name: Verify the built runtime static manifest", maxsplit=1
        )[1].split("- name: Smoke-test liveness without publishing", maxsplit=1)[0]

        self.assertIn("DJANGO_SETTINGS_MODULE=website.settings.collectstatic", dockerfile)
        self.assertNotIn(
            "DJANGO_SETTINGS_MODULE=website.settings.test "
            "uv run --no-sync python manage.py collectstatic",
            dockerfile,
        )
        self.assertIn("python -m scripts.verify_static_manifest", manifest_gate)
        self.assertIn("website.settings.collectstatic", manifest_gate)
        self.assertNotIn("website.settings.test", manifest_gate)
        self.assertIn("--incompatible-storage-fixture", manifest_gate)
        self.assertIn(
            "Static manifest verification failed: staticfiles storage does not use the runtime "
            "manifest backend",
            manifest_gate,
        )
        self.assertIn("malformed.json", manifest_gate)
        self.assertIn("missing-entry.json", manifest_gate)
        self.assertIn("target=/app/staticfiles,readonly", manifest_gate)
        self.assertLess(
            workflow.index("- name: Verify the built runtime static manifest"),
            workflow.index("- name: Preserve the one tested image"),
        )
        self.assertIn("from .base import *", collectstatic_settings)
        self.assertNotIn("from .test import *", collectstatic_settings)
        self.assertNotIn("get_test_runtime", collectstatic_settings)
        self.assertIn(".git", dockerignore)
        self.assertNotIn("apt-get", dockerfile)
        self.assertNotIn("apk add", dockerfile)
        self.assertIn(
            "curl --fail --silent --output /dev/null http://127.0.0.1:8000/unified/",
            workflow,
        )

    def test_runtime_image_inputs_are_digest_pinned_and_do_not_ship_uv(self) -> None:
        dockerfile = (ROOT / "Dockerfile").read_text()
        dockerignore = (ROOT / ".dockerignore").read_text().splitlines()
        image_inputs = [line for line in dockerfile.splitlines() if line.startswith("FROM ")]
        self.assertEqual(len(image_inputs), 3)
        for image_input in image_inputs:
            with self.subTest(image=image_input):
                self.assertRegex(image_input, r"@sha256:[0-9a-f]{64}(?: AS \w+)?$")

        runtime_stage = dockerfile.split(" AS runtime", maxsplit=1)[1]
        self.assertNotIn("COPY --from=uv", runtime_stage)
        self.assertNotIn("uv run", runtime_stage)
        self.assertIn("deploy", dockerignore)
        self.assertIn("!deploy/release_identity.py", dockerignore)
        self.assertIn("!deploy/development_target.py", dockerignore)

    def test_serving_entrypoint_never_runs_migrations(self) -> None:
        entrypoint = (ROOT / "entrypoint.sh").read_text()
        dockerfile = (ROOT / "Dockerfile").read_text()

        # Coolify change (sibling intake f06eef16, landed as 5133ed83):
        # the default `web` serving path still never auto-migrates; only the
        # explicit `web-migrate` mode runs the combined preflight/migration
        # command, guarded so plain serving stays migration-free.
        lines = entrypoint.splitlines()
        bootstrap_indexes = [
            index for index, line in enumerate(lines) if "manage.py web_bootstrap" in line
        ]
        self.assertEqual(len(bootstrap_indexes), 1)
        self.assertIn('if [ "${1:-web}" = web-migrate ]; then', entrypoint)
        self.assertLess(
            entrypoint.index("web-migrate)"),
            entrypoint.index("manage.py web_bootstrap"),
        )
        self.assertIn("USER 10001:10001", dockerfile)
        self.assertNotIn("APP_VERSION", dockerfile)
        self.assertNotIn("SOURCE_SHA", dockerfile)
        self.assertNotIn("org.opencontainers.image.", dockerfile)


class FakeWorkerClock:
    def __init__(self) -> None:
        self.current = 0.0
        self.sleep_calls: list[float] = []

    def monotonic(self) -> float:
        return self.current

    def sleep(self, seconds: float) -> None:
        self.sleep_calls.append(seconds)
        self.current += seconds


class FakeWorkerServiceEcs:
    def __init__(
        self,
        clock: FakeWorkerClock,
        service: dict[str, object],
        *,
        complete_at: float | None = None,
    ) -> None:
        self.clock = clock
        self.service = service
        self.complete_at = complete_at
        self.describe_calls = 0

    def describe_services(self, **kwargs):  # type: ignore[no-untyped-def]
        del kwargs
        self.describe_calls += 1
        service = json.loads(json.dumps(self.service))
        if self.complete_at is not None and self.clock.current >= self.complete_at:
            deployments = self.service["deployments"]
            assert isinstance(deployments, list)
            first_deployment = deployments[0]
            assert isinstance(first_deployment, dict)
            service.update({"desiredCount": 1, "runningCount": 1, "pendingCount": 0})
            service["deployments"] = [
                {
                    "status": "PRIMARY",
                    "id": first_deployment["id"],
                    **(
                        {"taskDefinition": service["taskDefinition"]}
                        if "taskDefinition" in service
                        else {}
                    ),
                    "desiredCount": 1,
                    "runningCount": 1,
                    "pendingCount": 0,
                    "failedTasks": 0,
                    "rolloutState": "COMPLETED",
                }
            ]
        return {"failures": [], "services": [service]}


class FakeServiceSequenceEcs:
    def __init__(
        self,
        services: list[dict[str, object]],
        *,
        update_response: dict[str, object] | None = None,
        clock: FakeWorkerClock | None = None,
        update_delay: float = 0,
        describe_delays: list[float] | None = None,
    ) -> None:
        self.services = services
        self.update_response = update_response
        self.describe_calls = 0
        self.update_calls = 0
        self.clock = clock
        self.update_delay = update_delay
        self.describe_delays = describe_delays or []

    def describe_services(self, **kwargs):  # type: ignore[no-untyped-def]
        del kwargs
        call_index = self.describe_calls
        index = min(call_index, len(self.services) - 1)
        self.describe_calls += 1
        if self.clock is not None and call_index < len(self.describe_delays):
            self.clock.current += self.describe_delays[call_index]
        return {"failures": [], "services": [json.loads(json.dumps(self.services[index]))]}

    def update_service(self, **kwargs):  # type: ignore[no-untyped-def]
        del kwargs
        self.update_calls += 1
        if self.clock is not None:
            self.clock.current += self.update_delay
        return json.loads(json.dumps(self.update_response))


class CaptureServiceEcs:
    def __init__(
        self,
        service: dict[str, object] | None,
        task_definition: dict[str, object] | None = None,
        *,
        describe_error: Exception | None = None,
        failures: list[dict[str, object]] | None = None,
    ) -> None:
        self.service = service
        self.task_definition = task_definition
        self.describe_error = describe_error
        self.failures = failures or []

    def describe_services(self, **kwargs):  # type: ignore[no-untyped-def]
        del kwargs
        if self.describe_error is not None:
            raise self.describe_error
        services = [] if self.service is None else [json.loads(json.dumps(self.service))]
        return {"failures": json.loads(json.dumps(self.failures)), "services": services}

    def describe_task_definition(self, **kwargs):  # type: ignore[no-untyped-def]
        del kwargs
        if self.task_definition is None:
            return {"taskDefinition": None, "tags": []}
        return {
            "taskDefinition": json.loads(json.dumps(self.task_definition)),
            "tags": [],
        }


class CaptureServiceContractTests(SimpleTestCase):
    WEB_TASK = "arn:aws:ecs:eu-west-1:817685572750:task-definition/web:1"
    WORKER_TASK = "arn:aws:ecs:eu-west-1:817685572750:task-definition/worker:1"
    SOURCE_SHA = "a" * 40
    DIGEST = f"sha256:{'b' * 64}"
    REPOSITORY = SELECTED_TARGET.ecr_repository_uri

    @classmethod
    def gateway(cls, ecs: CaptureServiceEcs) -> AwsReleaseGateway:
        gateway = AwsReleaseGateway.__new__(AwsReleaseGateway)
        gateway.config = AwsReleaseConfig(
            region="eu-west-1",
            cluster_arn="arn:aws:ecs:eu-west-1:817685572750:cluster/website",
            web_target_group_arn=(
                "arn:aws:elasticloadbalancing:eu-west-1:817685572750:targetgroup/web/abc"
            ),
            service_names={"web": "web", "worker": "worker"},
            task_families={"web": "web", "worker": "worker", "migration": "migration"},
            container_names={"web": "web", "worker": "worker", "migration": "migration"},
            task_role_arn="arn:aws:iam::817685572750:role/task",
            execution_role_arn="arn:aws:iam::817685572750:role/execution",
            subnet_ids=["subnet-1"],
            security_group_ids=["sg-1"],
            assign_public_ip=True,
            base_url=SELECTED_TARGET.origin,
            screenshot_directory=Path(".tmp/deployed-smoke"),
            timeout_seconds=MAX_STAGE_TIMEOUT_SECONDS,
            web_stabilization_timeout_seconds=WEB_STABILIZATION_TIMEOUT_SECONDS,
            worker_stabilization_timeout_seconds=WORKER_STABILIZATION_TIMEOUT_SECONDS,
            poll_seconds=10,
        )
        gateway.ecs = ecs
        return gateway

    @classmethod
    def service(cls, workload: str = "web", **overrides: object) -> dict[str, object]:
        task_definition = overrides.pop(
            "taskDefinition",
            cls.WORKER_TASK if workload == "worker" else cls.WEB_TASK,
        )
        deployment = {
            "status": "PRIMARY",
            "id": "ecs-svc/web-1",
            "taskDefinition": task_definition,
            "desiredCount": 1,
            "runningCount": 1,
            "pendingCount": 0,
            "failedTasks": 0,
            "rolloutState": "COMPLETED",
        }
        service = {
            "serviceName": workload,
            "taskDefinition": task_definition,
            "desiredCount": 1,
            "runningCount": 1,
            "pendingCount": 0,
            "deployments": [deployment],
        }
        service.update(overrides)
        return service

    @classmethod
    def task_definition(cls, workload: str = "web", **overrides: object) -> dict[str, object]:
        container: dict[str, object] = {
            "name": workload,
            "image": f"{cls.REPOSITORY}@{cls.DIGEST}",
            "environment": [
                {"name": "VERSION", "value": "20260809-143205-aaaaaaa"},
                {"name": "SOURCE_SHA", "value": cls.SOURCE_SHA},
                {"name": "IMAGE_DIGEST", "value": cls.DIGEST},
            ],
        }
        container.update(overrides)
        return {"containerDefinitions": [container]}

    @classmethod
    def primary(cls, workload: str = "web") -> dict[str, object]:
        service = cls.service(workload)
        deployments = cast(list[dict[str, object]], service["deployments"])
        return deployments[0]

    def assert_reason(
        self,
        reason_code: str,
        *,
        service: dict[str, object] | None = None,
        task_definition: dict[str, object] | None = None,
        describe_error: Exception | None = None,
        failures: list[dict[str, object]] | None = None,
        workload: str = "web",
    ) -> None:
        gateway = self.gateway(
            CaptureServiceEcs(
                service or self.service(workload),
                task_definition or self.task_definition(workload),
                describe_error=describe_error,
                failures=failures,
            )
        )
        with self.assertRaises(CaptureContractError) as caught:
            gateway.capture_service(workload)
        error = caught.exception
        self.assertEqual(error.reason_schema_version, CAPTURE_REASON_SCHEMA_VERSION)
        self.assertEqual(error.reason_code, reason_code)
        self.assertEqual(error.workload, workload)
        self.assertNotIn("sentinel-provider", str(error))
        self.assertNotIn("sentinel-provider", repr(error))
        self.assertIsNone(error.__cause__)

    def test_capture_reason_schema_rejects_unknown_values(self) -> None:
        self.assertEqual(
            CAPTURE_REASON_CODES,
            {
                "service_lookup",
                "service_identity",
                "service_projection",
                "primary_cardinality",
                "primary_projection",
                "primary_identity",
                "target_mismatch",
                "primary_rollout_state",
                "primary_failed_tasks",
                "service_running_mismatch",
                "service_pending_nonzero",
                "primary_running_mismatch",
                "primary_pending_nonzero",
                "release_identity",
                "internal",
            },
        )
        with self.assertRaises(ValueError):
            CaptureContractError(
                "safe",
                workload="admin",  # type: ignore[arg-type]
                reason_code="internal",
            )
        with self.assertRaises(ValueError):
            CaptureContractError(
                "safe",
                workload="web",
                reason_code="unknown",  # type: ignore[arg-type]
            )

    def test_capture_reasons_cover_every_contract_branch_and_redact_details(self) -> None:
        self.assert_reason(
            "service_lookup",
            service=None,
            failures=[{"arn": "sentinel-provider-identifier"}],
        )
        self.assert_reason("service_identity", service=self.service(serviceName="other"))
        self.assert_reason("service_projection", service=self.service(taskDefinition=None))
        self.assert_reason("primary_cardinality", service=self.service(deployments=[]))
        self.assert_reason(
            "primary_projection",
            service=self.service(deployments=[{"status": "PRIMARY"}]),
        )
        self.assert_reason(
            "primary_identity",
            service=self.service(deployments=[self.primary() | {"id": None}]),
        )
        self.assert_reason(
            "target_mismatch",
            service=self.service(
                deployments=[self.primary() | {"taskDefinition": self.WORKER_TASK}]
            ),
        )
        self.assert_reason(
            "primary_rollout_state",
            service=self.service(deployments=[self.primary() | {"rolloutState": "IN_PROGRESS"}]),
        )
        self.assert_reason(
            "primary_failed_tasks",
            service=self.service(deployments=[self.primary() | {"failedTasks": 1}]),
        )
        self.assert_reason("service_running_mismatch", service=self.service(runningCount=0))
        self.assert_reason("service_pending_nonzero", service=self.service(pendingCount=1))
        self.assert_reason(
            "primary_running_mismatch",
            service=self.service(deployments=[self.primary() | {"runningCount": 0}]),
        )
        self.assert_reason(
            "primary_pending_nonzero",
            service=self.service(deployments=[self.primary() | {"pendingCount": 1}]),
        )
        self.assert_reason(
            "release_identity",
            task_definition=self.task_definition(
                environment=[{"name": "SOURCE_SHA", "value": "sentinel-provider-payload"}]
            ),
        )
        self.assert_reason(
            "internal",
            describe_error=RuntimeError("sentinel-provider-payload"),
        )

    def test_capture_reasons_cover_every_contract_branch_for_worker(self) -> None:
        primary = self.primary("worker")
        self.assert_reason(
            "service_lookup",
            service=None,
            failures=[{"arn": "sentinel-provider-identifier"}],
            workload="worker",
        )
        self.assert_reason(
            "service_identity",
            service=self.service("worker", serviceName="other"),
            workload="worker",
        )
        self.assert_reason(
            "service_projection",
            service=self.service("worker", taskDefinition=None),
            workload="worker",
        )
        self.assert_reason(
            "primary_cardinality",
            service=self.service("worker", deployments=[]),
            workload="worker",
        )
        self.assert_reason(
            "primary_projection",
            service=self.service("worker", deployments=[{"status": "PRIMARY"}]),
            workload="worker",
        )
        self.assert_reason(
            "primary_identity",
            service=self.service("worker", deployments=[primary | {"id": None}]),
            workload="worker",
        )
        self.assert_reason(
            "target_mismatch",
            service=self.service(
                "worker",
                deployments=[primary | {"taskDefinition": self.WEB_TASK}],
            ),
            workload="worker",
        )
        self.assert_reason(
            "primary_rollout_state",
            service=self.service(
                "worker",
                deployments=[primary | {"rolloutState": "IN_PROGRESS"}],
            ),
            workload="worker",
        )
        self.assert_reason(
            "primary_failed_tasks",
            service=self.service("worker", deployments=[primary | {"failedTasks": 1}]),
            workload="worker",
        )
        self.assert_reason(
            "service_running_mismatch",
            service=self.service("worker", runningCount=0),
            workload="worker",
        )
        self.assert_reason(
            "service_pending_nonzero",
            service=self.service("worker", pendingCount=1),
            workload="worker",
        )
        self.assert_reason(
            "primary_running_mismatch",
            service=self.service("worker", deployments=[primary | {"runningCount": 0}]),
            workload="worker",
        )
        self.assert_reason(
            "primary_pending_nonzero",
            service=self.service("worker", deployments=[primary | {"pendingCount": 1}]),
            workload="worker",
        )
        self.assert_reason(
            "release_identity",
            task_definition=self.task_definition(
                "worker",
                environment=[{"name": "SOURCE_SHA", "value": "sentinel-provider-payload"}],
            ),
            workload="worker",
        )
        self.assert_reason(
            "internal",
            describe_error=RuntimeError("sentinel-provider-payload"),
            workload="worker",
        )

    def test_capture_precedence_is_deterministic_and_applies_to_both_workloads(self) -> None:
        service = self.service(
            runningCount=0,
            pendingCount=1,
            deployments=[
                self.primary()
                | {"runningCount": 0, "pendingCount": 1, "failedTasks": 1, "rolloutState": "FAILED"}
            ],
        )
        self.assert_reason("primary_rollout_state", service=service)
        worker_primary = self.primary() | {"taskDefinition": self.WORKER_TASK}
        self.assert_reason(
            "service_running_mismatch",
            service=self.service(
                serviceName="worker",
                taskDefinition=self.WORKER_TASK,
                runningCount=0,
                pendingCount=1,
                deployments=[worker_primary],
            ),
            workload="worker",
        )
        self.assert_reason(
            "primary_running_mismatch",
            service=self.service(
                "worker",
                deployments=[self.primary("worker") | {"runningCount": 0, "pendingCount": 1}],
            ),
            workload="worker",
        )

    def test_capture_current_and_recovery_persist_only_redacted_failure_projection(self) -> None:
        Path(".tmp").mkdir(exist_ok=True)
        for capture in ("current", "recovery"):
            with (
                self.subTest(capture=capture),
                tempfile.TemporaryDirectory(dir=".tmp") as directory,
            ):
                directory_path = Path(directory)
                evidence_path = directory_path / "capture-evidence.json"
                gateway = self.gateway(
                    CaptureServiceEcs(
                        self.service(runningCount=0),
                        self.task_definition(),
                        describe_error=RuntimeError("sentinel-provider-payload"),
                    )
                )
                with self.assertRaises(CaptureContractError):
                    if capture == "current":
                        capture_current_service_pair(
                            gateway,
                            self.REPOSITORY,
                            directory_path / "active-service-pair.json",
                            expected_web_count=1,
                            expected_worker_count=1,
                            evidence_path=evidence_path,
                        )
                    else:
                        capture_recovery_context(
                            gateway,
                            self.REPOSITORY,
                            directory_path / "recovery-context.json",
                            None,
                            evidence_path=evidence_path,
                        )
                payload = json.loads(evidence_path.read_text())
                self.assertEqual(
                    payload["stages"][-1]["proof"],
                    {
                        "reason_code": "internal",
                        "reason_schema_version": CAPTURE_REASON_SCHEMA_VERSION,
                        "workload": "web",
                    },
                )
                self.assertNotIn("sentinel-provider-payload", evidence_path.read_text())


class WorkerStabilizationContractTests(SimpleTestCase):
    WEB_A = "arn:aws:ecs:eu-west-1:817685572750:task-definition/web:1"
    WEB_B = "arn:aws:ecs:eu-west-1:817685572750:task-definition/web:2"
    WEB_C = "arn:aws:ecs:eu-west-1:817685572750:task-definition/web:3"
    WORKER_A = "arn:aws:ecs:eu-west-1:817685572750:task-definition/worker:1"
    WORKER_B = "arn:aws:ecs:eu-west-1:817685572750:task-definition/worker:2"

    @staticmethod
    def in_progress_service() -> dict[str, object]:
        return {
            "serviceName": "worker",
            "taskDefinition": WorkerStabilizationContractTests.WORKER_B,
            "desiredCount": 1,
            "runningCount": 1,
            "pendingCount": 0,
            "deployments": [
                {
                    "status": "PRIMARY",
                    "id": "ecs-svc/worker-b",
                    "taskDefinition": WorkerStabilizationContractTests.WORKER_B,
                    "desiredCount": 1,
                    "runningCount": 1,
                    "pendingCount": 0,
                    "failedTasks": 0,
                    "rolloutState": "IN_PROGRESS",
                }
            ],
        }

    def gateway(
        self,
        ecs: FakeWorkerServiceEcs | FakeServiceSequenceEcs,
    ) -> AwsReleaseGateway:
        gateway = AwsReleaseGateway.__new__(AwsReleaseGateway)
        gateway.config = AwsReleaseConfig(
            region="eu-west-1",
            cluster_arn="arn:aws:ecs:eu-west-1:817685572750:cluster/website",
            web_target_group_arn=(
                "arn:aws:elasticloadbalancing:eu-west-1:817685572750:targetgroup/web/abc"
            ),
            service_names={"web": "web", "worker": "worker"},
            task_families={"web": "web", "worker": "worker", "migration": "migration"},
            container_names={"web": "web", "worker": "worker", "migration": "migration"},
            task_role_arn="arn:aws:iam::817685572750:role/task",
            execution_role_arn="arn:aws:iam::817685572750:role/execution",
            subnet_ids=["subnet-1"],
            security_group_ids=["sg-1"],
            assign_public_ip=True,
            base_url=SELECTED_TARGET.origin,
            screenshot_directory=Path(".tmp/deployed-smoke"),
            timeout_seconds=MAX_STAGE_TIMEOUT_SECONDS,
            web_stabilization_timeout_seconds=WEB_STABILIZATION_TIMEOUT_SECONDS,
            worker_stabilization_timeout_seconds=WORKER_STABILIZATION_TIMEOUT_SECONDS,
            poll_seconds=10,
        )
        gateway.ecs = ecs
        return gateway

    def wait(self, gateway: AwsReleaseGateway, clock: FakeWorkerClock) -> None:
        receipt = ServiceUpdateReceipt(
            "worker",
            "worker",
            ServiceTarget(self.WORKER_B, 1),
            "ecs-svc/worker-b",
            (
                ServicePredecessor(
                    ServiceTarget(self.WORKER_A, 1),
                    "ecs-svc/worker-a",
                    "terminal",
                ),
            ),
        )
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
        ):
            gateway.wait_service_stable(
                receipt,
                worker_singleton=True,
                timeout_seconds=WORKER_STABILIZATION_TIMEOUT_SECONDS,
            )

    def test_slow_singleton_completes_after_180_seconds_inside_worker_budget(self) -> None:
        clock = FakeWorkerClock()
        ecs = FakeWorkerServiceEcs(clock, self.in_progress_service(), complete_at=190)

        self.wait(self.gateway(ecs), clock)

        self.assertEqual(clock.current, 190)
        self.assertGreater(clock.current, MAX_STAGE_TIMEOUT_SECONDS)
        self.assertEqual(ecs.describe_calls, 20)

    def test_singleton_in_progress_through_worker_max_times_out_exactly(self) -> None:
        clock = FakeWorkerClock()
        ecs = FakeWorkerServiceEcs(clock, self.in_progress_service())
        with self.assertRaisesMessage(ReleaseContractError, "deadline expired"):
            self.wait(self.gateway(ecs), clock)

        self.assertEqual(clock.current, WORKER_STABILIZATION_TIMEOUT_SECONDS)
        self.assertEqual(ecs.describe_calls, 43)

    def wait_web(self, gateway: AwsReleaseGateway, clock: FakeWorkerClock) -> None:
        receipt = ServiceUpdateReceipt(
            "web",
            "web",
            ServiceTarget(self.WEB_B, 1),
            "ecs-svc/web-b",
            (
                ServicePredecessor(
                    ServiceTarget(self.WEB_A, 1),
                    "ecs-svc/web-a",
                    "terminal",
                ),
            ),
        )
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
        ):
            gateway.wait_service_stable(
                receipt,
                timeout_seconds=WEB_STABILIZATION_TIMEOUT_SECONDS,
            )

    @classmethod
    def web_in_progress_service(cls) -> dict[str, object]:
        service = cls.in_progress_service()
        service["serviceName"] = "web"
        service["taskDefinition"] = cls.WEB_B
        deployments = service["deployments"]
        assert isinstance(deployments, list)
        deployments[0]["id"] = "ecs-svc/web-b"
        deployments[0]["taskDefinition"] = cls.WEB_B
        return service

    def test_web_completion_on_inclusive_final_observation_succeeds_without_later_poll(
        self,
    ) -> None:
        clock = FakeWorkerClock()
        terminal = self.web_in_progress_service()
        terminal.update({"desiredCount": 1, "runningCount": 1, "pendingCount": 0})
        deployments = terminal["deployments"]
        assert isinstance(deployments, list)
        deployments[0].update(
            {
                "desiredCount": 1,
                "runningCount": 1,
                "pendingCount": 0,
                "failedTasks": 0,
                "rolloutState": "COMPLETED",
            }
        )
        ecs = FakeServiceSequenceEcs(
            [terminal],
            clock=clock,
            describe_delays=[WEB_STABILIZATION_TIMEOUT_SECONDS],
        )

        self.wait_web(self.gateway(ecs), clock)

        self.assertEqual(clock.current, WEB_STABILIZATION_TIMEOUT_SECONDS)
        self.assertEqual(ecs.describe_calls, 1)
        self.assertEqual(clock.sleep_calls, [])

    def test_web_in_progress_on_final_observation_fails_without_another_poll(self) -> None:
        clock = FakeWorkerClock()
        ecs = FakeWorkerServiceEcs(clock, self.web_in_progress_service())

        with self.assertRaisesMessage(ReleaseContractError, "deadline expired"):
            self.wait_web(self.gateway(ecs), clock)

        self.assertEqual(clock.current, WEB_STABILIZATION_TIMEOUT_SECONDS)
        self.assertEqual(ecs.describe_calls, 25)
        self.assertEqual(len(clock.sleep_calls), 24)

    def test_known_bad_web_states_fail_immediately(self) -> None:
        base = self.web_in_progress_service()
        primary = base["deployments"]
        assert isinstance(primary, list)
        cases = {
            "missing primary": base | {"deployments": []},
            "duplicate primary": base | {"deployments": primary * 2},
            "failed rollout": base | {"deployments": [primary[0] | {"rolloutState": "FAILED"}]},
            "crashing task": base | {"deployments": [primary[0] | {"failedTasks": 1}]},
            "wrong service task definition": base | {"taskDefinition": self.WEB_C},
            "mixed primary task definition": base
            | {"deployments": [primary[0] | {"taskDefinition": self.WEB_A}]},
            "wrong desired count": base | {"desiredCount": 2},
            "completed with inexact counts": base
            | {"deployments": [primary[0] | {"rolloutState": "COMPLETED", "runningCount": 0}]},
        }
        for name, service in cases.items():
            clock = FakeWorkerClock()
            ecs = FakeWorkerServiceEcs(clock, service)
            with self.subTest(name=name), self.assertRaises(ReleaseContractError):
                self.wait_web(self.gateway(ecs), clock)
            self.assertEqual(clock.current, 0)
            self.assertEqual(ecs.describe_calls, 1)

    def test_missing_or_malformed_required_web_counts_fail_immediately(self) -> None:
        invalid_values = {
            "missing": None,
            "boolean": True,
            "string": "1",
            "negative": -1,
        }
        for location in ("service", "primary"):
            for field in ("desiredCount", "runningCount", "pendingCount"):
                for invalid_name, invalid_value in invalid_values.items():
                    service = json.loads(json.dumps(self.web_in_progress_service()))
                    document = service
                    if location == "primary":
                        deployments = service["deployments"]
                        assert isinstance(deployments, list)
                        document = deployments[0]
                    assert isinstance(document, dict)
                    if invalid_name == "missing":
                        document.pop(field)
                    else:
                        document[field] = invalid_value
                    clock = FakeWorkerClock()
                    ecs = FakeWorkerServiceEcs(clock, service)
                    with (
                        self.subTest(location=location, field=field, invalid=invalid_name),
                        self.assertRaisesMessage(ReleaseContractError, field),
                    ):
                        self.wait_web(self.gateway(ecs), clock)
                    self.assertEqual(clock.current, 0)
                    self.assertEqual(ecs.describe_calls, 1)

    def test_malformed_optional_failed_task_count_fails_immediately(self) -> None:
        for invalid in (True, "1", -1):
            service = json.loads(json.dumps(self.web_in_progress_service()))
            deployments = service["deployments"]
            assert isinstance(deployments, list)
            deployments[0]["failedTasks"] = invalid
            clock = FakeWorkerClock()
            ecs = FakeWorkerServiceEcs(clock, service)
            with (
                self.subTest(invalid=invalid),
                self.assertRaisesMessage(ReleaseContractError, "failedTasks"),
            ):
                self.wait_web(self.gateway(ecs), clock)
            self.assertEqual(clock.current, 0)
            self.assertEqual(ecs.describe_calls, 1)

    def test_known_bad_worker_states_fail_immediately(self) -> None:
        base = self.in_progress_service()
        primary = base["deployments"]
        assert isinstance(primary, list)
        cases = {
            "missing primary": base | {"deployments": []},
            "duplicate primary": base | {"deployments": primary * 2},
            "failed primary": base | {"deployments": [primary[0] | {"rolloutState": "FAILED"}]},
            "singleton breach": base | {"runningCount": 1, "pendingCount": 1},
        }
        for name, service in cases.items():
            clock = FakeWorkerClock()
            ecs = FakeWorkerServiceEcs(clock, service)
            with self.subTest(name=name), self.assertRaises(ReleaseContractError):
                self.wait(self.gateway(ecs), clock)
            self.assertEqual(clock.current, 0)
            self.assertEqual(ecs.describe_calls, 1)

    def test_worker_override_is_bounded_and_restricted_to_singleton_waits(self) -> None:
        clock = FakeWorkerClock()
        gateway = self.gateway(FakeWorkerServiceEcs(clock, self.in_progress_service()))
        cases = (
            ("web", True, 420),
            ("worker", False, 420),
            ("worker", True, 421),
            ("worker", True, 0),
        )
        for workload, singleton, timeout in cases:
            target_arn = self.WORKER_B if workload == "worker" else self.WEB_B
            prior_arn = self.WORKER_A if workload == "worker" else self.WEB_A
            receipt = ServiceUpdateReceipt(
                workload,
                workload,
                ServiceTarget(target_arn, 1),
                f"ecs-svc/{workload}-b",
                (
                    ServicePredecessor(
                        ServiceTarget(prior_arn, 1),
                        f"ecs-svc/{workload}-a",
                        "terminal",
                    ),
                ),
            )
            with (
                self.subTest(
                    workload=workload,
                    singleton=singleton,
                    timeout=timeout,
                ),
                self.assertRaises(ReleaseContractError),
            ):
                gateway.wait_service_stable(
                    receipt,
                    worker_singleton=singleton,
                    timeout_seconds=timeout,
                )


class ServiceReceiptAdoptionContractTests(SimpleTestCase):
    WEB_A = WorkerStabilizationContractTests.WEB_A
    WEB_B = WorkerStabilizationContractTests.WEB_B
    WEB_C = WorkerStabilizationContractTests.WEB_C

    @staticmethod
    def deployment(
        task_definition: str,
        desired_count: int,
        deployment_id: str,
        *,
        status: str = "PRIMARY",
        rollout_state: str = "IN_PROGRESS",
        running_count: int = 0,
        pending_count: int = 1,
        failed_tasks: int = 0,
    ) -> dict[str, object]:
        return {
            "id": deployment_id,
            "status": status,
            "taskDefinition": task_definition,
            "desiredCount": desired_count,
            "runningCount": running_count,
            "pendingCount": pending_count,
            "failedTasks": failed_tasks,
            "rolloutState": rollout_state,
        }

    @classmethod
    def service(
        cls,
        service_target: ServiceTarget,
        primary_target: ServiceTarget,
        primary_id: str,
        *,
        service_name: object = "web",
        service_running: int = 0,
        service_pending: int = 1,
        primary_running: int = 0,
        primary_pending: int = 1,
        rollout_state: str = "IN_PROGRESS",
        failed_tasks: int = 0,
        deployments: list[dict[str, object]] | None = None,
    ) -> dict[str, object]:
        return {
            "serviceName": service_name,
            "taskDefinition": service_target.task_definition_arn,
            "desiredCount": service_target.desired_count,
            "runningCount": service_running,
            "pendingCount": service_pending,
            "deployments": deployments
            if deployments is not None
            else [
                cls.deployment(
                    primary_target.task_definition_arn,
                    primary_target.desired_count,
                    primary_id,
                    rollout_state=rollout_state,
                    running_count=primary_running,
                    pending_count=primary_pending,
                    failed_tasks=failed_tasks,
                )
            ],
        }

    @classmethod
    def receipt(
        cls,
        *,
        target: ServiceTarget | None = None,
        target_id: str = "ecs-svc/web-b",
        predecessor: ServicePredecessor | None = None,
        attempted: ServicePredecessor | None = None,
    ) -> ServiceUpdateReceipt:
        target = target or ServiceTarget(cls.WEB_B, 1)
        predecessor = predecessor or ServicePredecessor(
            ServiceTarget(cls.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        predecessors = (predecessor,) + ((attempted,) if attempted is not None else ())
        return ServiceUpdateReceipt("web", "web", target, target_id, predecessors)

    @staticmethod
    def gateway(ecs: FakeServiceSequenceEcs, *, poll_seconds: int = 10) -> AwsReleaseGateway:
        gateway = AwsReleaseGateway.__new__(AwsReleaseGateway)
        gateway.config = AwsReleaseConfig(
            region="eu-west-1",
            cluster_arn="arn:aws:ecs:eu-west-1:817685572750:cluster/website",
            web_target_group_arn=(
                "arn:aws:elasticloadbalancing:eu-west-1:817685572750:targetgroup/web/abc"
            ),
            service_names={"web": "web", "worker": "worker"},
            task_families={"web": "web", "worker": "worker", "migration": "migration"},
            container_names={"web": "web", "worker": "worker", "migration": "migration"},
            task_role_arn="arn:aws:iam::817685572750:role/task",
            execution_role_arn="arn:aws:iam::817685572750:role/execution",
            subnet_ids=["subnet-1"],
            security_group_ids=["sg-1"],
            assign_public_ip=True,
            base_url=SELECTED_TARGET.origin,
            screenshot_directory=Path(".tmp/deployed-smoke"),
            poll_seconds=poll_seconds,
        )
        gateway.ecs = ecs
        return gateway

    def draining_rejection_cases(
        self,
        candidate: dict[str, object],
        predecessor: dict[str, object],
        *,
        include_missing_id: bool = True,
    ) -> dict[str, list[dict[str, object]]]:
        candidate_id = candidate["id"]
        idless = predecessor.copy()
        idless.pop("id")
        cases = {
            "candidate": [candidate | {"status": "DRAINING"}, predecessor],
            "candidate ID reused": [candidate, predecessor | {"id": candidate_id}],
            "unknown ID": [candidate, predecessor | {"id": "ecs-svc/unknown"}],
            "cross-paired task definition": [
                candidate,
                predecessor | {"taskDefinition": self.WEB_B},
            ],
            "alien task definition": [
                candidate,
                predecessor | {"taskDefinition": self.WEB_C},
            ],
            "nonzero desired": [candidate, predecessor | {"desiredCount": 1}],
            "nonzero running": [candidate, predecessor | {"runningCount": 1}],
            "nonzero pending": [candidate, predecessor | {"pendingCount": 1}],
            "failed task": [candidate, predecessor | {"failedTasks": 1}],
            "failed rollout": [candidate, predecessor | {"rolloutState": "FAILED"}],
            "duplicate projection": [candidate, predecessor, predecessor.copy()],
        }
        if include_missing_id:
            cases["missing ID"] = [candidate, idless]
        return cases

    def verify_terminal_web_service(
        self,
        web_service: dict[str, object],
        web_predecessors: tuple[ServicePredecessor, ...],
        *,
        worker_deployments: list[dict[str, object]] | None = None,
    ) -> None:
        worker_target = ServiceTarget(WorkerStabilizationContractTests.WORKER_B, 1)
        worker_service = self.service(
            worker_target,
            worker_target,
            "ecs-svc/worker-b",
            service_name="worker",
            service_running=1,
            service_pending=0,
            primary_running=1,
            primary_pending=0,
            rollout_state="COMPLETED",
            deployments=worker_deployments,
        )
        snapshots = {
            "web": ServiceSnapshot(
                "web",
                self.WEB_B,
                1,
                1,
                0,
                "a" * 40,
                f"sha256:{'b' * 64}",
                "ecs-svc/web-b",
                "20260809-143205-aaaaaaa",
                2,
            ),
            "worker": ServiceSnapshot(
                "worker",
                worker_target.task_definition_arn,
                1,
                1,
                0,
                "a" * 40,
                f"sha256:{'b' * 64}",
                "ecs-svc/worker-b",
                "20260809-143205-aaaaaaa",
                2,
            ),
        }
        services = {"web": web_service, "worker": worker_service}
        task_definitions = {
            "web": self.WEB_B,
            "worker": worker_target.task_definition_arn,
        }
        gateway = self.gateway(FakeServiceSequenceEcs([]))
        with (
            patch.object(
                gateway,
                "capture_service",
                side_effect=lambda workload: snapshots[workload],
            ),
            patch.object(
                gateway,
                "_service",
                side_effect=lambda workload: services[workload],
            ),
            patch.object(
                gateway,
                "_active_tasks",
                side_effect=lambda workload: [{"taskDefinitionArn": task_definitions[workload]}],
            ),
        ):
            gateway.verify_terminal(
                task_definitions,
                {"web": 1, "worker": 1},
                None,
                {"web": "ecs-svc/web-b", "worker": "ecs-svc/worker-b"},
                {"web": web_predecessors, "worker": ()},
            )

    def test_immutable_receipt_types_and_phase_shape_fail_closed(self) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(ServiceTarget(self.WEB_A, 1), "ecs-svc/web-a", "terminal")
        attempted = ServicePredecessor(target, "ecs-svc/web-attempted", "attempted")
        invalid_receipts: tuple[tuple[Any, Any, Any], ...] = (
            (True, target, (terminal,)),
            ("   ", target, (terminal,)),
            ("web", object(), (terminal,)),
            ("web", target, [terminal]),
            ("web", target, (object(),)),
            ("web", target, ()),
            ("web", target, (attempted,)),
            ("web", target, (terminal, terminal)),
            ("web", target, (terminal, attempted, attempted)),
        )
        for identity, selected_target, predecessors in invalid_receipts:
            with self.subTest(identity=identity, predecessors=predecessors):
                with self.assertRaises(ReleaseContractError):
                    ServiceUpdateReceipt(
                        "web",
                        identity,
                        selected_target,
                        "ecs-svc/web-b",
                        predecessors,
                    )
        with self.assertRaises(ReleaseContractError):
            ServicePredecessor(object(), "ecs-svc/web-a", "terminal")  # type: ignore[arg-type]
        with self.assertRaises(ReleaseContractError):
            ServiceUpdateReceipt(
                "web",
                "web",
                target,
                "ecs-svc/web-b",
                (terminal,),
                "raw-provider-payload",  # type: ignore[arg-type]
            )

    def test_update_response_returns_exact_receipt_and_rejects_invalid_shapes(self) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(ServiceTarget(self.WEB_A, 1), "ecs-svc/web-a", "terminal")
        candidate = self.deployment(self.WEB_B, 1, "ecs-svc/web-b")
        old = self.deployment(
            self.WEB_A,
            1,
            "ecs-svc/web-a",
            status="ACTIVE",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        valid_service = self.service(
            target,
            target,
            "ecs-svc/web-b",
            deployments=[candidate, old],
        )
        ecs = FakeServiceSequenceEcs([valid_service], update_response={"service": valid_service})
        receipt = self.gateway(ecs).update_service("web", target, (terminal,))
        self.assertEqual(receipt.primary_deployment_id, "ecs-svc/web-b")
        self.assertEqual(receipt.target, target)
        self.assertEqual(receipt.binding_reason, "complete_receipt")
        self.assertEqual(ecs.describe_calls, 0)

        invalid_services: dict[str, dict[str, object]] = {
            "wrong service": valid_service | {"serviceName": "other"},
            "boolean service count": valid_service | {"desiredCount": True},
            "no primary": valid_service | {"deployments": [candidate | {"status": "ACTIVE"}, old]},
            "multiple primary": valid_service
            | {"deployments": [candidate, old | {"status": "PRIMARY"}]},
            "empty target id": valid_service | {"deployments": [candidate | {"id": ""}, old]},
            "reused old id": valid_service | {"deployments": [candidate | {"id": "ecs-svc/web-a"}]},
            "third deployment": valid_service
            | {
                "deployments": [
                    candidate,
                    old,
                    self.deployment(
                        self.WEB_C,
                        1,
                        "ecs-svc/web-c",
                        status="ACTIVE",
                    ),
                ]
            },
            "multiple new candidates": valid_service
            | {
                "deployments": [
                    candidate,
                    old,
                    self.deployment(
                        self.WEB_B,
                        1,
                        "ecs-svc/web-b-other",
                        status="ACTIVE",
                    ),
                ]
            },
            "malformed old count": valid_service
            | {"deployments": [candidate, old | {"pendingCount": True}]},
            "target failed": valid_service
            | {"deployments": [candidate | {"rolloutState": "FAILED"}, old]},
            "target failed tasks": valid_service
            | {"deployments": [candidate | {"failedTasks": 1}, old]},
            "target completed inexact": valid_service
            | {"deployments": [candidate | {"rolloutState": "COMPLETED"}, old]},
        }
        for name, service in invalid_services.items():
            candidate_ecs = FakeServiceSequenceEcs([service], update_response={"service": service})
            with self.subTest(name=name), self.assertRaises(ReleaseContractError):
                self.gateway(candidate_ecs).update_service("web", target, (terminal,))

        same_target = terminal.target
        old_completed = self.service(
            same_target,
            same_target,
            terminal.primary_deployment_id,
            service_running=1,
            service_pending=1,
            primary_running=1,
            primary_pending=0,
            rollout_state="COMPLETED",
        )
        same_target_ecs = FakeServiceSequenceEcs(
            [old_completed], update_response={"service": old_completed}
        )
        clock = FakeWorkerClock()
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
            self.assertRaisesMessage(ReleaseContractError, "deadline expired"),
        ):
            self.gateway(same_target_ecs).update_service(
                "web",
                same_target,
                (terminal,),
                deadline=1.0,
            )
        self.assertEqual(same_target_ecs.describe_calls, 2)
        self.assertEqual(clock.sleep_calls, [1])

    def test_update_rejects_unsafe_predecessor_shape_before_side_effect(self) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        service = self.service(target, target, "ecs-svc/web-b")
        for predecessors in ((),):
            ecs = FakeServiceSequenceEcs([service], update_response={"service": service})
            with self.assertRaises(ReleaseContractError):
                self.gateway(ecs).update_service("web", target, predecessors)
            self.assertEqual(ecs.update_calls, 0)

    def test_exact_zero_count_initialization_binds_and_only_terminal_state_succeeds(
        self,
    ) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        candidate = self.deployment(
            self.WEB_B,
            0,
            "ecs-svc/web-b",
            running_count=0,
            pending_count=0,
        )
        old = self.deployment(
            self.WEB_A,
            1,
            "ecs-svc/web-a",
            status="ACTIVE",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        initialization = self.service(
            target,
            ServiceTarget(self.WEB_B, 0),
            "ecs-svc/web-b",
            service_running=1,
            service_pending=0,
            primary_running=0,
            primary_pending=0,
            deployments=[candidate, old],
        )
        terminal_service = self.service(
            target,
            target,
            "ecs-svc/web-b",
            service_running=1,
            service_pending=0,
            primary_running=1,
            primary_pending=0,
            rollout_state="COMPLETED",
        )
        clock = FakeWorkerClock()
        ecs = FakeServiceSequenceEcs(
            [initialization, terminal_service],
            update_response={"service": initialization},
        )
        gateway = self.gateway(ecs)
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
        ):
            deadline = gateway.service_stabilization_deadline(WEB_STABILIZATION_TIMEOUT_SECONDS)
            receipt = gateway.update_service(
                "web",
                target,
                (terminal,),
                deadline=deadline,
                timeout_seconds=WEB_STABILIZATION_TIMEOUT_SECONDS,
            )
            self.assertEqual(receipt.target, target)
            self.assertEqual(receipt.primary_deployment_id, "ecs-svc/web-b")
            self.assertEqual(receipt.binding_reason, "zero_count_initialization")
            self.assertEqual(ecs.describe_calls, 0)
            gateway.wait_service_stable(
                receipt,
                timeout_seconds=WEB_STABILIZATION_TIMEOUT_SECONDS,
                deadline=deadline,
            )
        self.assertEqual(ecs.describe_calls, 2)
        self.assertEqual(clock.sleep_calls, [10])

    def test_partial_acknowledgement_reconciles_immediately_on_the_original_deadline(
        self,
    ) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        old = self.service(
            terminal.target,
            terminal.target,
            terminal.primary_deployment_id,
            service_running=1,
            service_pending=0,
            primary_running=1,
            primary_pending=0,
            rollout_state="COMPLETED",
        )
        crossed = self.service(
            terminal.target,
            target,
            "ecs-svc/web-b",
            service_running=1,
            service_pending=0,
        )
        clock = FakeWorkerClock()
        ecs = FakeServiceSequenceEcs(
            [old, crossed],
            update_response={"service": {"serviceName": "web"}},
        )
        gateway = self.gateway(ecs)
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
        ):
            deadline = 30.0
            receipt = gateway.update_service(
                "web",
                target,
                (terminal,),
                deadline=deadline,
                timeout_seconds=30,
            )
        self.assertEqual(receipt.primary_deployment_id, "ecs-svc/web-b")
        self.assertEqual(receipt.binding_reason, "partial_acknowledgement_reconciled")
        self.assertEqual(ecs.describe_calls, 2)
        self.assertEqual(clock.sleep_calls, [10])
        self.assertEqual(clock.current, 10)

    def test_bound_zero_count_initialization_times_out_without_becoming_success(self) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        initialization = self.service(
            target,
            ServiceTarget(self.WEB_B, 0),
            "ecs-svc/web-b",
            service_running=1,
            service_pending=0,
            primary_running=0,
            primary_pending=0,
        )
        clock = FakeWorkerClock()
        ecs = FakeServiceSequenceEcs(
            [initialization],
            update_response={"service": initialization},
        )
        gateway = self.gateway(ecs)
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
        ):
            receipt = gateway.update_service(
                "web",
                target,
                (terminal,),
                deadline=20.0,
                timeout_seconds=20,
            )
            with self.assertRaisesMessage(ReleaseContractError, "deadline expired"):
                gateway.wait_service_stable(
                    receipt,
                    timeout_seconds=20,
                    deadline=20.0,
                )
        self.assertEqual(clock.current, 20)
        self.assertEqual(ecs.describe_calls, 3)
        self.assertEqual(clock.sleep_calls, [10, 10])

    def test_partial_acknowledgement_expires_on_inclusive_deadline_without_identity(
        self,
    ) -> None:
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        stale = self.service(
            terminal.target,
            terminal.target,
            terminal.primary_deployment_id,
            service_running=1,
            service_pending=0,
            primary_running=1,
            primary_pending=0,
            rollout_state="COMPLETED",
        )
        clock = FakeWorkerClock()
        ecs = FakeServiceSequenceEcs([stale], update_response={})
        gateway = self.gateway(ecs, poll_seconds=17)
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
            self.assertRaisesMessage(ReleaseContractError, "deadline expired") as caught,
        ):
            gateway.update_service(
                "web",
                ServiceTarget(self.WEB_B, 1),
                (terminal,),
                deadline=30.0,
                timeout_seconds=30,
            )
        self.assertEqual(caught.exception.reason_code, "receipt_deadline_expired")
        self.assertEqual(ecs.describe_calls, 3)
        self.assertEqual(clock.sleep_calls, [17, 13])
        self.assertEqual(clock.current, 30)

    def test_zero_count_candidate_without_id_is_never_synthesized_from_the_request(
        self,
    ) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        candidate = self.deployment(
            self.WEB_B,
            0,
            "ecs-svc/web-b",
            running_count=0,
            pending_count=0,
        )
        candidate.pop("id")
        old = self.deployment(
            self.WEB_A,
            1,
            terminal.primary_deployment_id,
            status="ACTIVE",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        service = self.service(
            target,
            ServiceTarget(self.WEB_B, 0),
            "unused",
            service_running=1,
            service_pending=0,
            deployments=[candidate, old],
        )
        clock = FakeWorkerClock()
        ecs = FakeServiceSequenceEcs([service], update_response={"service": service})
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
            self.assertRaisesMessage(ReleaseContractError, "deadline expired"),
        ):
            self.gateway(ecs).update_service(
                "web",
                target,
                (terminal,),
                deadline=1.0,
            )
        self.assertEqual(ecs.describe_calls, 2)
        self.assertEqual(clock.sleep_calls, [1])

    def test_zero_count_candidate_contradictions_fail_on_the_first_response(self) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        old = self.deployment(
            self.WEB_A,
            1,
            "ecs-svc/web-a",
            status="ACTIVE",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        base_candidate = self.deployment(
            self.WEB_B,
            0,
            "ecs-svc/web-b",
            running_count=0,
            pending_count=0,
        )
        cases = {
            "service zero": self.service(
                ServiceTarget(self.WEB_B, 0),
                ServiceTarget(self.WEB_B, 0),
                "ecs-svc/web-b",
                service_running=0,
                service_pending=0,
                primary_running=0,
                primary_pending=0,
                deployments=[base_candidate, old],
            ),
            "candidate running": self.service(
                target,
                ServiceTarget(self.WEB_B, 0),
                "ecs-svc/web-b",
                service_running=1,
                service_pending=0,
                deployments=[base_candidate | {"runningCount": 1}, old],
            ),
            "candidate pending": self.service(
                target,
                ServiceTarget(self.WEB_B, 0),
                "ecs-svc/web-b",
                service_running=1,
                service_pending=0,
                deployments=[base_candidate | {"pendingCount": 1}, old],
            ),
            "candidate failed": self.service(
                target,
                ServiceTarget(self.WEB_B, 0),
                "ecs-svc/web-b",
                service_running=1,
                service_pending=0,
                deployments=[base_candidate | {"failedTasks": 1}, old],
            ),
            "candidate completed": self.service(
                target,
                ServiceTarget(self.WEB_B, 0),
                "ecs-svc/web-b",
                service_running=1,
                service_pending=0,
                deployments=[base_candidate | {"rolloutState": "COMPLETED"}, old],
            ),
        }
        for name, service in cases.items():
            ecs = FakeServiceSequenceEcs([], update_response={"service": service})
            with self.subTest(name=name), self.assertRaises(ReleaseContractError):
                self.gateway(ecs).update_service("web", target, (terminal,))
            self.assertEqual(ecs.describe_calls, 0)

    def test_present_malformed_acknowledgement_counts_fail_without_reconciliation(
        self,
    ) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        valid = self.service(target, target, "ecs-svc/web-b")
        for location, fields in (
            ("service", ("desiredCount", "runningCount", "pendingCount")),
            (
                "candidate",
                ("desiredCount", "runningCount", "pendingCount", "failedTasks"),
            ),
        ):
            for field in fields:
                for malformed in (True, "1", -1):
                    service = json.loads(json.dumps(valid))
                    document = service
                    if location == "candidate":
                        deployments = service["deployments"]
                        assert isinstance(deployments, list)
                        document = deployments[0]
                    assert isinstance(document, dict)
                    document[field] = malformed
                    ecs = FakeServiceSequenceEcs([], update_response={"service": service})
                    with (
                        self.subTest(
                            location=location,
                            field=field,
                            malformed=malformed,
                        ),
                        self.assertRaises(ReleaseContractError),
                    ):
                        self.gateway(ecs).update_service("web", target, (terminal,))
                    self.assertEqual(ecs.describe_calls, 0)

    def test_bootstrap_and_same_target_force_new_accept_only_new_initialization_id(
        self,
    ) -> None:
        for name, predecessor_target, target in (
            (
                "bootstrap",
                ServiceTarget(self.WEB_A, 0),
                ServiceTarget(self.WEB_B, 1),
            ),
            (
                "same-target",
                ServiceTarget(self.WEB_A, 1),
                ServiceTarget(self.WEB_A, 1),
            ),
        ):
            terminal = ServicePredecessor(
                predecessor_target,
                f"ecs-svc/{name}-old",
                "terminal",
            )
            candidate_id = f"ecs-svc/{name}-new"
            candidate = self.deployment(
                target.task_definition_arn,
                0,
                candidate_id,
                running_count=0,
                pending_count=0,
            )
            old = self.deployment(
                predecessor_target.task_definition_arn,
                predecessor_target.desired_count,
                terminal.primary_deployment_id,
                status="ACTIVE",
                rollout_state="COMPLETED",
                running_count=predecessor_target.desired_count,
                pending_count=0,
            )
            initialization = self.service(
                target,
                ServiceTarget(target.task_definition_arn, 0),
                candidate_id,
                service_running=predecessor_target.desired_count,
                service_pending=0,
                primary_running=0,
                primary_pending=0,
                deployments=[candidate, old],
            )
            ecs = FakeServiceSequenceEcs([], update_response={"service": initialization})
            with self.subTest(name=name):
                receipt = self.gateway(ecs).update_service("web", target, (terminal,))
                self.assertEqual(receipt.primary_deployment_id, candidate_id)
                self.assertNotEqual(receipt.primary_deployment_id, terminal.primary_deployment_id)
                self.assertEqual(receipt.binding_reason, "zero_count_initialization")

    def test_restorative_and_worker_initialization_use_the_same_strict_receipt_rules(
        self,
    ) -> None:
        restore = ServiceTarget(self.WEB_A, 1)
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a-old",
            "terminal",
        )
        attempted = ServicePredecessor(
            ServiceTarget(self.WEB_B, 1),
            "ecs-svc/web-b",
            "attempted",
        )
        candidate = self.deployment(
            self.WEB_A,
            0,
            "ecs-svc/web-a-restore",
            running_count=0,
            pending_count=0,
        )
        failed_attempt = self.deployment(
            self.WEB_B,
            1,
            attempted.primary_deployment_id,
            status="ACTIVE",
            rollout_state="FAILED",
            failed_tasks=1,
            running_count=0,
            pending_count=0,
        )
        service = self.service(
            restore,
            ServiceTarget(self.WEB_A, 0),
            "ecs-svc/web-a-restore",
            service_running=0,
            service_pending=1,
            primary_running=0,
            primary_pending=0,
            deployments=[candidate, failed_attempt],
        )
        receipt = self.gateway(
            FakeServiceSequenceEcs([], update_response={"service": service})
        ).update_service("web", restore, (terminal, attempted))
        self.assertEqual(receipt.binding_reason, "zero_count_initialization")

        worker_a = ServiceTarget(WorkerStabilizationContractTests.WORKER_A, 1)
        worker_b = ServiceTarget(WorkerStabilizationContractTests.WORKER_B, 1)
        worker_terminal = ServicePredecessor(worker_a, "ecs-svc/worker-a", "terminal")
        worker_candidate = self.deployment(
            worker_b.task_definition_arn,
            0,
            "ecs-svc/worker-b",
            running_count=1,
            pending_count=0,
        )
        worker_service = self.service(
            worker_b,
            ServiceTarget(worker_b.task_definition_arn, 0),
            "ecs-svc/worker-b",
            service_name="worker",
            service_running=1,
            service_pending=0,
            deployments=[worker_candidate],
        )
        ecs = FakeServiceSequenceEcs([], update_response={"service": worker_service})
        with self.assertRaises(ReleaseContractError):
            self.gateway(ecs).update_service("worker", worker_b, (worker_terminal,))
        self.assertEqual(ecs.describe_calls, 0)

    def test_forward_zero_initialization_allows_bounded_predecessor_retirement(
        self,
    ) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/4046860192810903819",
            "terminal",
        )
        candidate_id = "ecs-svc/3371700095810170170"
        initialization = self.deployment(
            self.WEB_B,
            0,
            candidate_id,
            running_count=0,
            pending_count=0,
        )
        captured_predecessor = self.deployment(
            self.WEB_A,
            1,
            terminal.primary_deployment_id,
            status="ACTIVE",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        acknowledgement = self.service(
            target,
            ServiceTarget(self.WEB_B, 0),
            candidate_id,
            service_running=1,
            service_pending=0,
            deployments=[initialization, captured_predecessor],
        )
        draining_predecessor = captured_predecessor | {
            "desiredCount": 0,
            "runningCount": 1,
        }
        candidate_in_progress = self.deployment(
            self.WEB_B,
            1,
            candidate_id,
            running_count=0,
            pending_count=1,
        )
        draining = self.service(
            target,
            target,
            candidate_id,
            service_running=1,
            service_pending=1,
            deployments=[candidate_in_progress, draining_predecessor],
        )
        retired_predecessor = draining_predecessor | {
            "status": "DRAINING",
            "runningCount": 0,
            "pendingCount": 0,
        }
        candidate_terminal = self.deployment(
            self.WEB_B,
            1,
            candidate_id,
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        completed_with_overlap = self.service(
            target,
            target,
            candidate_id,
            service_running=2,
            service_pending=0,
            deployments=[candidate_terminal, retired_predecessor],
        )
        terminal_service = self.service(
            target,
            target,
            candidate_id,
            service_running=1,
            service_pending=0,
            deployments=[candidate_terminal],
        )
        clock = FakeWorkerClock()
        ecs = FakeServiceSequenceEcs(
            [draining, completed_with_overlap, terminal_service],
            update_response={"service": acknowledgement},
        )
        gateway = self.gateway(ecs)
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
        ):
            receipt = gateway.update_service(
                "web",
                target,
                (terminal,),
                deadline=30.0,
                timeout_seconds=30,
            )
            self.assertEqual(receipt.binding_reason, "zero_count_initialization")
            gateway.wait_service_stable(receipt, deadline=30.0, timeout_seconds=30)
        self.assertEqual(receipt.primary_deployment_id, candidate_id)
        self.assertEqual(ecs.describe_calls, 3)
        self.assertEqual(clock.sleep_calls, [10, 10])

    def test_restorative_same_definition_receipt_allows_old_predecessor_retirement(
        self,
    ) -> None:
        restore = ServiceTarget(self.WEB_A, 1)
        terminal = ServicePredecessor(
            restore,
            "ecs-svc/4046860192810903819",
            "terminal",
        )
        attempted = ServicePredecessor(
            ServiceTarget(self.WEB_B, 1),
            "ecs-svc/3371700095810170170",
            "attempted",
        )
        candidate_id = "ecs-svc/4738995105852396099"
        candidate_acknowledgement = self.deployment(
            self.WEB_A,
            1,
            candidate_id,
            running_count=0,
            pending_count=0,
        )
        draining_old = self.deployment(
            self.WEB_A,
            0,
            terminal.primary_deployment_id,
            status="DRAINING",
            rollout_state="COMPLETED",
            running_count=0,
            pending_count=0,
        )
        attempted_active = self.deployment(
            self.WEB_B,
            1,
            attempted.primary_deployment_id,
            status="ACTIVE",
            running_count=1,
            pending_count=0,
        )
        acknowledgement = self.service(
            restore,
            restore,
            candidate_id,
            service_running=1,
            service_pending=0,
            deployments=[candidate_acknowledgement, attempted_active, draining_old],
        )
        candidate_in_progress = self.deployment(
            self.WEB_A,
            1,
            candidate_id,
            running_count=1,
            pending_count=0,
        )
        attempted_draining = self.deployment(
            self.WEB_B,
            0,
            attempted.primary_deployment_id,
            status="DRAINING",
            running_count=0,
            pending_count=0,
        )
        restoring = self.service(
            restore,
            restore,
            candidate_id,
            service_running=1,
            service_pending=0,
            deployments=[candidate_in_progress, attempted_draining],
        )
        candidate_terminal = self.deployment(
            self.WEB_A,
            1,
            candidate_id,
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        terminal_service = self.service(
            restore,
            restore,
            candidate_id,
            service_running=1,
            service_pending=0,
            deployments=[candidate_terminal],
        )
        clock = FakeWorkerClock()
        ecs = FakeServiceSequenceEcs(
            [restoring, terminal_service],
            update_response={"service": acknowledgement},
        )
        gateway = self.gateway(ecs)
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
        ):
            receipt = gateway.update_service(
                "web",
                restore,
                (terminal, attempted),
                deadline=30.0,
                timeout_seconds=30,
            )
            self.assertEqual(receipt.binding_reason, "complete_receipt")
            gateway.wait_service_stable(receipt, deadline=30.0, timeout_seconds=30)
        self.assertEqual(receipt.primary_deployment_id, candidate_id)
        self.assertNotEqual(receipt.primary_deployment_id, terminal.primary_deployment_id)
        self.assertNotEqual(receipt.primary_deployment_id, attempted.primary_deployment_id)
        self.assertEqual(ecs.describe_calls, 2)
        self.assertEqual(clock.sleep_calls, [10])

    def test_recovery_capture_allows_the_terminal_predecessor_to_retire(self) -> None:
        attempted = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/4046860192810903819",
            "terminal",
        )
        attempted_initialization = self.deployment(
            self.WEB_B,
            0,
            "ecs-svc/3371700095810170170",
            running_count=0,
            pending_count=0,
        )
        draining_terminal = self.deployment(
            self.WEB_A,
            0,
            terminal.primary_deployment_id,
            status="DRAINING",
            rollout_state="COMPLETED",
            running_count=0,
            pending_count=0,
        )
        service = self.service(
            attempted,
            ServiceTarget(self.WEB_B, 0),
            "ecs-svc/3371700095810170170",
            service_running=1,
            service_pending=0,
            deployments=[attempted_initialization, draining_terminal],
        )
        clock = FakeWorkerClock()
        ecs = FakeServiceSequenceEcs([service])
        with patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic):
            captured = self.gateway(ecs).capture_attempted_predecessor(
                "web",
                attempted,
                terminal,
                30.0,
            )
        self.assertEqual(captured.target, attempted)
        self.assertEqual(captured.primary_deployment_id, "ecs-svc/3371700095810170170")
        self.assertEqual(ecs.describe_calls, 1)
        self.assertEqual(clock.sleep_calls, [])

    def test_acknowledgement_rejects_unsafe_draining_deployments(self) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        candidate = self.deployment(
            self.WEB_B,
            0,
            "ecs-svc/web-b",
            running_count=0,
            pending_count=0,
        )
        predecessor = self.deployment(
            self.WEB_A,
            0,
            terminal.primary_deployment_id,
            status="DRAINING",
            rollout_state="COMPLETED",
            running_count=0,
            pending_count=0,
        )
        for name, deployments in self.draining_rejection_cases(
            candidate,
            predecessor,
            include_missing_id=False,
        ).items():
            acknowledgement = self.service(
                target,
                target,
                "ecs-svc/web-b",
                service_running=0,
                service_pending=0,
                deployments=deployments,
            )
            ecs = FakeServiceSequenceEcs(
                [],
                update_response={"service": acknowledgement},
            )
            with self.subTest(name=name), self.assertRaises(ReleaseContractError) as caught:
                self.gateway(ecs).update_service("web", target, (terminal,))
            self.assertEqual(caught.exception.reason_code, "contract_contradiction")
            self.assertEqual(ecs.update_calls, 1)
            self.assertEqual(ecs.describe_calls, 0)

    def test_partial_draining_acknowledgements_require_exact_reconciliation(self) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        candidate = self.deployment(
            self.WEB_B,
            0,
            "ecs-svc/web-b",
            running_count=0,
            pending_count=0,
        )
        predecessor = self.deployment(
            self.WEB_A,
            0,
            terminal.primary_deployment_id,
            status="DRAINING",
            rollout_state="COMPLETED",
            running_count=0,
            pending_count=0,
        )
        known_id_missing_member = predecessor.copy()
        known_id_missing_member.pop("pendingCount")
        idless = predecessor.copy()
        idless.pop("id")
        exact = self.service(
            target,
            target,
            "ecs-svc/web-b",
            service_running=0,
            service_pending=0,
            deployments=[candidate, predecessor],
        )
        for name, projection in (
            ("known ID missing member", known_id_missing_member),
            ("ID-less unambiguous predecessor", idless),
        ):
            acknowledgement = self.service(
                target,
                target,
                "ecs-svc/web-b",
                service_running=0,
                service_pending=0,
                deployments=[candidate, projection],
            )
            clock = FakeWorkerClock()
            ecs = FakeServiceSequenceEcs(
                [exact],
                update_response={"service": acknowledgement},
            )
            with (
                self.subTest(name=name),
                patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            ):
                receipt = self.gateway(ecs).update_service(
                    "web",
                    target,
                    (terminal,),
                    deadline=30.0,
                )
            self.assertEqual(
                receipt.binding_reason,
                "partial_acknowledgement_zero_count_initialization",
            )
            self.assertEqual(receipt.primary_deployment_id, "ecs-svc/web-b")
            self.assertEqual(ecs.describe_calls, 1)
            self.assertEqual(clock.sleep_calls, [])

    def test_idless_ambiguous_draining_projection_reconciles_injectively(self) -> None:
        target = ServiceTarget(self.WEB_A, 1)
        terminal = ServicePredecessor(
            target,
            "ecs-svc/web-a-old",
            "terminal",
        )
        attempted = ServicePredecessor(
            ServiceTarget(self.WEB_B, 1),
            "ecs-svc/web-b",
            "attempted",
        )
        candidate = self.deployment(
            self.WEB_A,
            0,
            "ecs-svc/web-a-restore",
            running_count=0,
            pending_count=0,
        )
        ambiguous_draining = {
            "status": "DRAINING",
            "desiredCount": 0,
            "runningCount": 0,
            "pendingCount": 0,
            "failedTasks": 0,
            "rolloutState": "IN_PROGRESS",
        }
        acknowledgement = self.service(
            target,
            target,
            "ecs-svc/web-a-restore",
            service_running=0,
            service_pending=0,
            deployments=[candidate, ambiguous_draining],
        )
        exact_attempted = self.deployment(
            self.WEB_B,
            0,
            attempted.primary_deployment_id,
            status="DRAINING",
            running_count=0,
            pending_count=0,
        )
        reconciled = self.service(
            target,
            target,
            "ecs-svc/web-a-restore",
            service_running=0,
            service_pending=0,
            deployments=[candidate, exact_attempted],
        )
        clock = FakeWorkerClock()
        ecs = FakeServiceSequenceEcs(
            [reconciled],
            update_response={"service": acknowledgement},
        )
        with patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic):
            receipt = self.gateway(ecs).update_service(
                "web",
                target,
                (terminal, attempted),
                deadline=30.0,
            )
        self.assertEqual(
            receipt.binding_reason,
            "partial_acknowledgement_zero_count_initialization",
        )
        self.assertEqual(receipt.primary_deployment_id, "ecs-svc/web-a-restore")
        self.assertEqual(ecs.describe_calls, 1)
        self.assertEqual(clock.sleep_calls, [])

    def test_reconciliation_cannot_carry_terminal_success_with_predecessor_work(
        self,
    ) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        candidate = self.deployment(
            self.WEB_B,
            1,
            "ecs-svc/web-b",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        predecessor_with_work = self.deployment(
            self.WEB_A,
            0,
            terminal.primary_deployment_id,
            status="ACTIVE",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        crossed_terminal = self.service(
            target,
            target,
            "ecs-svc/web-b",
            service_running=1,
            service_pending=0,
            deployments=[candidate, predecessor_with_work],
        )
        draining_predecessor = predecessor_with_work | {
            "status": "DRAINING",
            "runningCount": 0,
        }
        exact_terminal = self.service(
            target,
            target,
            "ecs-svc/web-b",
            service_running=1,
            service_pending=0,
            deployments=[candidate, draining_predecessor],
        )
        clock = FakeWorkerClock()
        ecs = FakeServiceSequenceEcs(
            [crossed_terminal, crossed_terminal, exact_terminal],
            update_response={"service": {"serviceName": "web"}},
        )
        gateway = self.gateway(ecs)
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
        ):
            receipt = gateway.update_service(
                "web",
                target,
                (terminal,),
                deadline=30.0,
                timeout_seconds=30,
            )
            self.assertFalse(receipt.terminal_observed)
            gateway.wait_service_stable(
                receipt,
                deadline=30.0,
                timeout_seconds=30,
            )
        self.assertEqual(receipt.binding_reason, "partial_acknowledgement_reconciled")
        self.assertEqual(ecs.describe_calls, 3)
        self.assertEqual(clock.sleep_calls, [10])

    def test_reconciled_predecessor_work_at_deadline_cannot_advance(self) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        candidate = self.deployment(
            self.WEB_B,
            1,
            "ecs-svc/web-b",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        predecessor_with_work = self.deployment(
            self.WEB_A,
            0,
            terminal.primary_deployment_id,
            status="ACTIVE",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        crossed_terminal = self.service(
            target,
            target,
            "ecs-svc/web-b",
            service_running=1,
            service_pending=0,
            deployments=[candidate, predecessor_with_work],
        )
        clock = FakeWorkerClock()
        ecs = FakeServiceSequenceEcs(
            [crossed_terminal, crossed_terminal],
            update_response={"service": {"serviceName": "web"}},
            clock=clock,
            describe_delays=[0, 30],
        )
        gateway = self.gateway(ecs)
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
        ):
            receipt = gateway.update_service(
                "web",
                target,
                (terminal,),
                deadline=30.0,
                timeout_seconds=30,
            )
            self.assertFalse(receipt.terminal_observed)
            with self.assertRaises(ReleaseContractError) as caught:
                gateway.wait_service_stable(
                    receipt,
                    deadline=30.0,
                    timeout_seconds=30,
                )
        self.assertEqual(caught.exception.reason_code, "receipt_deadline_expired")
        self.assertEqual(ecs.describe_calls, 2)
        self.assertEqual(clock.sleep_calls, [])

    def test_reconciliation_rejects_unsafe_draining_deployment(self) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        candidate = self.deployment(
            self.WEB_B,
            0,
            "ecs-svc/web-b",
            running_count=0,
            pending_count=0,
        )
        unknown = self.deployment(
            self.WEB_A,
            0,
            "ecs-svc/unknown",
            status="DRAINING",
            rollout_state="COMPLETED",
            running_count=0,
            pending_count=0,
        )
        reconciled = self.service(
            target,
            target,
            "ecs-svc/web-b",
            service_running=0,
            service_pending=0,
            deployments=[candidate, unknown],
        )
        ecs = FakeServiceSequenceEcs(
            [reconciled],
            update_response={"service": {"serviceName": "web"}},
        )
        with self.assertRaises(ReleaseContractError) as caught:
            self.gateway(ecs).update_service("web", target, (terminal,))
        self.assertEqual(caught.exception.reason_code, "contract_contradiction")
        self.assertEqual(ecs.update_calls, 1)
        self.assertEqual(ecs.describe_calls, 1)

    def test_bound_receipt_rejects_unsafe_draining_deployments(self) -> None:
        receipt = self.receipt()
        candidate = self.deployment(
            self.WEB_B,
            1,
            receipt.primary_deployment_id,
            running_count=0,
            pending_count=1,
        )
        predecessor = self.deployment(
            self.WEB_A,
            0,
            receipt.predecessors[0].primary_deployment_id,
            status="DRAINING",
            rollout_state="COMPLETED",
            running_count=0,
            pending_count=0,
        )
        for name, deployments in self.draining_rejection_cases(
            candidate,
            predecessor,
        ).items():
            service = self.service(
                receipt.target,
                receipt.target,
                receipt.primary_deployment_id,
                service_running=0,
                service_pending=1,
                deployments=deployments,
            )
            ecs = FakeServiceSequenceEcs([service])
            clock = FakeWorkerClock()
            with (
                self.subTest(name=name),
                patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
                self.assertRaises(ReleaseContractError) as caught,
            ):
                self.gateway(ecs).wait_service_stable(receipt)
            self.assertEqual(caught.exception.reason_code, "contract_contradiction")
            self.assertEqual(ecs.describe_calls, 1)

    def test_recovery_capture_rejects_unsafe_draining_deployments(self) -> None:
        attempted = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        candidate = self.deployment(
            self.WEB_B,
            0,
            "ecs-svc/web-b",
            running_count=0,
            pending_count=0,
        )
        predecessor = self.deployment(
            self.WEB_A,
            0,
            terminal.primary_deployment_id,
            status="DRAINING",
            rollout_state="COMPLETED",
            running_count=0,
            pending_count=0,
        )
        for name, deployments in self.draining_rejection_cases(
            candidate,
            predecessor,
        ).items():
            service = self.service(
                attempted,
                ServiceTarget(self.WEB_B, 0),
                "ecs-svc/web-b",
                service_running=0,
                service_pending=0,
                deployments=deployments,
            )
            ecs = FakeServiceSequenceEcs([service])
            clock = FakeWorkerClock()
            with (
                self.subTest(name=name),
                patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
                self.assertRaises(ReleaseContractError) as caught,
            ):
                self.gateway(ecs).capture_attempted_predecessor(
                    "web",
                    attempted,
                    terminal,
                    30.0,
                )
            self.assertEqual(caught.exception.reason_code, "contract_contradiction")
            self.assertEqual(ecs.describe_calls, 1)

    def test_completed_candidate_rejects_aggregate_outside_phase_envelope(self) -> None:
        receipt = self.receipt()
        candidate = self.deployment(
            self.WEB_B,
            1,
            receipt.primary_deployment_id,
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        predecessor = self.deployment(
            self.WEB_A,
            0,
            receipt.predecessors[0].primary_deployment_id,
            status="DRAINING",
            rollout_state="COMPLETED",
            running_count=0,
            pending_count=0,
        )
        for name, running, pending in (
            ("below completed candidate", 0, 1),
            ("above captured phase", 3, 0),
        ):
            service = self.service(
                receipt.target,
                receipt.target,
                receipt.primary_deployment_id,
                service_running=running,
                service_pending=pending,
                deployments=[candidate, predecessor],
            )
            ecs = FakeServiceSequenceEcs([service])
            with (
                self.subTest(name=name),
                self.assertRaises(ReleaseContractError) as caught,
            ):
                self.gateway(ecs).wait_service_stable(receipt)
            self.assertEqual(caught.exception.reason_code, "contract_contradiction")
            self.assertEqual(ecs.describe_calls, 1)

    def test_completed_candidate_waits_for_listed_predecessor_work_to_stop(self) -> None:
        receipt = self.receipt()
        candidate = self.deployment(
            self.WEB_B,
            1,
            receipt.primary_deployment_id,
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        predecessor_with_work = self.deployment(
            self.WEB_A,
            0,
            receipt.predecessors[0].primary_deployment_id,
            status="ACTIVE",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        crossed_exact_aggregate = self.service(
            receipt.target,
            receipt.target,
            receipt.primary_deployment_id,
            service_running=1,
            service_pending=0,
            deployments=[candidate, predecessor_with_work],
        )
        predecessor_draining = predecessor_with_work | {
            "status": "DRAINING",
            "runningCount": 0,
        }
        exact = self.service(
            receipt.target,
            receipt.target,
            receipt.primary_deployment_id,
            service_running=1,
            service_pending=0,
            deployments=[candidate, predecessor_draining],
        )
        clock = FakeWorkerClock()
        ecs = FakeServiceSequenceEcs([crossed_exact_aggregate, exact])
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
        ):
            self.gateway(ecs).wait_service_stable(
                receipt,
                timeout_seconds=30,
                deadline=30.0,
            )
        self.assertEqual(ecs.describe_calls, 2)
        self.assertEqual(clock.sleep_calls, [10])

    def test_listed_predecessor_work_at_deadline_times_out_without_extra_read(self) -> None:
        receipt = self.receipt()
        candidate = self.deployment(
            self.WEB_B,
            1,
            receipt.primary_deployment_id,
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        predecessor = self.deployment(
            self.WEB_A,
            0,
            receipt.predecessors[0].primary_deployment_id,
            status="ACTIVE",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        overlap = self.service(
            receipt.target,
            receipt.target,
            receipt.primary_deployment_id,
            service_running=1,
            service_pending=0,
            deployments=[candidate, predecessor],
        )
        clock = FakeWorkerClock()
        ecs = FakeServiceSequenceEcs(
            [overlap],
            clock=clock,
            describe_delays=[30],
        )
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
            self.assertRaises(ReleaseContractError) as caught,
        ):
            self.gateway(ecs).wait_service_stable(
                receipt,
                timeout_seconds=30,
                deadline=30.0,
            )
        self.assertEqual(caught.exception.reason_code, "receipt_deadline_expired")
        self.assertEqual(ecs.describe_calls, 1)
        self.assertEqual(clock.sleep_calls, [])

    def test_terminal_verification_allows_exact_zero_work_draining_predecessor(self) -> None:
        predecessor = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        primary = self.deployment(
            self.WEB_B,
            1,
            "ecs-svc/web-b",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        draining = self.deployment(
            self.WEB_A,
            0,
            predecessor.primary_deployment_id,
            status="DRAINING",
            rollout_state="COMPLETED",
            running_count=0,
            pending_count=0,
        )
        service = self.service(
            ServiceTarget(self.WEB_B, 1),
            ServiceTarget(self.WEB_B, 1),
            "ecs-svc/web-b",
            service_running=1,
            service_pending=0,
            deployments=[primary, draining],
        )

        self.verify_terminal_web_service(service, (predecessor,))

    def test_reconciled_active_zero_work_remnant_carries_through_terminal_verification(
        self,
    ) -> None:
        predecessor = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        target = ServiceTarget(self.WEB_B, 1)
        primary = self.deployment(
            self.WEB_B,
            1,
            "ecs-svc/web-b",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        active = self.deployment(
            self.WEB_A,
            0,
            predecessor.primary_deployment_id,
            status="ACTIVE",
            rollout_state="COMPLETED",
            running_count=0,
            pending_count=0,
        )
        service = self.service(
            target,
            target,
            "ecs-svc/web-b",
            service_running=1,
            service_pending=0,
            deployments=[primary, active],
        )
        clock = FakeWorkerClock()
        gateway = self.gateway(
            FakeServiceSequenceEcs(
                [service],
                update_response={"service": {"serviceName": "web"}},
            )
        )

        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
        ):
            receipt = gateway.update_service(
                "web",
                target,
                (predecessor,),
                deadline=30.0,
                timeout_seconds=30,
            )
            self.assertTrue(receipt.terminal_observed)
            gateway.wait_service_stable(
                receipt,
                timeout_seconds=30,
                deadline=30.0,
            )

        self.assertEqual(gateway.ecs.describe_calls, 1)
        self.assertEqual(clock.sleep_calls, [])
        self.verify_terminal_web_service(service, (predecessor,))

    def test_terminal_verification_allows_recognized_predecessor_to_be_absent(self) -> None:
        predecessor = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        primary = self.deployment(
            self.WEB_B,
            1,
            "ecs-svc/web-b",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        service = self.service(
            ServiceTarget(self.WEB_B, 1),
            ServiceTarget(self.WEB_B, 1),
            "ecs-svc/web-b",
            service_running=1,
            service_pending=0,
            deployments=[primary],
        )

        self.verify_terminal_web_service(service, (predecessor,))

    def test_terminal_verification_rejects_working_or_unknown_extra_deployments(
        self,
    ) -> None:
        predecessor_model = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        primary = self.deployment(
            self.WEB_B,
            1,
            "ecs-svc/web-b",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        recognized_active = self.deployment(
            self.WEB_A,
            0,
            predecessor_model.primary_deployment_id,
            status="ACTIVE",
            rollout_state="COMPLETED",
            running_count=0,
            pending_count=0,
        )
        cases = {
            "recognized ACTIVE with work": [
                primary,
                recognized_active | {"runningCount": 1},
            ],
            "unknown ACTIVE alien task": [
                primary,
                self.deployment(
                    self.WEB_C,
                    0,
                    "ecs-svc/alien",
                    status="ACTIVE",
                    rollout_state="COMPLETED",
                    running_count=0,
                    pending_count=0,
                ),
            ],
            "unknown ACTIVE same predecessor task": [
                primary,
                recognized_active | {"id": "ecs-svc/web-a-other"},
            ],
            "unknown ACTIVE same candidate task": [
                primary,
                self.deployment(
                    self.WEB_B,
                    0,
                    "ecs-svc/web-b-other",
                    status="ACTIVE",
                    rollout_state="COMPLETED",
                    running_count=0,
                    pending_count=0,
                ),
            ],
        }
        for name, deployments in cases.items():
            service = self.service(
                ServiceTarget(self.WEB_B, 1),
                ServiceTarget(self.WEB_B, 1),
                "ecs-svc/web-b",
                service_running=1,
                service_pending=0,
                deployments=deployments,
            )
            with self.subTest(name=name), self.assertRaises(ReleaseContractError) as caught:
                self.verify_terminal_web_service(service, (predecessor_model,))
            self.assertEqual(caught.exception.reason_code, "contract_contradiction")

    def test_terminal_verification_keeps_untouched_worker_allowlist_empty(self) -> None:
        predecessor = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        web_primary = self.deployment(
            self.WEB_B,
            1,
            "ecs-svc/web-b",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        web_service = self.service(
            ServiceTarget(self.WEB_B, 1),
            ServiceTarget(self.WEB_B, 1),
            "ecs-svc/web-b",
            service_running=1,
            service_pending=0,
            deployments=[web_primary],
        )
        worker_primary = self.deployment(
            WorkerStabilizationContractTests.WORKER_B,
            1,
            "ecs-svc/worker-b",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        worker_unknown = self.deployment(
            WorkerStabilizationContractTests.WORKER_A,
            0,
            "ecs-svc/worker-unknown",
            status="ACTIVE",
            rollout_state="COMPLETED",
            running_count=0,
            pending_count=0,
        )

        with self.assertRaises(ReleaseContractError) as caught:
            self.verify_terminal_web_service(
                web_service,
                (predecessor,),
                worker_deployments=[worker_primary, worker_unknown],
            )
        self.assertEqual(caught.exception.reason_code, "contract_contradiction")

    def test_terminal_verification_revalidates_service_target_and_aggregate(self) -> None:
        predecessor = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        primary = self.deployment(
            self.WEB_B,
            1,
            "ecs-svc/web-b",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        base = self.service(
            ServiceTarget(self.WEB_B, 1),
            ServiceTarget(self.WEB_B, 1),
            "ecs-svc/web-b",
            service_running=1,
            service_pending=0,
            deployments=[primary],
        )
        cases = {
            "changed service target": base | {"taskDefinition": self.WEB_A},
            "excess aggregate running": base | {"runningCount": 2},
            "aggregate pending work": base | {"pendingCount": 1},
        }
        for name, service in cases.items():
            with self.subTest(name=name), self.assertRaises(ReleaseContractError) as caught:
                self.verify_terminal_web_service(service, (predecessor,))
            self.assertEqual(caught.exception.reason_code, "contract_contradiction")

    def test_terminal_verification_rejects_unsafe_draining_deployments(self) -> None:
        predecessor_model = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        primary = self.deployment(
            self.WEB_B,
            1,
            "ecs-svc/web-b",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        predecessor = self.deployment(
            self.WEB_A,
            0,
            predecessor_model.primary_deployment_id,
            status="DRAINING",
            rollout_state="COMPLETED",
            running_count=0,
            pending_count=0,
        )
        for name, deployments in self.draining_rejection_cases(
            primary,
            predecessor,
        ).items():
            if name == "candidate":
                deployments = [
                    primary | {"id": "ecs-svc/web-other"},
                    primary
                    | {
                        "status": "DRAINING",
                        "desiredCount": 0,
                        "runningCount": 0,
                        "pendingCount": 0,
                        "rolloutState": "IN_PROGRESS",
                    },
                ]
            service = self.service(
                ServiceTarget(self.WEB_B, 1),
                ServiceTarget(self.WEB_B, 1),
                "ecs-svc/web-b",
                service_running=1,
                service_pending=0,
                deployments=deployments,
            )
            with self.subTest(name=name), self.assertRaises(ReleaseContractError) as caught:
                self.verify_terminal_web_service(service, (predecessor_model,))
            self.assertEqual(caught.exception.reason_code, "contract_contradiction")

    def test_predecessor_retirement_contradictions_fail_before_reconciliation(self) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        candidate = self.deployment(
            self.WEB_B,
            0,
            "ecs-svc/web-b",
            running_count=0,
            pending_count=0,
        )
        predecessor = self.deployment(
            self.WEB_A,
            0,
            terminal.primary_deployment_id,
            status="ACTIVE",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        cases = {
            "desired above captured": [candidate, predecessor | {"desiredCount": 2}],
            "running above captured": [candidate, predecessor | {"runningCount": 2}],
            "pending above captured": [candidate, predecessor | {"pendingCount": 2}],
            "task total above captured": [candidate, predecessor | {"pendingCount": 1}],
            "terminal failed task": [candidate, predecessor | {"failedTasks": 1}],
            "terminal failed rollout": [candidate, predecessor | {"rolloutState": "FAILED"}],
            "cross-paired predecessor": [
                candidate,
                predecessor | {"taskDefinition": self.WEB_B},
            ],
            "unknown predecessor ID": [
                candidate,
                predecessor | {"id": "ecs-svc/web-unknown"},
            ],
            "alien predecessor task": [
                candidate,
                predecessor | {"taskDefinition": self.WEB_C},
            ],
            "candidate drain misuse": [
                candidate | {"runningCount": 1},
                predecessor,
            ],
            "duplicate predecessor projection": [candidate, predecessor, predecessor],
        }
        for name, deployments in cases.items():
            acknowledgement = self.service(
                target,
                ServiceTarget(self.WEB_B, 0),
                "ecs-svc/web-b",
                service_running=1,
                service_pending=0,
                deployments=deployments,
            )
            clock = FakeWorkerClock()
            ecs = FakeServiceSequenceEcs([], update_response={"service": acknowledgement})
            with (
                self.subTest(name=name),
                patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
                patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
                self.assertRaises(ReleaseContractError) as caught,
            ):
                self.gateway(ecs).update_service(
                    "web",
                    target,
                    (terminal,),
                    deadline=30.0,
                    timeout_seconds=30,
                )
            self.assertEqual(caught.exception.reason_code, "contract_contradiction")
            self.assertEqual(ecs.update_calls, 1)
            self.assertEqual(ecs.describe_calls, 0)
            self.assertEqual(clock.sleep_calls, [])

    def test_bound_receipt_rejects_unsafe_predecessor_retirement(self) -> None:
        receipt = self.receipt()
        candidate = self.deployment(
            self.WEB_B,
            1,
            receipt.primary_deployment_id,
            running_count=0,
            pending_count=1,
        )
        predecessor = self.deployment(
            self.WEB_A,
            0,
            receipt.predecessors[0].primary_deployment_id,
            status="ACTIVE",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        cases = {
            "desired above captured": [candidate, predecessor | {"desiredCount": 2}],
            "running above captured": [candidate, predecessor | {"runningCount": 2}],
            "pending above captured": [candidate, predecessor | {"pendingCount": 2}],
            "task total above captured": [candidate, predecessor | {"pendingCount": 1}],
            "terminal failed task": [candidate, predecessor | {"failedTasks": 1}],
            "terminal failed rollout": [candidate, predecessor | {"rolloutState": "FAILED"}],
            "cross-paired predecessor": [
                candidate,
                predecessor | {"taskDefinition": self.WEB_B},
            ],
            "unknown predecessor ID": [
                candidate,
                predecessor | {"id": "ecs-svc/web-unknown"},
            ],
            "alien predecessor task": [
                candidate,
                predecessor | {"taskDefinition": self.WEB_C},
            ],
            "candidate drain misuse": [
                candidate | {"desiredCount": 0, "runningCount": 1, "pendingCount": 0},
                predecessor,
            ],
            "duplicate predecessor": [candidate, predecessor, predecessor],
        }
        for name, deployments in cases.items():
            service = self.service(
                receipt.target,
                receipt.target,
                receipt.primary_deployment_id,
                service_running=1,
                service_pending=1,
                deployments=deployments,
            )
            clock = FakeWorkerClock()
            ecs = FakeServiceSequenceEcs([service])
            with (
                self.subTest(name=name),
                patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
                patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
                self.assertRaises(ReleaseContractError) as caught,
            ):
                self.gateway(ecs).wait_service_stable(
                    receipt,
                    timeout_seconds=30,
                    deadline=30.0,
                )
            self.assertEqual(caught.exception.reason_code, "contract_contradiction")
            self.assertEqual(ecs.describe_calls, 1)
            self.assertEqual(clock.sleep_calls, [])

    def test_recovery_capture_rejects_unsafe_terminal_retirement(self) -> None:
        attempted = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        candidate = self.deployment(
            self.WEB_B,
            0,
            "ecs-svc/web-b",
            running_count=0,
            pending_count=0,
        )
        predecessor = self.deployment(
            self.WEB_A,
            0,
            terminal.primary_deployment_id,
            status="ACTIVE",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        cases = {
            "desired above captured": [candidate, predecessor | {"desiredCount": 2}],
            "task total above captured": [candidate, predecessor | {"pendingCount": 1}],
            "terminal failed task": [candidate, predecessor | {"failedTasks": 1}],
            "terminal failed rollout": [candidate, predecessor | {"rolloutState": "FAILED"}],
            "cross-paired predecessor": [
                candidate,
                predecessor | {"taskDefinition": self.WEB_B},
            ],
            "unknown predecessor ID": [
                candidate,
                predecessor | {"id": "ecs-svc/web-unknown"},
            ],
            "candidate drain misuse": [
                candidate | {"runningCount": 1},
                predecessor,
            ],
            "duplicate predecessor": [candidate, predecessor, predecessor],
        }
        for name, deployments in cases.items():
            service = self.service(
                attempted,
                ServiceTarget(self.WEB_B, 0),
                "ecs-svc/web-b",
                service_running=1,
                service_pending=0,
                deployments=deployments,
            )
            clock = FakeWorkerClock()
            ecs = FakeServiceSequenceEcs([service])
            with (
                self.subTest(name=name),
                patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
                patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
                self.assertRaises(ReleaseContractError) as caught,
            ):
                self.gateway(ecs).capture_attempted_predecessor(
                    "web",
                    attempted,
                    terminal,
                    30.0,
                )
            self.assertEqual(caught.exception.reason_code, "contract_contradiction")
            self.assertEqual(ecs.describe_calls, 1)
            self.assertEqual(clock.sleep_calls, [])

    def test_retiring_predecessor_does_not_weaken_deadline_or_worker_singleton(self) -> None:
        web_receipt = self.receipt()
        web_candidate = self.deployment(
            self.WEB_B,
            1,
            web_receipt.primary_deployment_id,
            running_count=0,
            pending_count=1,
        )
        web_predecessor = self.deployment(
            self.WEB_A,
            0,
            web_receipt.predecessors[0].primary_deployment_id,
            status="ACTIVE",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        web_draining = self.service(
            web_receipt.target,
            web_receipt.target,
            web_receipt.primary_deployment_id,
            service_running=1,
            service_pending=1,
            deployments=[web_candidate, web_predecessor],
        )
        web_clock = FakeWorkerClock()
        web_ecs = FakeServiceSequenceEcs(
            [web_draining],
            clock=web_clock,
            describe_delays=[30],
        )
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=web_clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=web_clock.sleep),
            self.assertRaises(ReleaseContractError) as caught,
        ):
            self.gateway(web_ecs).wait_service_stable(
                web_receipt,
                timeout_seconds=30,
                deadline=30.0,
            )
        self.assertEqual(caught.exception.reason_code, "receipt_deadline_expired")
        self.assertEqual(web_ecs.describe_calls, 1)
        self.assertEqual(web_clock.sleep_calls, [])

        worker_a = ServiceTarget(WorkerStabilizationContractTests.WORKER_A, 1)
        worker_b = ServiceTarget(WorkerStabilizationContractTests.WORKER_B, 1)
        worker_receipt = ServiceUpdateReceipt(
            "worker",
            "worker",
            worker_b,
            "ecs-svc/worker-b",
            (ServicePredecessor(worker_a, "ecs-svc/worker-a", "terminal"),),
        )
        worker_candidate = self.deployment(
            worker_b.task_definition_arn,
            1,
            worker_receipt.primary_deployment_id,
            running_count=0,
            pending_count=1,
        )
        worker_predecessor = self.deployment(
            worker_a.task_definition_arn,
            0,
            worker_receipt.predecessors[0].primary_deployment_id,
            status="ACTIVE",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        worker_overlap = self.service(
            worker_b,
            worker_b,
            worker_receipt.primary_deployment_id,
            service_name="worker",
            service_running=1,
            service_pending=0,
            deployments=[worker_candidate, worker_predecessor],
        )
        worker_clock = FakeWorkerClock()
        worker_ecs = FakeServiceSequenceEcs([worker_overlap])
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=worker_clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=worker_clock.sleep),
            self.assertRaises(ReleaseContractError) as worker_caught,
        ):
            self.gateway(worker_ecs).wait_service_stable(
                worker_receipt,
                worker_singleton=True,
                timeout_seconds=30,
                deadline=30.0,
            )
        self.assertEqual(worker_caught.exception.reason_code, "contract_contradiction")
        self.assertEqual(worker_ecs.describe_calls, 1)
        self.assertEqual(worker_clock.sleep_calls, [])

    def test_partial_worker_counts_enforce_per_deployment_and_aggregate_singleton(
        self,
    ) -> None:
        worker_a = ServiceTarget(WorkerStabilizationContractTests.WORKER_A, 1)
        worker_b = ServiceTarget(WorkerStabilizationContractTests.WORKER_B, 1)
        terminal = ServicePredecessor(worker_a, "ecs-svc/worker-a", "terminal")
        candidate = self.deployment(
            worker_b.task_definition_arn,
            1,
            "ecs-svc/worker-b",
            running_count=1,
            pending_count=0,
        )
        candidate.pop("pendingCount")
        old = self.deployment(
            worker_a.task_definition_arn,
            1,
            terminal.primary_deployment_id,
            status="ACTIVE",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        cases = {
            "partial per-deployment lower bound": [candidate | {"runningCount": 2}],
            "partial aggregate lower bound": [candidate, old],
        }
        for name, deployments in cases.items():
            service = self.service(
                worker_b,
                worker_b,
                "ecs-svc/worker-b",
                service_name="worker",
                service_running=1,
                service_pending=0,
                deployments=deployments,
            )
            ecs = FakeServiceSequenceEcs([], update_response={"service": service})
            with self.subTest(name=name), self.assertRaises(ReleaseContractError):
                self.gateway(ecs).update_service("worker", worker_b, (terminal,))
            self.assertEqual(ecs.describe_calls, 0)

    def test_recovery_captures_and_replaces_an_attempted_zero_count_initialization(
        self,
    ) -> None:
        restore = ServiceTarget(self.WEB_A, 1)
        attempted_target = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(restore, "ecs-svc/web-a", "terminal")
        attempted_initialization = self.deployment(
            self.WEB_B,
            0,
            "ecs-svc/web-b",
            running_count=0,
            pending_count=0,
        )
        observed_attempt = self.service(
            attempted_target,
            ServiceTarget(self.WEB_B, 0),
            "ecs-svc/web-b",
            service_running=1,
            service_pending=0,
            primary_running=0,
            primary_pending=0,
            deployments=[attempted_initialization],
        )
        gateway = self.gateway(FakeServiceSequenceEcs([observed_attempt]))
        captured = gateway.capture_attempted_predecessor(
            "web",
            attempted_target,
            terminal,
            gateway.service_stabilization_deadline(),
        )
        self.assertEqual(captured.target, attempted_target)
        self.assertEqual(captured.primary_deployment_id, "ecs-svc/web-b")

        restorative_candidate = self.deployment(
            self.WEB_A,
            0,
            "ecs-svc/web-a-restore",
            running_count=0,
            pending_count=0,
        )
        attempted_active = attempted_initialization | {"status": "ACTIVE"}
        restorative_service = self.service(
            restore,
            ServiceTarget(self.WEB_A, 0),
            "ecs-svc/web-a-restore",
            service_running=0,
            service_pending=1,
            primary_running=0,
            primary_pending=0,
            deployments=[restorative_candidate, attempted_active],
        )
        receipt = self.gateway(
            FakeServiceSequenceEcs([], update_response={"service": restorative_service})
        ).update_service("web", restore, (terminal, captured))
        self.assertEqual(receipt.primary_deployment_id, "ecs-svc/web-a-restore")
        self.assertEqual(receipt.binding_reason, "zero_count_initialization")

    def test_worker_receipt_rejects_service_and_cross_deployment_overlap(self) -> None:
        worker_a = ServiceTarget(WorkerStabilizationContractTests.WORKER_A, 1)
        worker_b = ServiceTarget(WorkerStabilizationContractTests.WORKER_B, 1)
        terminal = ServicePredecessor(worker_a, "ecs-svc/worker-a", "terminal")
        target_deployment = self.deployment(
            worker_b.task_definition_arn,
            1,
            "ecs-svc/worker-b",
            running_count=1,
            pending_count=0,
        )
        old_deployment = self.deployment(
            worker_a.task_definition_arn,
            1,
            "ecs-svc/worker-a",
            status="ACTIVE",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        overlap_cases = (
            self.service(
                worker_b,
                worker_b,
                "ecs-svc/worker-b",
                service_name="worker",
                service_running=1,
                service_pending=1,
                deployments=[target_deployment],
            ),
            self.service(
                worker_b,
                worker_b,
                "ecs-svc/worker-b",
                service_name="worker",
                service_running=1,
                service_pending=0,
                deployments=[target_deployment, old_deployment],
            ),
        )
        for service in overlap_cases:
            ecs = FakeServiceSequenceEcs([service], update_response={"service": service})
            with self.assertRaises(ReleaseContractError):
                self.gateway(ecs).update_service("worker", worker_b, (terminal,))

    def test_crossed_and_reordered_stale_reads_converge_only_on_receipt_id(self) -> None:
        old = ServiceTarget(self.WEB_A, 1)
        target = ServiceTarget(self.WEB_B, 1)
        states = [
            self.service(
                old,
                old,
                "ecs-svc/web-a",
                service_running=1,
                service_pending=0,
                primary_running=1,
                primary_pending=0,
                rollout_state="COMPLETED",
            ),
            self.service(old, target, "ecs-svc/web-b"),
            self.service(
                target,
                old,
                "ecs-svc/web-a",
                service_running=0,
                service_pending=1,
                primary_running=1,
                primary_pending=0,
                rollout_state="COMPLETED",
            ),
            self.service(
                old,
                old,
                "ecs-svc/web-a",
                service_running=1,
                service_pending=0,
                primary_running=1,
                primary_pending=0,
                rollout_state="COMPLETED",
            ),
            self.service(
                target,
                target,
                "ecs-svc/web-b",
                service_running=1,
                service_pending=0,
                primary_running=1,
                primary_pending=0,
                rollout_state="COMPLETED",
            ),
        ]
        clock = FakeWorkerClock()
        ecs = FakeServiceSequenceEcs(states)
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
        ):
            self.gateway(ecs).wait_service_stable(
                self.receipt(), timeout_seconds=WEB_STABILIZATION_TIMEOUT_SECONDS
            )
        self.assertEqual(ecs.describe_calls, 5)
        self.assertEqual(clock.sleep_calls, [10, 10, 10, 10])

    def test_stale_reads_do_not_reset_a_nondivisor_inclusive_deadline(self) -> None:
        old = ServiceTarget(self.WEB_A, 1)
        stale = self.service(
            old,
            old,
            "ecs-svc/web-a",
            service_running=1,
            service_pending=0,
            primary_running=1,
            primary_pending=0,
            rollout_state="COMPLETED",
        )
        clock = FakeWorkerClock()
        ecs = FakeServiceSequenceEcs([stale])
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
            self.assertRaisesMessage(ReleaseContractError, "deadline expired"),
        ):
            self.gateway(ecs, poll_seconds=17).wait_service_stable(
                self.receipt(), timeout_seconds=WEB_STABILIZATION_TIMEOUT_SECONDS
            )
        self.assertEqual(clock.current, WEB_STABILIZATION_TIMEOUT_SECONDS)
        self.assertEqual(ecs.describe_calls, 16)
        self.assertEqual(len(clock.sleep_calls), 15)
        self.assertEqual(clock.sleep_calls[-1], 2)

    def test_bootstrap_tuples_reject_cross_pairs_alien_and_same_target_id(self) -> None:
        old = ServiceTarget(self.WEB_A, 0)
        target = ServiceTarget(self.WEB_B, 1)
        receipt = self.receipt(
            target=target,
            predecessor=ServicePredecessor(old, "ecs-svc/web-a", "terminal"),
        )
        cases = {
            "old arn target count": self.service(
                ServiceTarget(self.WEB_A, 1), target, "ecs-svc/web-b"
            ),
            "target arn old count": self.service(
                ServiceTarget(self.WEB_B, 0), target, "ecs-svc/web-b"
            ),
            "alien arn": self.service(ServiceTarget(self.WEB_C, 1), target, "ecs-svc/web-b"),
            "unrecognized same target id": self.service(target, target, "ecs-svc/web-other"),
            "unrecognized zero-count target id": self.service(
                target,
                ServiceTarget(self.WEB_B, 0),
                "ecs-svc/web-other",
                service_running=0,
                service_pending=1,
                primary_running=0,
                primary_pending=0,
            ),
        }
        for name, service in cases.items():
            clock = FakeWorkerClock()
            with (
                self.subTest(name=name),
                patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
                patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
                self.assertRaises(ReleaseContractError),
            ):
                self.gateway(FakeServiceSequenceEcs([service])).wait_service_stable(
                    receipt, timeout_seconds=WEB_STABILIZATION_TIMEOUT_SECONDS
                )
            self.assertEqual(clock.current, 0)

    def test_bootstrap_zero_count_stale_and_both_crossed_orientations_converge(self) -> None:
        old = ServiceTarget(self.WEB_A, 0)
        target = ServiceTarget(self.WEB_B, 1)
        receipt = self.receipt(
            target=target,
            predecessor=ServicePredecessor(old, "ecs-svc/web-a", "terminal"),
        )
        states = [
            self.service(
                old,
                old,
                "ecs-svc/web-a",
                service_running=0,
                service_pending=0,
                primary_running=0,
                primary_pending=0,
                rollout_state="COMPLETED",
            ),
            self.service(
                old,
                target,
                "ecs-svc/web-b",
                service_running=0,
                service_pending=0,
            ),
            self.service(
                target,
                old,
                "ecs-svc/web-a",
                service_running=0,
                service_pending=1,
                primary_running=0,
                primary_pending=0,
                rollout_state="COMPLETED",
            ),
            self.service(
                target,
                target,
                "ecs-svc/web-b",
                service_running=1,
                service_pending=0,
                primary_running=1,
                primary_pending=0,
                rollout_state="COMPLETED",
            ),
        ]
        clock = FakeWorkerClock()
        ecs = FakeServiceSequenceEcs(states)
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
        ):
            self.gateway(ecs).wait_service_stable(
                receipt, timeout_seconds=WEB_STABILIZATION_TIMEOUT_SECONDS
            )
        self.assertEqual(ecs.describe_calls, 4)
        self.assertEqual(clock.sleep_calls, [10, 10, 10])

    def test_fresh_general_wait_has_inclusive_nineteen_observations(self) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        in_progress = self.service(target, target, "ecs-svc/web-b")
        clock = FakeWorkerClock()
        ecs = FakeServiceSequenceEcs([in_progress])
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
            self.assertRaisesMessage(ReleaseContractError, "deadline expired"),
        ):
            self.gateway(ecs).wait_service_stable(self.receipt())
        self.assertEqual(clock.current, MAX_STAGE_TIMEOUT_SECONDS)
        self.assertEqual(ecs.describe_calls, 19)
        self.assertEqual(len(clock.sleep_calls), 18)

    def test_failed_attempted_predecessor_is_pollable_only_during_recovery(self) -> None:
        restore = ServiceTarget(self.WEB_A, 1)
        attempted_target = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(restore, "ecs-svc/web-a", "terminal")
        attempted = ServicePredecessor(attempted_target, "ecs-svc/web-b", "attempted")
        receipt = self.receipt(
            target=restore,
            target_id="ecs-svc/web-recovery",
            predecessor=terminal,
            attempted=attempted,
        )
        failed_attempt = self.service(
            attempted_target,
            attempted_target,
            "ecs-svc/web-b",
            rollout_state="FAILED",
            failed_tasks=1,
        )
        recovered = self.service(
            restore,
            restore,
            "ecs-svc/web-recovery",
            service_running=1,
            service_pending=0,
            primary_running=1,
            primary_pending=0,
            rollout_state="COMPLETED",
        )
        clock = FakeWorkerClock()
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
        ):
            self.gateway(FakeServiceSequenceEcs([failed_attempt, recovered])).wait_service_stable(
                receipt
            )
        forward_receipt = self.receipt()
        with self.assertRaises(ReleaseContractError):
            self.gateway(FakeServiceSequenceEcs([failed_attempt])).wait_service_stable(
                forward_receipt, timeout_seconds=WEB_STABILIZATION_TIMEOUT_SECONDS
            )

    def test_target_failure_is_rejected_even_when_receipt_deployment_is_not_primary(self) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        attempted = ServicePredecessor(target, "ecs-svc/web-b", "attempted")
        receipt = self.receipt(
            target=ServiceTarget(self.WEB_A, 1),
            target_id="ecs-svc/web-recovery",
            attempted=attempted,
        )
        service = self.service(
            target,
            target,
            "ecs-svc/web-b",
            deployments=[
                self.deployment(
                    target.task_definition_arn,
                    1,
                    "ecs-svc/web-b",
                    rollout_state="FAILED",
                    failed_tasks=1,
                ),
                self.deployment(
                    self.WEB_A,
                    1,
                    "ecs-svc/web-recovery",
                    status="ACTIVE",
                    rollout_state="FAILED",
                    failed_tasks=1,
                ),
            ],
        )
        with self.assertRaises(ReleaseContractError):
            self.gateway(FakeServiceSequenceEcs([service])).wait_service_stable(receipt)

    def test_ambiguous_update_capture_shares_one_inclusive_recovery_deadline(self) -> None:
        terminal = ServicePredecessor(ServiceTarget(self.WEB_A, 1), "ecs-svc/web-a", "terminal")
        attempted = ServiceTarget(self.WEB_B, 1)
        stale = self.service(
            terminal.target,
            terminal.target,
            terminal.primary_deployment_id,
            service_running=1,
            service_pending=0,
            primary_running=1,
            primary_pending=0,
            rollout_state="COMPLETED",
        )
        adopted = self.service(attempted, attempted, "ecs-svc/web-b")
        clock = FakeWorkerClock()
        gateway = self.gateway(FakeServiceSequenceEcs([stale, adopted]))
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
        ):
            deadline = gateway.service_stabilization_deadline()
            predecessor = gateway.capture_attempted_predecessor(
                "web", attempted, terminal, deadline
            )
            self.assertEqual(predecessor.primary_deployment_id, "ecs-svc/web-b")
            self.assertEqual(clock.current, 10)
            remaining_states = [
                self.service(
                    terminal.target,
                    terminal.target,
                    terminal.primary_deployment_id,
                    service_running=1,
                    service_pending=0,
                    primary_running=1,
                    primary_pending=0,
                    rollout_state="COMPLETED",
                )
            ]
            gateway.ecs = FakeServiceSequenceEcs(remaining_states)
            recovery_receipt = self.receipt(
                target=terminal.target,
                target_id="ecs-svc/web-recovery",
                attempted=predecessor,
            )
            with self.assertRaisesMessage(ReleaseContractError, "deadline expired"):
                gateway.wait_service_stable(recovery_receipt, deadline=deadline)
        self.assertEqual(clock.current, MAX_STAGE_TIMEOUT_SECONDS)
        self.assertEqual(len(clock.sleep_calls), 18)

    def test_recovery_capture_polls_nonprimary_candidate_and_rejects_third_identity(self) -> None:
        terminal = ServicePredecessor(ServiceTarget(self.WEB_A, 1), "ecs-svc/web-a", "terminal")
        attempted = ServiceTarget(self.WEB_B, 1)
        old_primary = self.deployment(
            self.WEB_A,
            1,
            "ecs-svc/web-a",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        candidate_active = self.deployment(
            self.WEB_B,
            1,
            "ecs-svc/web-b",
            status="ACTIVE",
        )
        candidate_primary = self.service(attempted, attempted, "ecs-svc/web-b")
        first = self.service(
            terminal.target,
            terminal.target,
            terminal.primary_deployment_id,
            service_running=1,
            service_pending=1,
            primary_running=1,
            primary_pending=0,
            rollout_state="COMPLETED",
            deployments=[old_primary, candidate_active],
        )
        clock = FakeWorkerClock()
        gateway = self.gateway(FakeServiceSequenceEcs([first, candidate_primary]))
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
        ):
            captured = gateway.capture_attempted_predecessor(
                "web", attempted, terminal, gateway.service_stabilization_deadline()
            )
        self.assertEqual(captured.primary_deployment_id, "ecs-svc/web-b")
        self.assertEqual(clock.current, 10)

        third = first | {
            "deployments": [
                old_primary,
                self.deployment(
                    self.WEB_C,
                    1,
                    "ecs-svc/web-c",
                    status="ACTIVE",
                ),
            ]
        }
        third_clock = FakeWorkerClock()
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=third_clock.monotonic),
            self.assertRaisesMessage(ReleaseContractError, "third"),
        ):
            self.gateway(FakeServiceSequenceEcs([third])).capture_attempted_predecessor(
                "web", attempted, terminal, 180.0
            )

    def test_raw_recovery_deadlines_cannot_bypass_general_maximum(self) -> None:
        clock = FakeWorkerClock()
        stale = self.service(
            ServiceTarget(self.WEB_A, 1),
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            service_running=1,
            service_pending=0,
            primary_running=1,
            primary_pending=0,
            rollout_state="COMPLETED",
        )
        gateway = self.gateway(FakeServiceSequenceEcs([stale]))
        terminal = ServicePredecessor(ServiceTarget(self.WEB_A, 1), "ecs-svc/web-a", "terminal")
        with patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic):
            for invalid in (True, float("nan"), float("inf"), 241.0):
                with self.subTest(invalid=invalid), self.assertRaises(ReleaseContractError):
                    gateway.capture_attempted_predecessor(
                        "web", ServiceTarget(self.WEB_B, 1), terminal, invalid
                    )
            for invalid in (True, float("nan"), float("inf"), 181.0):
                with self.subTest(wait=invalid), self.assertRaises(ReleaseContractError):
                    gateway.wait_service_stable(self.receipt(), deadline=invalid)

    def test_cooperative_receipt_observation_is_inclusive_and_rejects_late_responses(self) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        terminal = self.service(
            target,
            target,
            "ecs-svc/web-b",
            service_running=1,
            service_pending=0,
            primary_running=1,
            primary_pending=0,
            rollout_state="COMPLETED",
        )
        in_progress = self.service(target, target, "ecs-svc/web-b")
        receipt = self.receipt()
        cases = (
            ("terminal at equality", terminal, 240, True, None),
            ("in progress at equality", in_progress, 240, False, "receipt_deadline_expired"),
            ("terminal response after deadline", terminal, 241, False, "receipt_deadline_expired"),
        )
        for name, service, response_delay, expected, reason in cases:
            clock = FakeWorkerClock()
            ecs = FakeServiceSequenceEcs(
                [service],
                clock=clock,
                describe_delays=[response_delay],
            )
            gateway = self.gateway(ecs)
            with (
                self.subTest(name=name),
                patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            ):
                if reason is None:
                    self.assertEqual(
                        gateway.observe_recovery_receipt(
                            receipt,
                            workload_deadline=240.0,
                            phase_deadline=720.0,
                        ),
                        expected,
                    )
                else:
                    with self.assertRaises(ReleaseContractError) as caught:
                        gateway.observe_recovery_receipt(
                            receipt,
                            workload_deadline=240.0,
                            phase_deadline=720.0,
                        )
                    self.assertEqual(caught.exception.reason_code, reason)
            self.assertEqual(ecs.describe_calls, 1)

    def test_recovery_deadline_formula_uses_independent_start_and_phase_cap(self) -> None:
        clock = FakeWorkerClock()
        target = ServiceTarget(self.WEB_B, 1)
        gateway = self.gateway(
            FakeServiceSequenceEcs([self.service(target, target, "ecs-svc/web-b")])
        )
        with patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic):
            phase = gateway.recovery_phase_deadline()
            self.assertEqual(phase, 720)
            clock.current = 100
            self.assertEqual(gateway.recovery_workload_deadline("web", phase), 340)
            clock.current = 400
            self.assertEqual(gateway.recovery_workload_deadline("worker", phase), 720)
            clock.current = 720
            with self.assertRaisesMessage(ReleaseContractError, "deadline expired"):
                gateway.recovery_workload_deadline("worker", phase)

    def test_partial_alien_task_definitions_fail_before_reconciliation(self) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        responses = {
            "service task definition without count": {
                "serviceName": "web",
                "taskDefinition": self.WEB_C,
            },
            "deployment task definition without id": {
                "serviceName": "web",
                "deployments": [{"taskDefinition": self.WEB_C}],
            },
            "service count without task definition": {
                "serviceName": "web",
                "desiredCount": 2,
            },
            "deployment count without identity": {
                "serviceName": "web",
                "deployments": [{"desiredCount": 2}],
            },
            "present null service identity": {
                "serviceName": None,
            },
            "present null service task definition": {
                "serviceName": "web",
                "taskDefinition": None,
            },
            "present null deployment status": {
                "serviceName": "web",
                "deployments": [{"status": None}],
            },
            "present null deployment task definition": {
                "serviceName": "web",
                "deployments": [{"taskDefinition": None}],
            },
            "present null deployment rollout state": {
                "serviceName": "web",
                "deployments": [{"rolloutState": None}],
            },
        }
        for name, service in responses.items():
            clock = FakeWorkerClock()
            ecs = FakeServiceSequenceEcs([], update_response={"service": service})
            with (
                self.subTest(name=name),
                patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
                patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
                self.assertRaises(ReleaseContractError) as caught,
            ):
                self.gateway(ecs).update_service(
                    "web",
                    target,
                    (terminal,),
                    deadline=30.0,
                    timeout_seconds=30,
                )
            self.assertEqual(caught.exception.reason_code, "contract_contradiction")
            self.assertEqual(ecs.describe_calls, 0)
            self.assertEqual(clock.sleep_calls, [])

    def test_idless_partial_deployment_must_extend_to_an_allowed_phase_shape(self) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 0),
            "ecs-svc/web-a",
            "terminal",
        )
        cases = {
            "predecessor arn target count cross-pair": {
                "taskDefinition": self.WEB_A,
                "desiredCount": 1,
            },
            "initialization running count": {
                "taskDefinition": self.WEB_B,
                "desiredCount": 0,
                "runningCount": 1,
                "rolloutState": "IN_PROGRESS",
            },
            "initialization pending count": {
                "taskDefinition": self.WEB_B,
                "desiredCount": 0,
                "pendingCount": 1,
                "rolloutState": "IN_PROGRESS",
            },
            "initialization failed count": {
                "taskDefinition": self.WEB_B,
                "desiredCount": 0,
                "failedTasks": 1,
                "rolloutState": "IN_PROGRESS",
            },
            "completed initialization": {
                "taskDefinition": self.WEB_B,
                "desiredCount": 0,
                "runningCount": 0,
                "pendingCount": 0,
                "failedTasks": 0,
                "rolloutState": "COMPLETED",
            },
            "failed target": {
                "taskDefinition": self.WEB_B,
                "desiredCount": 1,
                "rolloutState": "FAILED",
            },
            "positive target failed count": {
                "taskDefinition": self.WEB_B,
                "desiredCount": 1,
                "failedTasks": 1,
            },
            "completed target running count": {
                "taskDefinition": self.WEB_B,
                "desiredCount": 1,
                "runningCount": 0,
                "pendingCount": 0,
                "failedTasks": 0,
                "rolloutState": "COMPLETED",
            },
        }
        for name, deployment in cases.items():
            clock = FakeWorkerClock()
            ecs = FakeServiceSequenceEcs(
                [],
                update_response={
                    "service": {
                        "serviceName": "web",
                        "deployments": [deployment],
                    }
                },
            )
            with (
                self.subTest(name=name),
                patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
                patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
                self.assertRaises(ReleaseContractError) as caught,
            ):
                self.gateway(ecs).update_service(
                    "web",
                    target,
                    (terminal,),
                    deadline=1.0,
                )
            self.assertEqual(caught.exception.reason_code, "contract_contradiction")
            self.assertEqual(ecs.describe_calls, 0)
            self.assertEqual(clock.sleep_calls, [])

    def test_partial_candidate_projections_fit_one_candidate_slot_in_every_order(self) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        candidate = self.deployment(self.WEB_B, 1, "ecs-svc/web-b")
        idless_target = self.deployment(
            self.WEB_B,
            1,
            "unused",
            status="ACTIVE",
        )
        idless_target.pop("id")
        second_idless_target = idless_target | {"pendingCount": 0}
        predecessor = self.deployment(
            self.WEB_A,
            1,
            terminal.primary_deployment_id,
            status="ACTIVE",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        cases = {
            "explicit and ID-less target-only": (candidate, idless_target, predecessor),
            "two ID-less target-only": (
                idless_target,
                second_idless_target,
                predecessor | {"status": "PRIMARY"},
            ),
        }
        for name, deployments in cases.items():
            for order in permutations(deployments):
                clock = FakeWorkerClock()
                partial = {
                    "serviceName": "web",
                    "deployments": list(order),
                }
                ecs = FakeServiceSequenceEcs([], update_response={"service": partial})
                with (
                    self.subTest(name=name, order=tuple(item.get("id") for item in order)),
                    patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
                    patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
                    self.assertRaises(ReleaseContractError) as caught,
                ):
                    self.gateway(ecs).update_service(
                        "web",
                        target,
                        (terminal,),
                        deadline=30.0,
                        timeout_seconds=30,
                    )
                self.assertEqual(caught.exception.reason_code, "contract_contradiction")
                self.assertEqual(ecs.update_calls, 1)
                self.assertEqual(ecs.describe_calls, 0)
                self.assertEqual(clock.sleep_calls, [])

    def test_one_ambiguous_idless_projection_still_reconciles_to_an_exact_receipt(self) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        candidate = self.deployment(self.WEB_B, 1, "ecs-svc/web-b")
        predecessor = self.deployment(
            self.WEB_A,
            1,
            terminal.primary_deployment_id,
            status="ACTIVE",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        complete = self.service(
            target,
            target,
            "ecs-svc/web-b",
            deployments=[candidate, predecessor],
        )
        partial = {
            "serviceName": "web",
            "deployments": [{"desiredCount": 1}],
        }
        clock = FakeWorkerClock()
        ecs = FakeServiceSequenceEcs([complete], update_response={"service": partial})
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
        ):
            receipt = self.gateway(ecs).update_service(
                "web",
                target,
                (terminal,),
                deadline=30.0,
                timeout_seconds=30,
            )
        self.assertEqual(receipt.primary_deployment_id, "ecs-svc/web-b")
        self.assertEqual(receipt.binding_reason, "partial_acknowledgement_reconciled")
        self.assertEqual(ecs.describe_calls, 1)
        self.assertEqual(clock.sleep_calls, [])

    def test_update_service_duration_consumes_deadline_and_equality_gets_one_final_read(
        self,
    ) -> None:
        cases = (
            (
                "replacement",
                ServiceTarget(self.WEB_B, 1),
                ServicePredecessor(
                    ServiceTarget(self.WEB_A, 1),
                    "ecs-svc/web-a",
                    "terminal",
                ),
                "ecs-svc/web-b",
            ),
            (
                "same-target",
                ServiceTarget(self.WEB_A, 1),
                ServicePredecessor(
                    ServiceTarget(self.WEB_A, 1),
                    "ecs-svc/web-a",
                    "terminal",
                ),
                "ecs-svc/web-a-new",
            ),
        )
        for case, target, terminal, candidate_id in cases:
            complete = self.service(
                target,
                target,
                candidate_id,
                service_running=1,
                service_pending=0,
                primary_running=1,
                primary_pending=0,
                rollout_state="COMPLETED",
            )
            for timing, delay in (("after", 31), ("equality", 30)):
                clock = FakeWorkerClock()
                ecs = FakeServiceSequenceEcs(
                    [complete],
                    update_response={"service": complete},
                    clock=clock,
                    update_delay=delay,
                )
                gateway = self.gateway(ecs)
                with (
                    self.subTest(case=case, timing=timing),
                    patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
                    patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
                ):
                    if timing == "after":
                        with self.assertRaises(ReleaseContractError) as caught:
                            gateway.update_service(
                                "web",
                                target,
                                (terminal,),
                                deadline=30.0,
                                timeout_seconds=30,
                            )
                        self.assertEqual(
                            caught.exception.reason_code,
                            "receipt_deadline_expired",
                        )
                    else:
                        receipt = gateway.update_service(
                            "web",
                            target,
                            (terminal,),
                            deadline=30.0,
                            timeout_seconds=30,
                        )
                        self.assertFalse(receipt.terminal_observed)
                        gateway.wait_service_stable(
                            receipt,
                            timeout_seconds=30,
                            deadline=30.0,
                        )
                self.assertEqual(ecs.describe_calls, 0 if timing == "after" else 1)

    def test_reconciliation_terminal_at_equality_is_carried_without_second_describe(
        self,
    ) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        terminal_service = self.service(
            target,
            target,
            "ecs-svc/web-b",
            service_running=1,
            service_pending=0,
            primary_running=1,
            primary_pending=0,
            rollout_state="COMPLETED",
        )
        clock = FakeWorkerClock()
        ecs = FakeServiceSequenceEcs(
            [terminal_service],
            update_response={"service": {"serviceName": "web"}},
            clock=clock,
            describe_delays=[30],
        )
        gateway = self.gateway(ecs)
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
        ):
            receipt = gateway.update_service(
                "web",
                target,
                (terminal,),
                deadline=30.0,
                timeout_seconds=30,
            )
            self.assertTrue(receipt.terminal_observed)
            gateway.wait_service_stable(
                receipt,
                timeout_seconds=30,
                deadline=30.0,
            )
        self.assertEqual(clock.current, 30)
        self.assertEqual(ecs.describe_calls, 1)
        self.assertEqual(clock.sleep_calls, [])

    def test_reconciliation_in_progress_at_equality_cannot_start_second_describe(
        self,
    ) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        in_progress = self.service(target, target, "ecs-svc/web-b")
        clock = FakeWorkerClock()
        ecs = FakeServiceSequenceEcs(
            [in_progress],
            update_response={"service": {"serviceName": "web"}},
            clock=clock,
            describe_delays=[30],
        )
        gateway = self.gateway(ecs)
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
        ):
            with self.assertRaises(ReleaseContractError) as caught:
                gateway.update_service(
                    "web",
                    target,
                    (terminal,),
                    deadline=30.0,
                    timeout_seconds=30,
                )
        self.assertEqual(caught.exception.reason_code, "receipt_deadline_expired")
        self.assertEqual(ecs.describe_calls, 1)

    def test_invalid_final_read_fails_without_another_call_or_sleep(self) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        failed = self.service(
            target,
            target,
            "ecs-svc/web-b",
            rollout_state="FAILED",
            failed_tasks=1,
        )
        clock = FakeWorkerClock()
        ecs = FakeServiceSequenceEcs(
            [failed],
            clock=clock,
            describe_delays=[30],
        )
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
            self.assertRaises(ReleaseContractError) as caught,
        ):
            self.gateway(ecs).wait_service_stable(
                self.receipt(),
                timeout_seconds=30,
                deadline=30.0,
            )
        self.assertEqual(caught.exception.reason_code, "contract_contradiction")
        self.assertEqual(ecs.describe_calls, 1)
        self.assertEqual(clock.sleep_calls, [])

    def test_read_returning_after_deadline_is_discarded(self) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        complete = self.service(
            target,
            target,
            "ecs-svc/web-b",
            service_running=1,
            service_pending=0,
            primary_running=1,
            primary_pending=0,
            rollout_state="COMPLETED",
        )
        clock = FakeWorkerClock()
        ecs = FakeServiceSequenceEcs(
            [complete],
            clock=clock,
            describe_delays=[31],
        )
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
            self.assertRaises(ReleaseContractError) as caught,
        ):
            self.gateway(ecs).wait_service_stable(
                self.receipt(),
                timeout_seconds=30,
                deadline=30.0,
            )
        self.assertEqual(caught.exception.reason_code, "receipt_deadline_expired")
        self.assertEqual(ecs.describe_calls, 1)
        self.assertEqual(clock.sleep_calls, [])

    def test_recovery_capture_at_equality_cannot_issue_restorative_update(self) -> None:
        attempted = ServiceTarget(self.WEB_B, 1)
        terminal = ServicePredecessor(
            ServiceTarget(self.WEB_A, 1),
            "ecs-svc/web-a",
            "terminal",
        )
        observed = self.service(attempted, attempted, "ecs-svc/web-b")
        clock = FakeWorkerClock()
        ecs = FakeServiceSequenceEcs(
            [observed],
            update_response={"service": observed},
            clock=clock,
            describe_delays=[30],
        )
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
            patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
            self.assertRaises(ReleaseContractError) as caught,
        ):
            self.gateway(ecs).capture_attempted_predecessor(
                "web",
                attempted,
                terminal,
                30.0,
            )
        self.assertEqual(caught.exception.reason_code, "receipt_deadline_expired")
        self.assertEqual(ecs.describe_calls, 1)
        self.assertEqual(ecs.update_calls, 0)

    def test_terminal_requires_explicit_failed_tasks_and_valid_extra_status(self) -> None:
        target = ServiceTarget(self.WEB_B, 1)
        primary = self.deployment(
            self.WEB_B,
            1,
            "ecs-svc/web-b",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        missing_failed = primary.copy()
        missing_failed.pop("failedTasks")
        invalid_extra = self.deployment(
            self.WEB_A,
            1,
            "ecs-svc/web-a",
            status="ACTIVE",
            rollout_state="COMPLETED",
            running_count=1,
            pending_count=0,
        )
        invalid_extra.pop("status")
        services = {
            "missing failedTasks": self.service(
                target,
                target,
                "ecs-svc/web-b",
                service_running=1,
                service_pending=0,
                deployments=[missing_failed],
            ),
            "missing extra status": self.service(
                target,
                target,
                "ecs-svc/web-b",
                service_running=1,
                service_pending=0,
                deployments=[primary, invalid_extra],
            ),
        }
        for name, service in services.items():
            clock = FakeWorkerClock()
            with (
                self.subTest(name=name),
                patch("deploy.aws_gateway.time.monotonic", side_effect=clock.monotonic),
                patch("deploy.aws_gateway.time.sleep", side_effect=clock.sleep),
                self.assertRaises(ReleaseContractError),
            ):
                self.gateway(FakeServiceSequenceEcs([service])).wait_service_stable(
                    self.receipt(),
                    timeout_seconds=30,
                    deadline=30.0,
                )
            self.assertEqual(clock.current, 0)


class WorkerTimeoutCliContractTests(SimpleTestCase):
    @staticmethod
    def namespace(**overrides: object) -> Namespace:
        values: dict[str, object] = {
            "region": "eu-west-1",
            "cluster_arn": "arn:aws:ecs:eu-west-1:817685572750:cluster/website",
            "web_target_group_arn": (
                "arn:aws:elasticloadbalancing:eu-west-1:817685572750:targetgroup/web/abc"
            ),
            "web_service_name": "web",
            "worker_service_name": "worker",
            "web_family": "web",
            "worker_family": "worker",
            "migration_family": "migration",
            "web_container_name": "web",
            "worker_container_name": "worker",
            "migration_container_name": "migration",
            "task_role_arn": "arn:aws:iam::817685572750:role/task",
            "execution_role_arn": "arn:aws:iam::817685572750:role/execution",
            "subnet_id": ["subnet-1"],
            "security_group_id": ["sg-1"],
            "assign_public_ip": True,
            "base_url": SELECTED_TARGET.origin,
            "screenshot_directory": Path(".tmp/deployed-smoke"),
            "timeout_seconds": MAX_STAGE_TIMEOUT_SECONDS,
            "web_stabilization_timeout_seconds": WEB_STABILIZATION_TIMEOUT_SECONDS,
            "worker_stabilization_timeout_seconds": WORKER_STABILIZATION_TIMEOUT_SECONDS,
            "web_recovery_timeout_seconds": WEB_RECOVERY_TIMEOUT_SECONDS,
            "worker_recovery_timeout_seconds": WORKER_RECOVERY_TIMEOUT_SECONDS,
            "recovery_phase_timeout_seconds": RECOVERY_PHASE_TIMEOUT_SECONDS,
            "poll_seconds": 10,
        }
        return Namespace(**(values | overrides))

    def build_config(self, **overrides: object) -> AwsReleaseConfig:
        with patch("deploy.cli.AwsReleaseGateway", side_effect=lambda config: config):
            return deployment_cli._gateway(  # type: ignore[return-value]
                self.namespace(**overrides)
            )

    def test_cli_defaults_preserve_distinct_reviewed_forward_and_recovery_budgets(self) -> None:
        config = self.build_config()
        self.assertEqual(config.timeout_seconds, 180)
        self.assertEqual(config.web_stabilization_timeout_seconds, 240)
        self.assertEqual(config.worker_stabilization_timeout_seconds, 420)
        self.assertEqual(config.web_recovery_timeout_seconds, 240)
        self.assertEqual(config.worker_recovery_timeout_seconds, 420)
        self.assertEqual(config.recovery_phase_timeout_seconds, 720)
        self.assertEqual(WEB_STABILIZATION_TIMEOUT_SECONDS, 240)
        self.assertEqual(MAX_WEB_STABILIZATION_TIMEOUT_SECONDS, 240)
        self.assertEqual(WORKER_STABILIZATION_TIMEOUT_SECONDS, 420)
        self.assertEqual(MAX_WORKER_STABILIZATION_TIMEOUT_SECONDS, 420)
        self.assertEqual(WEB_RECOVERY_TIMEOUT_SECONDS, 240)
        self.assertEqual(MAX_WEB_RECOVERY_TIMEOUT_SECONDS, 240)
        self.assertEqual(WORKER_RECOVERY_TIMEOUT_SECONDS, 420)
        self.assertEqual(MAX_WORKER_RECOVERY_TIMEOUT_SECONDS, 420)
        self.assertEqual(RECOVERY_PHASE_TIMEOUT_SECONDS, 720)
        self.assertEqual(MAX_RECOVERY_PHASE_TIMEOUT_SECONDS, 720)

    def test_cli_rejects_invalid_forward_and_recovery_timeout_values(self) -> None:
        cases = (
            ({"web_stabilization_timeout_seconds": True}, "positive integers"),
            ({"web_stabilization_timeout_seconds": 0}, "positive integers"),
            ({"web_stabilization_timeout_seconds": -1}, "positive integers"),
            ({"web_stabilization_timeout_seconds": "bad"}, "positive integers"),
            ({"web_stabilization_timeout_seconds": 241}, "recovery-safe maximum"),
            (
                {"web_stabilization_timeout_seconds": 5, "poll_seconds": 10},
                "poll interval must not exceed the web",
            ),
            ({"worker_stabilization_timeout_seconds": 0}, "positive integers"),
            ({"worker_stabilization_timeout_seconds": -1}, "positive integers"),
            ({"worker_stabilization_timeout_seconds": "bad"}, "positive integers"),
            ({"worker_stabilization_timeout_seconds": 421}, "recovery-safe maximum"),
            (
                {"worker_stabilization_timeout_seconds": 5, "poll_seconds": 10},
                "poll interval must not exceed the worker",
            ),
            ({"timeout_seconds": 181}, "stage timeout"),
            ({"web_recovery_timeout_seconds": True}, "positive integers"),
            ({"web_recovery_timeout_seconds": 0}, "positive integers"),
            ({"web_recovery_timeout_seconds": -1}, "positive integers"),
            ({"web_recovery_timeout_seconds": "bad"}, "positive integers"),
            ({"web_recovery_timeout_seconds": 241}, "recovery-safe maximum"),
            (
                {"web_recovery_timeout_seconds": 5, "poll_seconds": 10},
                "poll interval must not exceed the web recovery",
            ),
            ({"worker_recovery_timeout_seconds": True}, "positive integers"),
            ({"worker_recovery_timeout_seconds": 0}, "positive integers"),
            ({"worker_recovery_timeout_seconds": -1}, "positive integers"),
            ({"worker_recovery_timeout_seconds": "bad"}, "positive integers"),
            ({"worker_recovery_timeout_seconds": 421}, "recovery-safe maximum"),
            (
                {"worker_recovery_timeout_seconds": 5, "poll_seconds": 10},
                "poll interval must not exceed the worker recovery",
            ),
            ({"recovery_phase_timeout_seconds": True}, "positive integers"),
            ({"recovery_phase_timeout_seconds": 0}, "positive integers"),
            ({"recovery_phase_timeout_seconds": -1}, "positive integers"),
            ({"recovery_phase_timeout_seconds": "bad"}, "positive integers"),
            ({"recovery_phase_timeout_seconds": 721}, "recovery-safe maximum"),
            ({"recovery_phase_timeout_seconds": 419}, "cannot contain"),
        )
        for overrides, message in cases:
            with (
                self.subTest(overrides=overrides),
                self.assertRaisesMessage(ReleaseContractError, message),
            ):
                self.build_config(**overrides)

    def test_typed_config_rejects_invalid_forward_and_recovery_timeout_values(self) -> None:
        values = self.namespace().__dict__
        config_values = {
            "region": values["region"],
            "cluster_arn": values["cluster_arn"],
            "web_target_group_arn": values["web_target_group_arn"],
            "service_names": {"web": "web", "worker": "worker"},
            "task_families": {"web": "web", "worker": "worker", "migration": "migration"},
            "container_names": {
                "web": "web",
                "worker": "worker",
                "migration": "migration",
            },
            "task_role_arn": values["task_role_arn"],
            "execution_role_arn": values["execution_role_arn"],
            "subnet_ids": values["subnet_id"],
            "security_group_ids": values["security_group_id"],
            "assign_public_ip": values["assign_public_ip"],
            "base_url": values["base_url"],
            "screenshot_directory": values["screenshot_directory"],
        }
        cases = (
            ({"web_stabilization_timeout_seconds": True}, "positive integers"),
            ({"web_stabilization_timeout_seconds": "bad"}, "positive integers"),
            ({"web_stabilization_timeout_seconds": 0}, "positive integers"),
            ({"web_stabilization_timeout_seconds": -1}, "positive integers"),
            ({"web_stabilization_timeout_seconds": 241}, "recovery-safe maximum"),
            (
                {"web_stabilization_timeout_seconds": 5, "poll_seconds": 10},
                "poll interval must not exceed the web",
            ),
            ({"web_recovery_timeout_seconds": True}, "positive integers"),
            ({"web_recovery_timeout_seconds": "bad"}, "positive integers"),
            ({"web_recovery_timeout_seconds": 0}, "positive integers"),
            ({"web_recovery_timeout_seconds": -1}, "positive integers"),
            ({"web_recovery_timeout_seconds": 241}, "recovery-safe maximum"),
            (
                {"web_recovery_timeout_seconds": 5, "poll_seconds": 10},
                "poll interval must not exceed the web recovery",
            ),
            ({"worker_recovery_timeout_seconds": True}, "positive integers"),
            ({"worker_recovery_timeout_seconds": "bad"}, "positive integers"),
            ({"worker_recovery_timeout_seconds": 0}, "positive integers"),
            ({"worker_recovery_timeout_seconds": -1}, "positive integers"),
            ({"worker_recovery_timeout_seconds": 421}, "recovery-safe maximum"),
            ({"recovery_phase_timeout_seconds": True}, "positive integers"),
            ({"recovery_phase_timeout_seconds": "bad"}, "positive integers"),
            ({"recovery_phase_timeout_seconds": 0}, "positive integers"),
            ({"recovery_phase_timeout_seconds": -1}, "positive integers"),
            ({"recovery_phase_timeout_seconds": 721}, "recovery-safe maximum"),
            ({"recovery_phase_timeout_seconds": 419}, "cannot contain"),
        )
        for overrides, message in cases:
            with (
                self.subTest(overrides=overrides),
                self.assertRaisesMessage(ReleaseContractError, message),
            ):
                AwsReleaseConfig(**(config_values | overrides))  # type: ignore[arg-type]

    def test_real_cli_parser_rejects_malformed_web_timeout(self) -> None:
        runtime_arguments = [
            "--region",
            "eu-west-1",
            "--cluster-arn",
            "cluster",
            "--web-target-group-arn",
            "target-group",
            "--web-service-name",
            "web",
            "--worker-service-name",
            "worker",
            "--web-family",
            "web",
            "--worker-family",
            "worker",
            "--migration-family",
            "migration",
            "--web-container-name",
            "web",
            "--worker-container-name",
            "worker",
            "--migration-container-name",
            "migration",
            "--task-role-arn",
            "task-role",
            "--execution-role-arn",
            "execution-role",
            "--subnet-id",
            "subnet-1",
            "--security-group-id",
            "sg-1",
            "--assign-public-ip",
            "true",
            "--web-stabilization-timeout-seconds",
            "malformed",
            "--repository-uri",
            "repository",
            "--expected-web-count",
            "1",
            "--expected-worker-count",
            "1",
            "--release-record-path",
            ".tmp/release.json",
        ]
        with self.assertRaises(SystemExit):
            deployment_cli.build_parser().parse_args(["capture-current", *runtime_arguments])


class FakeMigrationEcs:
    def __init__(self, run_response, task_response) -> None:  # type: ignore[no-untyped-def]
        self.run_response = run_response
        self.task_response = task_response
        self.stopped: list[str] = []
        self.run_arguments: list[dict[str, object]] = []
        self.describe_index = 0

    def run_task(self, **kwargs):  # type: ignore[no-untyped-def]
        self.run_arguments.append(kwargs)
        return self.run_response

    def describe_tasks(self, **kwargs):  # type: ignore[no-untyped-def]
        del kwargs
        if isinstance(self.task_response, list):
            response = self.task_response[min(self.describe_index, len(self.task_response) - 1)]
            self.describe_index += 1
            if isinstance(response, Exception):
                raise response
            return response
        return self.task_response

    def stop_task(self, **kwargs):  # type: ignore[no-untyped-def]
        self.stopped.append(kwargs["task"])
        return {}


class MigrationTaskContractTests(SimpleTestCase):
    def gateway(self, ecs: FakeMigrationEcs, *, timeout: int = 1) -> AwsReleaseGateway:
        gateway = AwsReleaseGateway.__new__(AwsReleaseGateway)
        gateway.config = AwsReleaseConfig(
            region="eu-west-1",
            cluster_arn="arn:aws:ecs:eu-west-1:817685572750:cluster/website",
            web_target_group_arn=(
                "arn:aws:elasticloadbalancing:eu-west-1:817685572750:targetgroup/web/abc"
            ),
            service_names={"web": "web", "worker": "worker"},
            task_families={"web": "web", "worker": "worker", "migration": "migration"},
            container_names={"web": "web", "worker": "worker", "migration": "migration"},
            task_role_arn="arn:aws:iam::817685572750:role/task",
            execution_role_arn="arn:aws:iam::817685572750:role/execution",
            subnet_ids=["subnet-1"],
            security_group_ids=["sg-1"],
            assign_public_ip=True,
            base_url=SELECTED_TARGET.origin,
            screenshot_directory=Path(".tmp/deployed-smoke"),
            timeout_seconds=timeout,
            poll_seconds=1,
        )
        gateway.ecs = ecs
        return gateway

    def test_launch_failure_missing_exit_and_nonzero_exit_fail_closed(self) -> None:
        cases = (
            (
                FakeMigrationEcs({"failures": [{"reason": "denied"}], "tasks": []}, {}),
                "launch failed",
            ),
            (
                FakeMigrationEcs(
                    {"failures": [], "tasks": [{"taskArn": "task-1"}]},
                    {
                        "failures": [],
                        "tasks": [
                            {
                                "lastStatus": "STOPPED",
                                "containers": [{"name": "migration"}],
                            }
                        ],
                    },
                ),
                "without an essential exit code",
            ),
            (
                FakeMigrationEcs(
                    {"failures": [], "tasks": [{"taskArn": "task-1"}]},
                    {
                        "failures": [],
                        "tasks": [
                            {
                                "lastStatus": "STOPPED",
                                "containers": [{"name": "migration", "exitCode": 2}],
                            }
                        ],
                    },
                ),
                "exited nonzero (2)",
            ),
        )
        for ecs, message in cases:
            with (
                self.subTest(message=message),
                self.assertRaisesMessage(ReleaseContractError, message),
            ):
                self.gateway(ecs).run_migration("migration:2")

    def test_timeout_stops_the_exact_task_and_missing_task_fails(self) -> None:
        timeout_ecs = FakeMigrationEcs(
            {"failures": [], "tasks": [{"taskArn": "task-timeout"}]},
            [
                {
                    "failures": [],
                    "tasks": [
                        {"taskArn": "task-timeout", "lastStatus": "STOPPED", "containers": []}
                    ],
                }
            ],
        )
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=[0, 2, 2, 2]),
            self.assertRaisesMessage(ReleaseContractError, "timed out; exact task is STOPPED"),
        ):
            self.gateway(timeout_ecs).run_migration("migration:2")
        self.assertEqual(timeout_ecs.stopped, ["task-timeout"])

        missing_ecs = FakeMigrationEcs(
            {"failures": [], "tasks": [{"taskArn": "task-missing"}]},
            [
                {"failures": [{"reason": "missing"}], "tasks": []},
                {
                    "failures": [],
                    "tasks": [
                        {"taskArn": "task-missing", "lastStatus": "STOPPED", "containers": []}
                    ],
                },
            ],
        )
        with self.assertRaisesMessage(ReleaseContractError, "observation failed"):
            self.gateway(missing_ecs).run_migration("migration:2")

    def test_timeout_and_observation_error_wait_for_exact_task_to_stop(self) -> None:
        stopped = {
            "failures": [],
            "tasks": [{"taskArn": "task-slow", "lastStatus": "STOPPED", "containers": []}],
        }
        initial_observations: tuple[object, ...] = (
            {"failures": [], "tasks": []},
            RuntimeError("sentinel-secret-must-not-leak"),
        )
        for initial in initial_observations:
            ecs = FakeMigrationEcs(
                {"failures": [], "tasks": [{"taskArn": "task-slow"}]},
                [
                    initial,
                    {
                        "failures": [],
                        "tasks": [
                            {
                                "taskArn": "task-slow",
                                "lastStatus": "RUNNING",
                                "containers": [],
                            }
                        ],
                    },
                    stopped,
                ],
            )
            with (
                self.subTest(initial=type(initial).__name__),
                patch("deploy.aws_gateway.time.sleep"),
                self.assertRaisesMessage(ReleaseContractError, "exact task is STOPPED") as caught,
            ):
                self.gateway(ecs, timeout=10).run_migration("migration:2")
            self.assertEqual(ecs.stopped, ["task-slow"])
            self.assertEqual(ecs.describe_index, 3)
            self.assertNotIn("sentinel-secret-must-not-leak", str(caught.exception))

    def test_zero_exit_is_the_only_success(self) -> None:
        ecs = FakeMigrationEcs(
            {"failures": [], "tasks": [{"taskArn": "task-ok"}]},
            {
                "failures": [],
                "tasks": [
                    {
                        "lastStatus": "STOPPED",
                        "containers": [{"name": "migration", "exitCode": 0}],
                    }
                ],
            },
        )
        self.gateway(ecs).run_migration("migration:2")
        self.assertEqual(ecs.stopped, [])
        self.assertNotIn("overrides", ecs.run_arguments[0])

    def test_controlled_failure_uses_only_the_exact_nonsecret_command_override(self) -> None:
        self.assertEqual(
            CONTROLLED_MIGRATION_FAILURE_COMMAND,
            ["__dtc_controlled_migration_failure__"],
        )
        ecs = FakeMigrationEcs(
            {"failures": [], "tasks": [{"taskArn": "task-injected"}]},
            {
                "failures": [],
                "tasks": [
                    {
                        "lastStatus": "STOPPED",
                        "containers": [{"name": "migration", "exitCode": 97}],
                    }
                ],
            },
        )

        with self.assertRaisesMessage(ReleaseContractError, "exited nonzero (97)"):
            self.gateway(ecs).run_migration(
                "arn:aws:ecs:eu-west-1:817685572750:task-definition/migration:2",
                inject_controlled_failure=True,
            )

        self.assertEqual(
            ecs.run_arguments[0]["taskDefinition"],
            "arn:aws:ecs:eu-west-1:817685572750:task-definition/migration:2",
        )
        self.assertEqual(
            ecs.run_arguments[0]["overrides"],
            {
                "containerOverrides": [
                    {
                        "name": "migration",
                        "command": CONTROLLED_MIGRATION_FAILURE_COMMAND,
                    }
                ]
            },
        )
        self.assertNotIn("environment", str(ecs.run_arguments[0]["overrides"]))

    def test_managed_prior_requires_exact_tags_and_normalized_service_pair(self) -> None:
        gateway = self.gateway(FakeMigrationEcs({}, {}))
        source_sha = "a" * 40
        image_digest = f"sha256:{'a' * 64}"
        repository = SELECTED_TARGET.ecr_repository_uri
        version = f"20260809-143205-{source_sha[:7]}"
        identity = ReleaseIdentity(source_sha, image_digest, repository, version)
        config = TaskDefinitionConfig(
            families=gateway.config.task_families,
            container_names=gateway.config.container_names,
            task_role_arn=gateway.config.task_role_arn,
            execution_role_arn=gateway.config.execution_role_arn,
        )
        source_tasks = {}
        for workload in ("web", "worker", "migration"):
            source_tasks[workload] = {
                "family": workload,
                "taskRoleArn": gateway.config.task_role_arn,
                "executionRoleArn": gateway.config.execution_role_arn,
                "networkMode": "awsvpc",
                "requiresCompatibilities": ["FARGATE"],
                "runtimePlatform": {
                    "cpuArchitecture": SELECTED_TARGET.task_cpu_architecture,
                    "operatingSystemFamily": "LINUX",
                },
                "cpu": "256",
                "memory": "512",
                "containerDefinitions": [
                    {
                        "name": workload,
                        "image": f"{repository}@{image_digest}",
                        "environment": [
                            {"name": "APP_VERSION", "value": source_sha},
                            *[
                                {"name": name, "value": value}
                                for name, value in FIXED_NONSECRET_ENVIRONMENT.items()
                            ],
                        ],
                        "secrets": [
                            {
                                "name": "DATABASE_URL",
                                "valueFrom": DATABASE_SECRET_ARN,
                            },
                            {
                                "name": "DJANGO_SECRET_KEY",
                                "valueFrom": DJANGO_SECRET_ARN,
                            },
                        ],
                    }
                ],
            }
        normalized = build_task_definitions(source_tasks, identity, config)
        tasks = {workload: normalized[workload] for workload in ("web", "worker")}
        for task in tasks.values():
            task["status"] = "ACTIVE"
        prefix = "arn:aws:ecs:eu-west-1:817685572750:task-definition"
        references = {workload: f"{prefix}/{workload}:4" for workload in ("web", "worker")}
        pair = ActiveServicePair(
            source_sha=source_sha,
            image_digest=image_digest,
            web_task_definition_arn=references["web"],
            worker_task_definition_arn=references["worker"],
            web_desired_count=1,
            worker_desired_count=1,
            version=version,
        )
        exact_tags = [
            {"key": "ReleaseManager", "value": "DataTalksClub/website"},
            {"key": "Project", "value": SELECTED_TARGET.resource_project_tag},
            {"key": "Environment", "value": SELECTED_TARGET.resource_environment_tag},
        ]
        responses = {
            reference: (tasks[workload], exact_tags) for workload, reference in references.items()
        }
        gateway._task_definition_with_tags = Mock(  # type: ignore[method-assign]
            side_effect=lambda reference: responses[reference]
        )
        gateway.verify_active_service_pair(pair, identity)

        responses[references["worker"]] = (
            tasks["worker"],
            [{"key": "ReleaseManager", "value": "another-controller"}],
        )
        with self.assertRaisesMessage(ReleaseContractError, "management tags differ"):
            gateway.verify_active_service_pair(pair, identity)

        responses[references["worker"]] = (tasks["worker"] | {"status": "INACTIVE"}, exact_tags)
        with self.assertRaisesMessage(ReleaseContractError, "not ACTIVE"):
            gateway.verify_active_service_pair(pair, identity)

    def test_active_image_proof_binds_full_sha_tag_to_exact_digest(self) -> None:
        gateway = self.gateway(FakeMigrationEcs({}, {}))
        gateway.ecr = Mock()
        source_sha = "a" * 40
        image_digest = f"sha256:{'a' * 64}"
        version = f"20260809-143205-{source_sha[:7]}"
        identity = ReleaseIdentity(
            source_sha,
            image_digest,
            SELECTED_TARGET.ecr_repository_uri,
            version,
        )
        gateway.ecr.describe_images.side_effect = [
            {"imageDetails": [{"imageDigest": image_digest}]},
            {"imageDetails": [{"imageDigest": image_digest}]},
            {"imageDetails": [{"imageDigest": image_digest}]},
        ]
        gateway.ecr.batch_get_image.return_value = {
            "failures": [],
            "images": [
                {
                    "imageId": {"imageDigest": image_digest},
                    "imageManifest": "{}",
                }
            ],
        }
        gateway.verify_image_digest_exists(identity)
        self.assertEqual(
            gateway.ecr.describe_images.call_args_list[0].kwargs["imageIds"],
            [{"imageTag": source_sha}],
        )

        gateway.ecr.describe_images.reset_mock(side_effect=True)
        gateway.ecr.describe_images.return_value = {
            "imageDetails": [{"imageDigest": f"sha256:{'b' * 64}"}]
        }
        with self.assertRaisesMessage(ReleaseContractError, "source SHA tag"):
            gateway.verify_image_digest_exists(identity)

    def test_active_image_proof_uses_exact_sha_fallback_for_manifest_lookup(self) -> None:
        gateway = self.gateway(FakeMigrationEcs({}, {}))
        gateway.ecr = Mock()
        source_sha = "a" * 40
        image_digest = f"sha256:{'a' * 64}"
        identity = ReleaseIdentity(
            source_sha,
            image_digest,
            SELECTED_TARGET.ecr_repository_uri,
            f"20260809-143205-{source_sha[:7]}",
        )
        gateway.ecr.describe_images.side_effect = [
            {"imageDetails": [{"imageDigest": image_digest}]},
            {"imageDetails": [{"imageDigest": image_digest}]},
            {"imageDetails": [{"imageDigest": image_digest}]},
        ]
        gateway.ecr.batch_get_image.side_effect = [
            {
                "failures": [{"failureCode": "ImageNotFound"}],
                "images": [],
            },
            {
                "failures": [],
                "images": [
                    {
                        "imageId": {
                            "imageDigest": image_digest,
                            "imageTag": source_sha,
                        },
                        "imageManifest": "{}",
                    }
                ],
            },
        ]

        gateway.verify_image_digest_exists(identity)

        self.assertEqual(
            [call.kwargs["imageIds"] for call in gateway.ecr.batch_get_image.call_args_list],
            [
                [{"imageDigest": image_digest}],
                [{"imageTag": source_sha}],
            ],
        )

    def test_active_image_manifest_fallback_remains_fail_closed(self) -> None:
        source_sha = "a" * 40
        image_digest = f"sha256:{'a' * 64}"
        identity = ReleaseIdentity(
            source_sha,
            image_digest,
            SELECTED_TARGET.ecr_repository_uri,
            f"20260809-143205-{source_sha[:7]}",
        )
        malformed_failure_values: tuple[object, ...] = ({}, None, "", 0, False)
        invalid_fallbacks = (
            *(
                {
                    "failures": malformed_failures,
                    "images": [
                        {
                            "imageId": {"imageDigest": image_digest},
                            "imageManifest": "{}",
                        }
                    ],
                }
                for malformed_failures in malformed_failure_values
            ),
            {
                "failures": [],
                "images": [
                    {
                        "imageId": {"imageDigest": f"sha256:{'b' * 64}"},
                        "imageManifest": "{}",
                    }
                ],
            },
            {
                "failures": [{"failureCode": "ImageNotFound"}],
                "images": [],
            },
            {
                "failures": [],
                "images": [{"imageId": {"imageDigest": image_digest}}],
            },
            {
                "failures": [],
                "images": [
                    {
                        "imageId": {"imageDigest": image_digest},
                        "imageManifest": "   ",
                    }
                ],
            },
            {
                "failures": [],
                "images": [
                    {
                        "imageId": {"imageDigest": image_digest},
                        "imageManifest": "{}",
                    },
                    {
                        "imageId": {"imageDigest": image_digest},
                        "imageManifest": "{}",
                    },
                ],
            },
        )
        unusable_digest_lookup = {
            "failures": [{"failureCode": "ImageNotFound"}],
            "images": [],
        }

        for fallback in invalid_fallbacks:
            gateway = self.gateway(FakeMigrationEcs({}, {}))
            gateway.ecr = Mock()
            gateway.ecr.describe_images.side_effect = [
                {"imageDetails": [{"imageDigest": image_digest}]},
                {"imageDetails": [{"imageDigest": image_digest}]},
                {"imageDetails": [{"imageDigest": image_digest}]},
            ]
            gateway.ecr.batch_get_image.side_effect = [
                unusable_digest_lookup,
                fallback,
            ]

            with (
                self.subTest(fallback=fallback),
                self.assertRaisesMessage(
                    ReleaseContractError,
                    "active image manifest is missing",
                ),
            ):
                gateway.verify_image_digest_exists(identity)

    def test_public_health_polls_until_exact_readiness_or_timeout(self) -> None:
        gateway = self.gateway(FakeMigrationEcs({}, {}))
        source_sha = "a" * 40
        identity = ReleaseIdentity(
            source_sha,
            f"sha256:{'a' * 64}",
            SELECTED_TARGET.ecr_repository_uri,
            f"20260809-143205-{source_sha[:7]}",
        )
        gateway._service = Mock(return_value={"desiredCount": 1})  # type: ignore[method-assign]
        gateway.elbv2 = Mock()
        gateway.elbv2.describe_target_health.return_value = {
            "TargetHealthDescriptions": [{"TargetHealth": {"State": "healthy"}}]
        }
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=[0] * 8),
            patch("deploy.aws_gateway.time.sleep"),
            patch(
                "deploy.aws_gateway.verify_health",
                side_effect=[ReleaseContractError("not ready"), None],
            ) as health,
        ):
            gateway.verify_public_web(identity)
        self.assertEqual(health.call_count, 2)

        gateway.elbv2.describe_target_health.return_value = {
            "TargetHealthDescriptions": [{"TargetHealth": {"State": "initial"}}]
        }
        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=[0, 0, 0, 0, 0, 181]),
            patch("deploy.aws_gateway.time.sleep"),
            self.assertRaisesMessage(ReleaseContractError, "ALB target readiness"),
        ):
            gateway.verify_public_web(identity)

    def test_schema1_public_recovery_uses_only_the_legacy_health_contract(self) -> None:
        gateway = self.gateway(FakeMigrationEcs({}, {}))
        source_sha = "a" * 40
        identity = ReleaseIdentity.legacy(
            source_sha,
            f"sha256:{'a' * 64}",
            SELECTED_TARGET.ecr_repository_uri,
        )
        gateway._service = Mock(return_value={"desiredCount": 1})  # type: ignore[method-assign]
        gateway.elbv2 = Mock()
        gateway.elbv2.describe_target_health.return_value = {
            "TargetHealthDescriptions": [{"TargetHealth": {"State": "healthy"}}]
        }

        with (
            patch("deploy.aws_gateway.time.monotonic", side_effect=[0] * 8),
            patch("deploy.aws_gateway.verify_legacy_health") as legacy_health,
            patch("deploy.aws_gateway.verify_health") as schema2_health,
        ):
            gateway.verify_public_web(identity)

        legacy_health.assert_called_once_with(gateway.config.base_url, source_sha)
        schema2_health.assert_not_called()
