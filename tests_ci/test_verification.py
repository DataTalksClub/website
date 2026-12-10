from __future__ import annotations

import os
import platform
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ci.evidence import build_envelope, environment_fingerprint, environment_matches_plan
from ci.ownership import sha256_json
from ci.selection import ChangeRecord, classify_records
from ci.verification import (
    REVIEWED_ARCHITECTURES,
    REVIEWED_RUNNER_IMAGES,
    VerificationError,
    _read_screenshot_metadata,
    _record_machine_output,
    build_plan,
    build_scheduled_state_envelope,
    create_report,
    materialize_reused_evidence,
    read_worktree_change_records,
    report_summary,
    repository_state,
    validate_plan,
    validate_report,
)
from deploy.deployment_targets import CPU_ARCHITECTURES
from tests_ci.helpers import component_output, repository_with_change, selection_for

NOW = datetime(2026, 8, 9, 12, tzinfo=UTC)


def test_screenshot_recorder_reports_missing_machine_output_without_fabricating_it(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "screenshots.json"

    with pytest.raises(
        VerificationError,
        match=r"screenshot capture failed before evidence recording: machine output is missing",
    ):
        _read_screenshot_metadata(missing)

    assert not missing.exists()


def test_screenshot_recorder_reports_unreadable_machine_output(tmp_path: Path) -> None:
    output = tmp_path / "screenshots.json"
    output.write_text("not json", encoding="utf-8")

    with pytest.raises(
        VerificationError,
        match=r"screenshot capture produced unreadable machine output",
    ):
        _read_screenshot_metadata(output)


def test_screenshot_machine_output_failure_is_wrapped_without_swallowing_other_components(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def missing_output(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise FileNotFoundError(tmp_path / "screenshots.json")

    monkeypatch.setattr("ci.verification.machine_output_claim", missing_output)

    with pytest.raises(
        VerificationError,
        match=r"screenshot capture failed before evidence recording: machine output is missing",
    ):
        _record_machine_output(
            tmp_path / "screenshots.json",
            root=tmp_path,
            component="screenshots",
            plan={},
            result="failure",
        )

    with pytest.raises(FileNotFoundError):
        _record_machine_output(
            tmp_path / "playwright-output.log",
            root=tmp_path,
            component="playwright",
            plan={},
            result="failure",
        )


def make_plan(tmp_path: Path, changed: dict[str, str]):
    repository, base, head = repository_with_change(tmp_path, changed)
    paths = tuple(changed)
    selection, records = selection_for(paths, base=base, head=head)
    return repository, build_plan(
        repository=repository,
        repository_id="DataTalksClub/website",
        base=base,
        head=head,
        selection=selection,
        records=records,
        now=NOW,
    )


def scheduled_state_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    planned_image: tuple[str, str] = ("ubuntu24", "20260801.1"),
    actual_image: tuple[str, str] | None = None,
):
    monkeypatch.setenv("ImageOS", planned_image[0])
    monkeypatch.setenv("ImageVersion", planned_image[1])
    repository, plan = make_plan(tmp_path, {"api/service.py": "changed\n"})
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    origin = {"issue": 143, "kind": "local", "producer_role": "engineer", "worktree": "143"}
    for component, item in plan["components"].items():
        if item["disposition"] != "rerun":
            continue
        records, output = component_output(evidence, plan, component)
        envelope = build_envelope(
            plan=plan,
            component=component,
            result="success",
            origin=origin,
            command=item["command"],
            execution_environment=item["environment"],
            artifacts=records,
            machine_output=output,
            completed_at=NOW,
        )
        (evidence / f"{component}-evidence.json").write_text(
            __import__("json").dumps(envelope, sort_keys=True), encoding="utf-8"
        )
    report = create_report(plan=plan, result_directory=evidence, phase="engineer")
    if actual_image is not None:
        monkeypatch.setenv("ImageOS", actual_image[0])
        monkeypatch.setenv("ImageVersion", actual_image[1])
    state = repository_state(repository, plan["head"])
    return plan, report, state


def test_single_app_plan_reruns_affected_closure_and_preserves_baseline_without_evidence(
    tmp_path: Path,
) -> None:
    _repository, plan = make_plan(tmp_path, {"courses/service.py": "changed\n"})
    assert plan["profile"] == "focused"
    assert plan["test_labels"] == [
        "accounts",
        "api",
        "content.tests",
        "content_sync",
        "core",
        "courses",
        "event_qna",
        "event_registrants",
        "events",
        "management_api",
        "slack_access",
        "studio",
        "studio_courses",
        "surveys",
    ]
    assert plan["components"]["django"]["disposition"] == "rerun"
    assert plan["components"]["quality"]["disposition"] == "rerun"
    assert plan["components"]["playwright"]["disposition"] == "rerun"
    assert plan["components"]["container"]["disposition"] == "rerun"
    assert plan["components"]["screenshots"]["disposition"] == "not_applicable"


@pytest.mark.parametrize(
    ("changed", "reason"),
    [
        ({"api/templates/api/page.html": "changed\n"}, "render_impact"),
        ({"accounts/services.py": "changed\n"}, "auth_security_privacy"),
        ({"api/migrations/0002_x.py": "changed\n"}, "schema_migration"),
        ({"tests_ci/test_new.py": "changed\n"}, "test_infrastructure"),
        ({"new_app/module.py": "changed\n"}, "unknown_impact"),
    ],
)
def test_force_full_matrix_is_fresh_and_fail_closed(
    tmp_path: Path, changed: dict[str, str], reason: str
) -> None:
    _repository, plan = make_plan(tmp_path, changed)
    assert plan["profile"] == "full"
    assert plan["reason"] == reason
    for component in ("container", "django", "playwright", "quality"):
        assert plan["components"][component]["disposition"] == "rerun"
    if reason == "render_impact":
        assert plan["browser_profile"] == "full"
        assert plan["components"]["screenshots"]["disposition"] == "rerun"


def test_full_profile_distinguishes_push_and_scheduled_django_commands(
    tmp_path: Path,
) -> None:
    repository, base, head = repository_with_change(
        tmp_path,
        {"api/templates/api/page.html": "changed\n"},
    )
    selection, records = selection_for(("api/templates/api/page.html",), base=base, head=head)
    common = {
        "repository": repository,
        "repository_id": "DataTalksClub/website",
        "base": base,
        "head": head,
        "selection": selection,
        "records": records,
        "now": NOW,
    }

    push_plan = build_plan(**common)
    scheduled_plan = build_plan(**common, full_django_command="scripts/ci.py test")

    assert push_plan["components"]["django"]["command"] == "scripts/ci.py test-django-full"
    assert scheduled_plan["components"]["django"]["command"] == "scripts/ci.py test"


def test_cross_app_and_test_rename_or_delete_force_full(tmp_path: Path) -> None:
    repository, base, head = repository_with_change(
        tmp_path,
        {"api/service.py": "changed\n", "studio/service.py": "changed\n"},
    )
    records = (
        ChangeRecord("M", ("api/service.py",)),
        ChangeRecord("M", ("studio/service.py",)),
    )
    selection = classify_records(records, event="push", base=base, head=head)
    plan = build_plan(
        repository=repository,
        repository_id="DataTalksClub/website",
        base=base,
        head=head,
        selection=selection,
        records=records,
        now=NOW,
    )
    assert plan["reason"] == "cross_application"

    renamed = (ChangeRecord("R100", ("api/tests/test_old.py", "api/tests/test_new.py")),)
    plan = build_plan(
        repository=repository,
        repository_id="DataTalksClub/website",
        base=base,
        head=head,
        selection=selection,
        records=renamed,
        now=NOW,
    )
    assert plan["profile"] == "full"
    assert "test_infrastructure" in plan["risk_flags"]


def test_prose_only_docs_are_explicitly_not_applicable(tmp_path: Path) -> None:
    _repository, plan = make_plan(tmp_path, {"README.md": "changed\n"})
    assert plan["profile"] == "documentation"
    assert plan["reason"] == "documentation_only"
    assert plan["components"]["selector"]["disposition"] == "rerun"
    for component in (
        "container",
        "django",
        "playwright",
        "quality",
        "screenshots",
    ):
        assert plan["components"][component]["disposition"] == "not_applicable"


@pytest.mark.parametrize(
    "path",
    [
        "api/views.py",
        "api/urls.py",
        "api/context_processors.py",
        "courses/views/registration.py",
        "courses/views/registration_confirmation.py",
        "accounts/views/account_settings.py",
    ],
)
def test_data_shape_and_navigation_changes_require_core_browser_and_screenshots(
    tmp_path: Path, path: str
) -> None:
    _repository, plan = make_plan(tmp_path, {path: "changed\n"})
    assert plan["profile"] == "full"
    assert plan["reason"] == "render_impact"
    assert plan["browser_profile"] == "core"
    assert plan["components"]["playwright"]["disposition"] == "rerun"
    assert plan["components"]["screenshots"]["disposition"] == "rerun"
    for component in ("playwright", "screenshots"):
        assert path in {
            entry["path"] for entry in plan["components"][component]["inputs"]["manifest"]
        }


def test_ci_render_plan_fails_closed_without_screenshot_evidence(tmp_path: Path) -> None:
    _repository, plan = make_plan(tmp_path, {"api/templates/api/page.html": "changed\n"})
    report = create_report(plan=plan, phase="ci")
    screenshot_entry = next(
        entry for entry in report["buckets"]["skipped"] if entry["component"] == "screenshots"
    )
    assert report["verdict"] == "failure"
    assert screenshot_entry["reason"] == "required_result_missing"


def test_screenshot_routes_are_derived_from_impacted_graph_nodes(tmp_path: Path) -> None:
    _repository, course_plan = make_plan(
        tmp_path, {"courses/templates/courses/catalog.html": "changed\n"}
    )
    assert {
        (capture["route"], capture["route_state"])
        for capture in course_plan["render"]["required_captures"]
    } == {("/courses", "courses")}
    assert {capture["viewport"] for capture in course_plan["render"]["required_captures"]} == {
        "desktop",
        "mobile",
    }


def test_empty_canonical_diff_uses_shared_planner_and_fails_closed_to_full(
    tmp_path: Path,
) -> None:
    repository, _base, head = repository_with_change(tmp_path, {"README.md": "changed\n"})
    selection = classify_records((), event="push", base=head, head=head)
    plan = build_plan(
        repository=repository,
        repository_id="DataTalksClub/website",
        base=head,
        head=head,
        selection=selection,
        now=NOW,
    )
    assert plan["profile"] == "full"
    assert plan["reason"] == "diff_empty"
    assert plan["changed_paths"] == []
    assert plan["components"]["playwright"]["command"] == "scripts/ci.py test-playwright"


def test_worktree_ci_records_keep_smoke_playwright_on_empty_committed_range(
    tmp_path: Path,
) -> None:
    repository, _base, head = repository_with_change(tmp_path, {"ci/classifier.py": "changed\n"})
    selection = classify_records((), event="push", base=head, head=head)
    records = (ChangeRecord("M", ("ci/classifier.py",)),)
    plan = build_plan(
        repository=repository,
        repository_id="DataTalksClub/website",
        base=head,
        head=head,
        selection=selection,
        records=records,
        now=NOW,
    )
    assert selection["reason"] == "diff_empty"
    assert plan["direct_nodes"]
    assert plan["render"]["impact"] is False
    assert plan["browser_profile"] == "smoke"
    assert plan["components"]["playwright"]["command"] == "scripts/ci.py test-playwright-smoke"
    assert plan["profile"] == "full"
    assert plan["reason"] == "test_infrastructure"


def test_large_value_only_content_selects_focused_digest_exhaustive_verification(
    tmp_path: Path,
) -> None:
    records = [
        {"id": f"course-{index}", "title": f"Course {index}", "url": f"/courses/{index}"}
        for index in range(10_000)
    ]
    body = __import__("json").dumps(records)
    # The path only has to be owned by some application node; "data/" was
    # that node until D1.2cb deleted the app.
    _repository, plan = make_plan(tmp_path, {"api/catalog.json": body})
    assert plan["profile"] == "focused"
    assert plan["browser_profile"] == "smoke"
    assert plan["components"]["django"]["disposition"] == "rerun"
    assert plan["components"]["screenshots"]["disposition"] == "not_applicable"
    manifest_entry = next(
        entry
        for entry in plan["components"]["django"]["inputs"]["manifest"]
        if entry["path"] == "api/catalog.json"
    )
    assert len(manifest_entry["object_id"]) == 40  # Exact Git blob identity covers the whole value.


def test_exact_evidence_reuses_only_unaffected_components(tmp_path: Path) -> None:
    repository, plan = make_plan(tmp_path, {"api/service.py": "changed\n"})
    root = tmp_path / "evidence"
    root.mkdir()
    origin = {"issue": 113, "kind": "local", "producer_role": "tester", "worktree": "qa"}
    for component in ("container", "playwright"):
        records, output = component_output(root, plan, component)
        envelope = build_envelope(
            plan=plan,
            component=component,
            result="success",
            origin=origin,
            command=plan["components"][component]["command"],
            execution_environment=plan["components"][component]["environment"],
            artifacts=records,
            machine_output=output,
            completed_at=NOW,
        )
        (root / f"{component}.json").write_text(
            __import__("json").dumps(envelope, sort_keys=True), encoding="utf-8"
        )
    selection, records = selection_for(("api/service.py",), base=plan["base"], head=plan["head"])
    reused = build_plan(
        repository=repository,
        repository_id="DataTalksClub/website",
        base=plan["base"],
        head=plan["head"],
        selection=selection,
        records=records,
        evidence_directory=root,
        consumer="tester",
        now=NOW,
    )
    assert reused["components"]["container"]["disposition"] == "reused"
    assert reused["components"]["playwright"]["disposition"] == "reused"
    assert reused["components"]["django"]["disposition"] == "rerun"
    assert reused["components"]["quality"]["disposition"] == "rerun"
    materialized = tmp_path / "materialized"
    assert (
        materialize_reused_evidence(
            plan=reused,
            evidence_directory=root,
            output_directory=materialized,
        )
        == 2
    )
    assert (materialized / "container" / "container-evidence.json").is_file()
    assert (materialized / "container" / "container-output.log").is_file()


def test_release_plan_never_reuses_container_without_exact_candidate_image(
    tmp_path: Path,
) -> None:
    repository, plan = make_plan(tmp_path, {"api/service.py": "changed\n"})
    selection, records = selection_for(("api/service.py",), base=plan["base"], head=plan["head"])
    release_plan = build_plan(
        repository=repository,
        repository_id="DataTalksClub/website",
        base=plan["base"],
        head=plan["head"],
        selection=selection,
        records=records,
        now=NOW,
        release_requires_image=True,
    )
    assert release_plan["release_requires_image"] is True
    assert release_plan["components"]["container"]["disposition"] == "rerun"
    assert release_plan["components"]["container"]["reason"] == "exact_release_image_required"


def test_report_buckets_are_exhaustive_disjoint_and_required_skips_fail(tmp_path: Path) -> None:
    _repository, plan = make_plan(tmp_path, {"README.md": "changed\n"})
    report = create_report(plan=plan, phase="engineer")
    assert report["verdict"] == "failure"
    # Always-fresh selector/evidence results have not been supplied.
    assert {entry["component"] for entry in report["buckets"]["skipped"]} == {
        "evidence_validation",
        "selector",
    }
    duplicate = deepcopy(report)
    duplicate["buckets"]["not_applicable"].append(deepcopy(duplicate["buckets"]["skipped"][0]))
    with pytest.raises(VerificationError, match="duplicated"):
        validate_report(duplicate, plan=plan, allow_pending=True)

    malformed = deepcopy(plan)
    malformed["components"].pop("quality")
    with pytest.raises(VerificationError, match="incomplete"):
        validate_plan(malformed)


def test_failed_rerun_keeps_failure_verdict_over_pending_screenshot_gate(
    tmp_path: Path,
) -> None:
    """A failing component must still produce the report file (issue #193).

    The engineer phase skips an unproven screenshots component as
    ``independent_tester_required``.  That skip is processed after the rerun
    components, so a naive verdict assignment let ``pending_independent_tester``
    overwrite the ``failure`` a failed rerun had already recorded, and
    ``create_report`` then contradicted its own evidence instead of emitting
    ``verification-report.json``.
    """

    _repository, plan = make_plan(tmp_path, {"templates/core/home.html": "changed\n"})
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    origin = {"issue": 193, "kind": "local", "producer_role": "engineer", "worktree": "193"}
    for component, item in plan["components"].items():
        if item["disposition"] != "rerun" or component == "screenshots":
            continue
        records, output = component_output(
            evidence,
            plan,
            component,
            result="failure" if component == "playwright" else "success",
        )
        envelope = build_envelope(
            plan=plan,
            component=component,
            result="failure" if component == "playwright" else "success",
            origin=origin,
            command=item["command"],
            execution_environment=item["environment"],
            artifacts=records,
            machine_output=output,
            completed_at=NOW,
        )
        (evidence / f"{component}-evidence.json").write_text(
            __import__("json").dumps(envelope, sort_keys=True), encoding="utf-8"
        )

    report = create_report(plan=plan, result_directory=evidence, phase="engineer")
    assert report["verdict"] == "failure"
    playwright = next(
        entry for entry in report["buckets"]["rerun"] if entry["component"] == "playwright"
    )
    assert playwright["result"] == "failure"
    assert {entry["reason"] for entry in report["buckets"]["skipped"]} == {
        "independent_tester_required",
    }
    assert {entry["component"] for entry in report["buckets"]["skipped"]} == {"screenshots"}


def test_report_and_actions_summary_bind_complete_plan_state_and_machine_evidence(
    tmp_path: Path,
) -> None:
    _repository, plan = make_plan(tmp_path, {"api/service.py": "changed\n"})
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    origin = {
        "issue": 113,
        "kind": "local",
        "producer_role": "engineer",
        "worktree": "issue-113",
    }
    for component, item in plan["components"].items():
        if item["disposition"] != "rerun":
            continue
        records, output = component_output(evidence, plan, component)
        envelope = build_envelope(
            plan=plan,
            component=component,
            result="success",
            origin=origin,
            command=item["command"],
            execution_environment=item["environment"],
            artifacts=records,
            machine_output=output,
            completed_at=NOW,
        )
        (evidence / f"{component}-evidence.json").write_text(
            __import__("json").dumps(envelope, sort_keys=True), encoding="utf-8"
        )

    report = create_report(plan=plan, result_directory=evidence, phase="engineer")
    assert report["verdict"] == "success"
    assert report["policy_version"] == plan["policy_version"]
    assert report["direct_nodes"] == plan["direct_nodes"]
    assert report["downstream_nodes"] == plan["downstream_nodes"]
    assert report["risk_flags"] == plan["risk_flags"]
    assert len(report["verification_state_sha256"]) == 64
    assert report["invalid_evidence"] == [
        {"component": "container", "reason": "no_matching_evidence"},
        {"component": "playwright", "reason": "no_matching_evidence"},
    ]
    for entries in report["buckets"].values():
        for entry in entries:
            assert entry["proof"]["command"] == plan["components"][entry["component"]]["command"]
            assert entry["proof"]["input_sha256"]
            assert entry["proof"]["state_sha256"] == report["verification_state_sha256"]
    summary = report_summary(report)
    rerun = report["buckets"]["rerun"][0]
    assert rerun["evidence"]["evidence_id"] in summary
    assert rerun["evidence"]["input_sha256"] in summary
    assert rerun["evidence"]["expires_at"] in summary
    assert rerun["evidence"]["output"]["artifact"]["sha256"] in summary
    assert '"producer_role":"engineer"' in summary
    assert "passed=" in summary and "skipped=" in summary

    wrong_policy = deepcopy(report)
    wrong_policy["policy_version"] += 1
    with pytest.raises(VerificationError, match="metadata"):
        validate_report(wrong_policy, plan=plan, evidence_directory=evidence)


def test_container_component_is_planned_for_its_declared_execution_architecture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The container job runs the release image, so it runs on the target's arch.

    Its evidence is still recorded from the real host, so the declaration only
    authorizes that machine in the plan; every other component stays bound to
    the planner's own host.
    """

    host = tmp_path / "host"
    host.mkdir()
    declared_root = tmp_path / "declared"
    declared_root.mkdir()

    monkeypatch.delenv("VERIFICATION_CONTAINER_ARCHITECTURE", raising=False)
    _repository, host_plan = make_plan(host, {"courses/service.py": "changed\n"})
    host_architecture = host_plan["environment"]["architecture"]
    assert host_plan["components"]["container"]["environment"]["architecture"] == host_architecture

    declared = "aarch64" if host_architecture != "aarch64" else "x86_64"
    monkeypatch.setenv("VERIFICATION_CONTAINER_ARCHITECTURE", declared)
    _repository, declared_plan = make_plan(declared_root, {"courses/service.py": "changed\n"})
    assert declared_plan["components"]["container"]["environment"]["architecture"] == declared
    assert declared_plan["environment"]["architecture"] == host_architecture
    for component in ("django", "playwright", "quality", "screenshots"):
        assert (
            declared_plan["components"][component]["environment"]["architecture"]
            == host_architecture
        )


def test_declared_container_architecture_must_be_reviewed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERIFICATION_CONTAINER_ARCHITECTURE", "riscv64")
    with pytest.raises(VerificationError, match="unreviewed execution architecture"):
        make_plan(tmp_path, {"courses/service.py": "changed\n"})


def test_container_component_is_planned_for_its_declared_runner_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GitHub builds the aarch64 runner from its own hosted image family.

    Authorizing only the machine left the container component bound to the
    planner's ``ubuntu24`` image, so the job the plan asked for could not record
    evidence against it.
    """

    host = tmp_path / "host"
    host.mkdir()
    declared_root = tmp_path / "declared"
    declared_root.mkdir()
    monkeypatch.setenv("ImageOS", "ubuntu24")
    monkeypatch.setenv("ImageVersion", "20260831.293.1")

    monkeypatch.delenv("VERIFICATION_CONTAINER_RUNNER_IMAGE", raising=False)
    _repository, host_plan = make_plan(host, {"courses/service.py": "changed\n"})
    assert host_plan["components"]["container"]["environment"]["runner_image"] == (
        "ubuntu24@20260831.293.1"
    )

    monkeypatch.setenv("VERIFICATION_CONTAINER_RUNNER_IMAGE", "ubuntu24-arm64")
    _repository, declared_plan = make_plan(declared_root, {"courses/service.py": "changed\n"})
    assert declared_plan["components"]["container"]["environment"]["runner_image"] == (
        "ubuntu24-arm64@20260831.293.1"
    )
    assert declared_plan["environment"]["runner_image"] == "ubuntu24@20260831.293.1"
    for component in ("django", "playwright", "quality", "screenshots"):
        assert declared_plan["components"][component]["environment"]["runner_image"] == (
            "ubuntu24@20260831.293.1"
        )


def test_every_deployment_target_runner_is_reviewed_by_the_planner() -> None:
    """The two allowlists describe one runner, so they cannot drift apart.

    ``deploy`` decides which runner the container job uses; ``ci.verification``
    decides which declarations a plan may authorize.  A target whose runner the
    planner has not reviewed would fail every container job at planning time.
    """

    declared_machines = {item.runner_machine for item in CPU_ARCHITECTURES.values()}
    declared_images = {item.runner_image for item in CPU_ARCHITECTURES.values()} - {None}

    assert declared_machines <= REVIEWED_ARCHITECTURES
    assert declared_images <= REVIEWED_RUNNER_IMAGES


def test_declared_container_runner_image_must_be_reviewed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERIFICATION_CONTAINER_RUNNER_IMAGE", "ubuntu24-riscv64")
    with pytest.raises(VerificationError, match="unreviewed execution runner image"):
        make_plan(tmp_path, {"courses/service.py": "changed\n"})


def test_container_job_on_the_declared_runner_matches_the_plan_that_asked_for_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole point of the declaration: that job's own evidence has to fit.

    The planner runs on the default x86_64 ``ubuntu24`` runner and the container
    job on the pinned ``ubuntu-24.04-arm`` label, whose image is a different
    family at an independent revision.  Only the revision may drift; a job on
    another machine or another image family still fails closed.
    """

    monkeypatch.setenv("ImageOS", "ubuntu24")
    monkeypatch.setenv("ImageVersion", "20260831.293.1")
    monkeypatch.setenv("VERIFICATION_CONTAINER_ARCHITECTURE", "aarch64")
    monkeypatch.setenv("VERIFICATION_CONTAINER_RUNNER_IMAGE", "ubuntu24-arm64")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    _repository, plan = make_plan(tmp_path, {"courses/service.py": "changed\n"})
    planned = plan["components"]["container"]["environment"]
    assert planned["architecture"] == "aarch64"
    assert planned["runner_image"] == "ubuntu24-arm64@20260831.293.1"

    def executing(machine: str, image: str, version: str) -> dict[str, object]:
        # An execution always fingerprints its real host, never a declaration.
        monkeypatch.setattr(platform, "machine", lambda: machine)
        return environment_fingerprint(
            dict(os.environ) | {"ImageOS": image, "ImageVersion": version}
        )

    authorized = executing("aarch64", "ubuntu24-arm64", "20260831.111.1")
    assert not environment_matches_plan(authorized, planned)
    assert environment_matches_plan(authorized, planned, allow_hosted_runner_drift=True)

    for mismatch in (
        executing("x86_64", "ubuntu24", "20260831.293.1"),
        executing("x86_64", "ubuntu24-arm64", "20260831.111.1"),
        executing("aarch64", "ubuntu22-arm64", "20260831.111.1"),
    ):
        assert not environment_matches_plan(mismatch, planned)
        assert not environment_matches_plan(mismatch, planned, allow_hosted_runner_drift=True)


def test_repository_state_declares_the_same_container_architecture_as_the_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, _base, head = repository_with_change(tmp_path, {"api/service.py": "changed\n"})
    monkeypatch.delenv("VERIFICATION_CONTAINER_ARCHITECTURE", raising=False)
    host_state = repository_state(repository, head)
    host_architecture = host_state["environment"]["architecture"]

    declared = "aarch64" if host_architecture != "aarch64" else "x86_64"
    monkeypatch.setenv("VERIFICATION_CONTAINER_ARCHITECTURE", declared)
    state = repository_state(repository, head)
    assert state["component_environment"]["container"]["architecture"] == declared
    assert state["environment"]["architecture"] == host_architecture
    assert state["component_environment"]["django"]["architecture"] == host_architecture


def test_repository_state_changes_with_concrete_runner_image_version(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repository, _base, head = repository_with_change(tmp_path, {"api/service.py": "changed\n"})
    monkeypatch.setenv("ImageOS", "ubuntu24")
    monkeypatch.setenv("ImageVersion", "20260801.1")
    old = repository_state(repository, head)
    monkeypatch.setenv("ImageVersion", "20260808.1")
    new = repository_state(repository, head)

    assert old["source_manifest_sha256"] == new["source_manifest_sha256"]
    assert old["verification_state_sha256"] != new["verification_state_sha256"]


def test_repository_state_ignores_commit_metadata_but_changes_with_tree(tmp_path: Path) -> None:
    repository, base, head = repository_with_change(tmp_path, {"api/service.py": "changed\n"})
    base_state = repository_state(repository, base)
    head_state = repository_state(repository, head)
    assert base_state["verification_state_sha256"] != head_state["verification_state_sha256"]


def test_scheduled_state_accepts_exact_aggregate_environment_without_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, report, state = scheduled_state_fixture(tmp_path, monkeypatch)

    assert set(state["component_environment"]) == set(plan["components"])
    assert state["environment_sha256"] == state["environment"]["sha256"]
    assert state["component_environment_sha256"] == {
        component: fingerprint["sha256"]
        for component, fingerprint in state["component_environment"].items()
    }

    envelope = build_scheduled_state_envelope(
        plan=plan,
        report=report,
        state=state,
        run_id=143,
        run_attempt=1,
    )

    assert envelope["verification_state_sha256"] == state["verification_state_sha256"]


def test_scheduled_state_requires_explicit_opt_in_for_same_family_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, report, state = scheduled_state_fixture(
        tmp_path,
        monkeypatch,
        actual_image=("ubuntu24", "20260808.1"),
    )

    with pytest.raises(VerificationError, match="scheduled repository state"):
        build_scheduled_state_envelope(
            plan=plan,
            report=report,
            state=state,
            run_id=143,
            run_attempt=1,
        )

    envelope = build_scheduled_state_envelope(
        plan=plan,
        report=report,
        state=state,
        run_id=143,
        run_attempt=1,
        allow_hosted_runner_drift=True,
    )
    assert envelope["verification_state_sha256"] == state["verification_state_sha256"]


def test_scheduled_state_rejects_different_runner_family_even_with_opt_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, report, state = scheduled_state_fixture(
        tmp_path,
        monkeypatch,
        actual_image=("windows2025", "20260808.1"),
    )

    with pytest.raises(VerificationError, match="scheduled repository state"):
        build_scheduled_state_envelope(
            plan=plan,
            report=report,
            state=state,
            run_id=143,
            run_attempt=1,
            allow_hosted_runner_drift=True,
        )


@pytest.mark.parametrize("field", ["environment", "component_environment"])
def test_scheduled_state_rejects_tampered_raw_environment_fingerprints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    plan, report, state = scheduled_state_fixture(tmp_path, monkeypatch)
    tampered = deepcopy(state)
    if field == "environment":
        tampered["environment"]["browser"] = "firefox"
    else:
        tampered["component_environment"]["django"]["browser"] = "firefox"

    with pytest.raises(VerificationError, match="repository state"):
        build_scheduled_state_envelope(
            plan=plan,
            report=report,
            state=tampered,
            run_id=143,
            run_attempt=1,
            allow_hosted_runner_drift=True,
        )


def test_scheduled_state_rejects_recomputed_tree_identity_tamper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, report, state = scheduled_state_fixture(tmp_path, monkeypatch)
    tampered = deepcopy(state)
    tampered["tree_oid"] = "f" * len(state["tree_oid"])
    identity = dict(tampered)
    identity.pop("verification_state_sha256")
    tampered["verification_state_sha256"] = sha256_json(identity)

    with pytest.raises(VerificationError, match="scheduled repository state"):
        build_scheduled_state_envelope(
            plan=plan,
            report=report,
            state=tampered,
            run_id=143,
            run_attempt=1,
        )


def test_worktree_plan_includes_dirty_tracked_and_untracked_candidate_files(
    tmp_path: Path,
) -> None:
    repository, base, head = repository_with_change(tmp_path, {"api/service.py": "committed\n"})
    (repository / "api" / "service.py").write_text("dirty\n", encoding="utf-8")
    untracked = repository / "tests_ci" / "test_candidate.py"
    untracked.parent.mkdir()
    untracked.write_text("def test_candidate(): pass\n", encoding="utf-8")
    records = read_worktree_change_records(repository, base, head)
    selection, _ignored = selection_for(("api/service.py",), base=base, head=head)
    plan = build_plan(
        repository=repository,
        repository_id="DataTalksClub/website",
        base=base,
        head=head,
        selection=selection,
        records=records,
        now=NOW,
        include_worktree=True,
    )
    assert plan["source_mode"] == "worktree"
    assert plan["source_tree"]["git_object_algorithm"] == "sha1"
    assert len(plan["source_tree"]["tree_oid"]) == 40
    assert {item["path"] for item in plan["changed_paths"]} >= {
        "api/service.py",
        "tests_ci/test_candidate.py",
    }
    assert plan["profile"] == "full"
