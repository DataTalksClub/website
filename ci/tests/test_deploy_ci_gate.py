"""The deploy workflows depend on the real CI verdict, fail closed (REL-01).

Two layers are pinned here. The parsed-workflow tests assert that active
delivery (``deploy-dev.yml``) and Coolify staging (``deploy-coolify.yml``)
route through ``deploy.ci_verdict require`` for an exact source SHA. The
legacy AWS production workflow remains covered as historical code, but its
deploy job is disabled because live production is owned by the Coolify rolling
follower. The behavior tests drive the
code-owned decision logic in ``deploy/ci_verdict.py`` with synthetic GitHub API
payloads: a failed, canceled, pending, or missing verdict never authorizes a
release, a green verdict for a different SHA authorizes nothing, and only a
completed run whose ``ci-gate`` job actually succeeded counts as verification.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

from deploy.ci_verdict import (
    GATE_JOB_NAME,
    decide,
    green_requires_gate_job,
    require,
)

NEWER_SHA = "b" * 40

ROOT = Path(__file__).resolve().parents[2]
REPOSITORY = "DataTalksClub/website"
SHA = "a" * 40
WORKFLOW_PATH = ".github/workflows/ci.yml"


def workflow(name: str) -> dict[str, Any]:
    return yaml.load(
        (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )


def runs(job: dict[str, Any]) -> str:
    return "\n".join(
        step["run"] for step in job["steps"] if isinstance(step, dict) and "run" in step
    )


def run_step(job: dict[str, Any], name: str) -> dict[str, Any]:
    return next(
        step for step in job["steps"] if isinstance(step, dict) and step.get("name") == name
    )


# ---------------------------------------------------------------------------
# Parsed workflow dependencies
# ---------------------------------------------------------------------------


def test_dev_publish_depends_on_the_ci_verdict_gate() -> None:
    dev = workflow("deploy-dev.yml")
    jobs = dev["jobs"]

    assert "verify-ci" in jobs
    assert set(jobs["publish"]["needs"]) == {"test", "verify-ci"}

    verify = jobs["verify-ci"]
    # The gate is load-bearing only where delivery happens; elsewhere it would
    # hold the serialized queue for nothing.
    assert verify["if"] == "github.ref == 'refs/heads/main'"
    assert int(verify["timeout-minutes"]) <= 120
    assert dev["permissions"].get("actions") == "read"

    script = runs(verify)
    # REL-19: the gate runs through the locked environment, not the runner's
    # unpinned python3.
    assert "uv run --frozen python -m deploy.ci_verdict require" in script
    assert "--workflow ci.yml" in script
    assert '--repository "$GITHUB_REPOSITORY"' in script
    # The authorized source is this run's checkout SHA -- the same value the
    # image labels and the dev release record carry.
    assert '--sha "$GITHUB_SHA"' in script
    assert "--timeout-seconds" in script


def test_coolify_staging_runs_parallel_core_gates_before_certifying_digest() -> None:
    coolify = workflow("deploy-coolify.yml")
    jobs = coolify["jobs"]
    deploy = jobs["deploy"]
    certify = jobs["certify-release"]

    assert deploy["permissions"].get("packages") == "write"
    assert certify["permissions"].get("packages") is None
    assert set(certify["needs"]) == {
        "deploy",
        "test",
        "core-django",
        "core-postgres",
        "core-playwright",
    }
    # Parallel core backend and Playwright gates must start at t=0 without waiting on deploy.
    for parallel_gate in ("test", "core-django", "core-postgres", "core-playwright"):
        assert jobs[parallel_gate].get("needs") is None

    # A docs-only head must still get its own run so staging and certified digests move forward.
    assert "*.md" not in coolify["on"]["push"].get("paths-ignore", [])

    deploy_run = runs(deploy)
    assert "COOLIFY_WEBSITE_SERVICE_UUID" not in deploy_run
    assert "deploy/prod" not in deploy_run

    prod_promote = workflow("deploy-coolify-prod.yml")
    # Production promotes on its 30-minute schedule, not after every certified
    # push (intake 0f5c8c4d); see the batched release tests below.
    assert "workflow_run" not in prod_promote["on"]
    assert "deploy.coolify_promote promote-prod" in runs(prod_promote["jobs"]["promote"])


# ---------------------------------------------------------------------------
# Batched production releases and quiet staging (intake 0f5c8c4d)
# ---------------------------------------------------------------------------


def _cron_minutes(expression: str) -> list[int]:
    minute, hour, day, month, weekday = expression.split()
    assert (hour, day, month, weekday) == ("*", "*", "*", "*")
    return sorted(int(part) for part in minute.split(","))


def test_production_promotes_on_a_30_minute_schedule_in_one_rollout() -> None:
    prod = workflow("deploy-coolify-prod.yml")
    on = prod["on"]
    # Every certified push used to promote on its own (about 6 rollouts and
    # 20-26 gunicorn boots an hour, 9 Dec 2026).
    assert set(on) == {"schedule", "workflow_dispatch"}
    (schedule,) = on["schedule"]
    minutes = _cron_minutes(schedule["cron"])
    assert len(minutes) == 2 and minutes[1] - minutes[0] == 30

    promote = prod["jobs"]["promote"]
    assert "github.event_name == 'schedule'" in promote["if"]
    assert "github.event_name == 'workflow_dispatch'" in promote["if"]
    # One rollout at a time; a queued promotion never cancels a running one.
    assert promote["concurrency"]["cancel-in-progress"] == "false"
    script = runs(promote)
    # Without a target version the newest certified release is promoted.
    assert 'extra_args+=(--target-version "$TARGET_VERSION")' in script
    assert 'if [[ -n "${TARGET_VERSION:-}" ]]' in script


def test_a_manual_dispatch_still_releases_immediately() -> None:
    prod = workflow("deploy-coolify-prod.yml")
    inputs = prod["on"]["workflow_dispatch"]["inputs"]
    assert inputs["target_version"]["required"] == "false"
    assert inputs["target_version"]["default"] == ""
    assert set(inputs) == {"target_version", "ignore_pin", "scheduled"}
    # The release timer's flag only adds the lag guard; it never selects a release.
    assert inputs["scheduled"]["default"] == "false"
    assert "inputs.scheduled" not in runs(prod["jobs"]["promote"])
    promote = prod["jobs"]["promote"]
    # A dispatch never waits on the schedule or on the lag guard.
    assert "needs" not in promote
    assert "github.event_name == 'workflow_dispatch' ||" in promote["if"]


def test_the_release_lag_check_does_not_alert_before_45_minutes() -> None:
    prod = workflow("deploy-coolify-prod.yml")
    guard = prod["jobs"]["lag-guard"]
    assert "--max-lag-minutes 45" in runs(guard)
    assert "45m" in guard["name"]
    # It checks after the scheduled promotion finished, so it reports a
    # promotion that failed to catch up, never one that is about to run.
    assert guard["needs"] == "promote"
    assert guard["if"] == "always() && (github.event_name == 'schedule' || inputs.scheduled)"

    from deploy.coolify_promote import DEFAULT_MAX_LAG_MINUTES

    assert DEFAULT_MAX_LAG_MINUTES == 45.0


def test_the_heavy_regression_lag_check_uses_the_release_train_threshold() -> None:
    # 25 Dec 2026: the heavy regression still checked 15 minutes, the limit
    # from before production moved to 30-minute batches, so a release waiting
    # for its tick failed the change gate and skipped every heavy suite.
    heavy = workflow("scheduled-heavy.yml")
    step = next(s for s in heavy["jobs"]["change-gate"]["steps"] if "check-lag" in s.get("run", ""))
    assert "--max-lag-minutes 45" in step["run"]
    assert "PROD_PROMOTE_PEAK_UTC_HOURS" in step["env"]


def test_the_edge_refresh_follows_scheduled_promotions() -> None:
    prod = workflow("deploy-coolify-prod.yml")
    refresh = prod["jobs"]["edge-refresh"]
    assert "workflow_run" not in json.dumps(refresh)
    assert "(github.event_name == 'schedule' || inputs.scheduled)" in refresh["if"]
    assert "needs.promote.outputs.selected_source_sha" in refresh["with"]["expect_source_sha"]
    promote = prod["jobs"]["promote"]
    assert promote["outputs"]["selected_source_sha"] == (
        "${{ steps.promote.outputs.selected_source_sha }}"
    )
    assert '--selected-output "$selected"' in runs(promote)


def test_production_indexnow_runs_after_edge_refresh_and_is_non_blocking() -> None:
    prod = workflow("deploy-coolify-prod.yml")
    job = prod["jobs"]["indexnow"]
    assert job["needs"] == ["promote", "edge-refresh"]
    assert "needs.promote.outputs.status == 'promoted'" in job["if"]
    assert job["steps"][0]["continue-on-error"] == "true"


def test_release_docs_say_fixes_reach_production_within_30_minutes() -> None:
    for doc in ("AGENTS.md", "_docs/runbooks/coolify-production-deployments.md"):
        text = (ROOT / doc).read_text(encoding="utf-8")
        assert "within 30 minutes" in text, doc
        assert "gh workflow run deploy-coolify-prod.yml --ref main" in text, doc
    runbook = (ROOT / "_docs/runbooks/coolify-production-deployments.md").read_text(
        encoding="utf-8"
    )
    # GitHub's cron fired about twice a day for this workflow; the timer is the schedule.
    assert "dtc-website-promote.timer" in runbook
    assert "scheduled=true" in runbook


def test_release_docs_reserve_manual_dispatch_for_urgent_releases() -> None:
    # Manual promotions by sessions verifying ordinary fixes added 4 gunicorn
    # boots each (16 and 12 boots in 23Z/00Z on 9-10 Dec 2026 against a cap of
    # 8, intake 0f5c8c4d). The docs tell agents to wait for the next tick.
    agents = " ".join((ROOT / "AGENTS.md").read_text(encoding="utf-8").split())
    assert "Do not dispatch a promotion just to verify your own fix" in agents
    assert "minutes 07 and 37 UTC" in agents
    assert "only for an urgent fix, a rollback or an owner request" in agents
    runbook = " ".join(
        (ROOT / "_docs/runbooks/coolify-production-deployments.md")
        .read_text(encoding="utf-8")
        .split()
    )
    assert "### Release immediately" in runbook
    assert "Release at once only for an urgent fix, a rollback or an owner request" in runbook
    assert "wait for the next tick (minutes 07 and 37 UTC)" in runbook


def test_a_superseded_staging_run_builds_and_deploys_nothing() -> None:
    coolify = workflow("deploy-coolify.yml")
    deploy = coolify["jobs"]["deploy"]
    steps = [step for step in deploy["steps"] if isinstance(step, dict)]
    names = [step.get("name") or step.get("uses", "") for step in steps]
    head_index = names.index("Skip a commit that is no longer the head of main")
    head = steps[head_index]
    assert head["id"] == "head"
    assert "deploy.coolify_promote superseded-check" in head["run"]
    assert '--sha "$GITHUB_SHA"' in head["run"]
    assert deploy["permissions"].get("actions") == "read"
    # Only the clock and the checkout run before the check; every later step
    # (build, push, staging rollout) is skipped for a superseded commit.
    assert head_index <= 2
    for step in steps[head_index + 1 :]:
        assert step.get("if") == "steps.head.outputs.superseded != 'true'", step.get("name")
    assert "superseded_on_main" in deploy["outputs"]["dev_status"]

    certify = coolify["jobs"]["certify-release"]
    writes = [
        run_step(certify, name)
        for name in (
            "Require image booted on dev unless superseded by a newer main commit",
            "Write certified green release record",
        )
    ]
    for step in writes:
        assert step["if"] == (
            "needs.deploy.outputs.superseded != 'true' "
            "&& needs.deploy.outputs.dev_status != 'superseded_on_dev'"
        )
    upload = run_step(certify, "Upload certified release artifact")
    assert upload["if"] == (
        "needs.deploy.outputs.superseded != 'true' || steps.adopt.outputs.adopted == 'true'"
    )
    # A run whose build was skipped but whose image dev already outgrew stays
    # green without certifying (adopted head or clean skip, never fail-closed).
    dev_moved_on = run_step(
        certify, "Report dev already serves a newer commit (nothing to certify)"
    )
    assert dev_moved_on["if"] == (
        "needs.deploy.outputs.superseded != 'true' "
        "&& needs.deploy.outputs.dev_status == 'superseded_on_dev'"
    )
    adopt = run_step(certify, "Adopt newest built head when this run built nothing")
    assert adopt["id"] == "adopt"
    assert adopt["if"] == "needs.deploy.outputs.superseded == 'true'"
    assert "adopt-built" in "\n".join(
        step["run"] for step in certify["steps"] if isinstance(step, dict) and "run" in step
    )
    reconcile = run_step(
        certify, "Reconcile dev back to newest green if a parallel core gate failed"
    )
    assert "needs.deploy.outputs.superseded != 'true'" in reconcile["if"]
    # A failing core gate still fails the run, superseded or not.
    fail_closed = run_step(certify, "Fail closed if build/deploy or any core gate did not succeed")
    assert "superseded" not in fail_closed["if"]


def test_staging_build_and_certify_queue_instead_of_replacing_each_other() -> None:
    coolify = workflow("deploy-coolify.yml")
    jobs = coolify["jobs"]

    # One staging mutation at a time, and every waiter keeps its place. With
    # GitHub's default single pending slot each arrival cancelled the job already
    # waiting for it, whatever cancel-in-progress said: a new build cancelled the
    # previous release's queued certification, and a superseded commit's
    # certification cancelled the newest commit's pending build (12 Dec 2026
    # 10:28-11:25 UTC, intake 4860a609).
    #
    # A re-run keeps the workflow file it was created with, so queue: max alone
    # still lost the whole waiting line to every re-run of an older run: one
    # re-run of a run from 08:46 cancelled four jobs at 12:21 and 12:32 UTC,
    # the head's build among them. The queue therefore lives in a group that
    # archived workflow versions never name.
    queued = {"group": "website-coolify-dev-queue", "cancel-in-progress": "false", "queue": "max"}
    assert jobs["deploy"]["concurrency"] == queued
    assert jobs["certify-release"]["concurrency"] == queued
    assert {name for name, job in jobs.items() if "concurrency" in job} == {
        "deploy",
        "certify-release",
    }
    # Nothing else joins the staging queue: it would wait behind builds or hold
    # them up. No workflow names the group archived runs rejoin.
    for path in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
        text = path.read_text(encoding="utf-8")
        if path.name != "deploy-coolify.yml":
            assert "website-coolify-dev-queue" not in text, path.name
        assert "group: website-coolify-dev-env" not in text, path.name
    runbook = (ROOT / "_docs/runbooks/coolify-production-deployments.md").read_text(
        encoding="utf-8"
    )
    assert "actions/concurrency_groups/website-coolify-dev-queue" in runbook

    # Queueing changes who waits, not what a certification requires.
    certify = jobs["certify-release"]
    gates = ("deploy", "test", "core-django", "core-postgres", "core-playwright")
    assert set(certify["needs"]) == set(gates)
    names = [
        step.get("name") for step in certify["steps"] if isinstance(step, dict) and step.get("name")
    ]
    chain = [
        "Reconcile dev back to newest green if a parallel core gate failed",
        "Fail closed if build/deploy or any core gate did not succeed",
        "Require image booted on dev unless superseded by a newer main commit",
        "Write certified green release record",
        "Upload certified release artifact",
    ]
    positions = [names.index(name) for name in chain]
    assert positions == sorted(positions)

    fail_closed = run_step(certify, chain[1])
    for gate in gates:
        assert f"needs.{gate}.result != 'success'" in fail_closed["if"]
    booted = run_step(certify, chain[2])
    assert '"$DEV_STATUS" != "deployed" && "$DEV_STATUS" != "already_serving"' in booted["run"]
    assert "exit 1" in booted["run"]
    record = run_step(certify, chain[3])
    assert record["env"] == {
        "IMAGE_TAG": "${{ needs.deploy.outputs.image_tag }}",
        "IMAGE_DIGEST": "${{ needs.deploy.outputs.image_digest }}",
    }
    assert "deploy.coolify_promote certify" in record["run"]
    for flag in ('--version "$IMAGE_TAG"', '--sha "$GITHUB_SHA"', '--digest "$IMAGE_DIGEST"'):
        assert flag in record["run"]
    upload = run_step(certify, chain[4])
    assert upload["with"]["name"] == "certified-release"
    assert upload["with"]["if-no-files-found"] == "error"


def test_staging_web_is_cpu_capped_and_never_warms_or_refreshes_the_page_cache() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.coolify.yaml").read_text(encoding="utf-8"))
    web = compose["services"]["web"]
    assert web["cpus"] == "0.75"
    assert web["cpu_shares"] == 256
    assert web["environment"]["PAGE_CACHE_WARM_ON_BOOT"] == "false"
    assert web["environment"]["PAGE_CACHE_REFRESH"] == "false"
    # The worker keeps its own settings.
    worker = compose["services"]["worker"]
    assert worker["cpus"] == "0.50"
    assert "PAGE_CACHE_WARM_ON_BOOT" not in worker.get("environment", {})
    # Production runs the refresher in the worker by default; staging none.
    assert worker["environment"]["PAGE_CACHE_REFRESH"] == "false"


def test_retired_aws_prod_workflow_stays_disabled_and_keeps_its_ci_gate() -> None:
    prod = workflow("deploy-prod.yml")
    deploy = prod["jobs"]["deploy"]

    assert deploy["if"].endswith("&& false")

    gate_step = next(
        step
        for step in deploy["steps"]
        if isinstance(step, dict) and "deploy.ci_verdict require" in step.get("run", "")
    )
    assert gate_step["env"]["EXPECTED_SOURCE_SHA"] == ("${{ steps.dev-run.outputs.source_sha }}")
    assert '--sha "$EXPECTED_SOURCE_SHA"' in gate_step["run"]
    assert "--workflow ci.yml" in gate_step["run"]
    assert deploy["permissions"].get("actions") == "read"

    # The verdict is revalidated before production assumes any AWS role.
    step_names = [
        step.get("name") or step.get("uses", "")
        for step in deploy["steps"]
        if isinstance(step, dict)
    ]
    assert step_names.index(gate_step["name"]) < next(
        index
        for index, name in enumerate(step_names)
        if name.startswith("aws-actions/configure-aws-credentials")
    )


def test_the_dev_release_record_binds_the_verified_source() -> None:
    dev = workflow("deploy-dev.yml")
    publish = dev["jobs"]["publish"]
    deploy = dev["jobs"]["deploy"]

    # publish stamps the exact checkout SHA into the release identity, and the
    # deploy job propagates that same value into the deployed release and the
    # dev-release record the production gate validates.
    assert publish["outputs"]["source_sha"] == "${{ steps.identity.outputs.source_sha }}"
    deploy_script = runs(deploy)
    assert '"${{ needs.publish.outputs.source_sha }}"' in deploy_script
    upload = next(
        step
        for step in deploy["steps"]
        if isinstance(step, dict)
        and str(step.get("uses", "")).startswith("actions/upload-artifact")
    )
    assert "${{ needs.publish.outputs.source_sha }}" in upload["with"]["name"]

    prod = workflow("deploy-prod.yml")
    record_step = run_step(
        prod["jobs"]["deploy"],
        "Validate the dev release record before assuming AWS",
    )
    assert record_step["env"]["EXPECTED_SOURCE_SHA"] == ("${{ steps.dev-run.outputs.source_sha }}")
    assert ".source_sha == $source_sha" in record_step["run"]


# ---------------------------------------------------------------------------
# Verdict decision behavior
# ---------------------------------------------------------------------------


def make_run(**overrides: Any) -> dict[str, Any]:
    run: dict[str, Any] = {
        "id": 101,
        "path": WORKFLOW_PATH,
        "head_sha": SHA,
        "head_branch": "main",
        "status": "completed",
        "conclusion": "success",
        "html_url": f"https://github.example/{REPOSITORY}/actions/runs/101",
        "head_repository": {"full_name": REPOSITORY},
    }
    run.update(overrides)
    return run


def decide_single(run: dict[str, Any] | None) -> str:
    runs = [run] if run is not None else []
    return decide(
        runs,
        workflow_path=WORKFLOW_PATH,
        expected_sha=SHA,
        repository=REPOSITORY,
    ).state


def test_an_exact_sha_success_is_green() -> None:
    decision = decide_single(make_run())

    assert decision == "green"


def test_failed_canceled_and_timed_out_verdicts_are_not_green() -> None:
    for conclusion in ("failure", "cancelled", "timed_out", "startup_failure"):
        decision = decide_single(make_run(conclusion=conclusion))

        assert decision == "blocked"


def test_pending_and_missing_verdicts_are_not_green() -> None:
    assert decide_single(make_run(status="in_progress", conclusion=None)) == "pending"
    assert decide_single(make_run(status="queued", conclusion=None)) == "pending"
    assert decide_single(None) == "missing"


def test_a_green_verdict_for_a_different_sha_authorizes_nothing() -> None:
    runs = [
        make_run(id=202, head_sha="b" * 40, html_url="https://github.example/other"),
    ]

    decision = decide(
        runs,
        workflow_path=WORKFLOW_PATH,
        expected_sha=SHA,
        repository=REPOSITORY,
    )

    assert decision.state == "missing"


def test_the_decision_trusts_only_fields_it_rechecked() -> None:
    # A run record whose workflow path or head repository does not match this
    # repository is not evidence for this SHA, even when the API query
    # returned it.
    assert decide_single(make_run(path=".github/workflows/other.yml")) == "missing"
    assert decide_single(make_run(head_repository={"full_name": "Somewhere/else"})) == "missing"


def test_the_newest_completed_run_is_authoritative() -> None:
    runs = [
        make_run(id=303, conclusion="failure", html_url="https://github.example/newer"),
        make_run(id=101, conclusion="success"),
    ]

    decision = decide(
        runs,
        workflow_path=WORKFLOW_PATH,
        expected_sha=SHA,
        repository=REPOSITORY,
    )

    assert decision.state == "blocked"
    assert decision.run_id == 303


def test_an_older_success_under_an_active_rerun_reads_as_green() -> None:
    # A rerun keeps its run id and flips the record back to in_progress, so a
    # completed success plus an active record means the last *concluded*
    # verification for this SHA passed.
    runs = [
        make_run(id=101, conclusion="success"),
        make_run(id=101, status="in_progress", conclusion=None),
    ]

    decision = decide(
        runs,
        workflow_path=WORKFLOW_PATH,
        expected_sha=SHA,
        repository=REPOSITORY,
    )

    assert decision.state == "green"


def test_a_green_conclusion_requires_the_aggregate_gate_job() -> None:
    assert (
        green_requires_gate_job([{"name": GATE_JOB_NAME, "conclusion": "success"}], run_id=101)
        is None
    )

    # A probe-mode run skips every verification job yet can conclude success;
    # its ci-gate job reads as skipped, which is not green.
    for gate_job in (
        {"name": GATE_JOB_NAME, "conclusion": "skipped"},
        None,
    ):
        jobs = [gate_job] if gate_job is not None else []
        decision = green_requires_gate_job(jobs, run_id=101)

        assert decision is not None
        assert decision.state == "blocked"


# ---------------------------------------------------------------------------
# CLI poll behavior (injected API/clock, no network, no real sleeps)
# ---------------------------------------------------------------------------


class FakeApi:
    def __init__(self, responses: list[str], *, repeating: bool = False):
        self.responses = responses
        self.repeating = repeating
        self.calls: list[str] = []

    def __call__(self, arguments: list[str]) -> str:
        self.calls.append(arguments[0])
        if not self.responses:
            if self.repeating:
                raise AssertionError("repeating fake needs an initial response")
            raise AssertionError("unexpected extra API call")
        return self.responses.pop(0) if not self.repeating else self.responses[0]

    def runs_calls(self) -> list[str]:
        return [call for call in self.calls if "/runs?head_sha=" in call]

    def jobs_calls(self) -> list[str]:
        return [call for call in self.calls if "/jobs?per_page=" in call]


def runs_payload(*run: dict[str, Any]) -> str:
    return json.dumps({"workflow_runs": list(run)})


def jobs_payload(*job: dict[str, Any]) -> str:
    return json.dumps({"jobs": list(job)})


def drive_require(
    api: FakeApi,
    *,
    timeout: int,
    interval: int,
    extra: list[str] | None = None,
) -> tuple[int, list[float]]:
    clock = [0.0]
    sleeps: list[float] = []

    def monotonic() -> float:
        return clock[0]

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock[0] += seconds

    exit_code = require(
        [
            "require",
            "--workflow",
            "ci.yml",
            "--repository",
            REPOSITORY,
            "--sha",
            SHA,
            "--timeout-seconds",
            str(timeout),
            "--interval-seconds",
            str(interval),
            *(extra or []),
        ],
        api=api,
        monotonic=monotonic,
        sleep=sleep,
    )
    return exit_code, sleeps


def test_pending_verification_polls_until_green() -> None:
    api = FakeApi(
        [
            runs_payload(make_run(id=101, status="queued", conclusion=None)),
            runs_payload(make_run(id=101, conclusion="success")),
            jobs_payload({"name": GATE_JOB_NAME, "conclusion": "success"}),
        ]
    )

    exit_code, sleeps = drive_require(api, timeout=600, interval=60)

    assert exit_code == 0
    assert sleeps == [60.0]
    assert len(api.runs_calls()) == 2
    # The exact SHA travels in the query, so a green run for another SHA can
    # never be mistaken for this one.
    assert f"head_sha={SHA}" in api.runs_calls()[0]
    assert api.jobs_calls() == [f"repos/{REPOSITORY}/actions/runs/101/jobs?per_page=100"]


def test_an_empty_head_sha_filter_falls_back_to_recent_workflow_runs() -> None:
    api = FakeApi(
        [
            runs_payload(),
            runs_payload(make_run(id=101, conclusion="success")),
            jobs_payload({"name": GATE_JOB_NAME, "conclusion": "success"}),
        ]
    )

    exit_code, sleeps = drive_require(api, timeout=600, interval=60)

    assert exit_code == 0
    assert sleeps == []
    assert api.runs_calls() == [
        f"repos/{REPOSITORY}/actions/workflows/ci.yml/runs?head_sha={SHA}&per_page=20"
    ]
    assert f"repos/{REPOSITORY}/actions/workflows/ci.yml/runs?per_page=100" in api.calls
    assert api.jobs_calls() == [f"repos/{REPOSITORY}/actions/runs/101/jobs?per_page=100"]


def test_a_failed_verdict_refuses_immediately() -> None:
    api = FakeApi([runs_payload(make_run(conclusion="failure"))])

    exit_code, sleeps = drive_require(api, timeout=600, interval=60)

    assert exit_code == 1
    assert sleeps == []
    assert len(api.calls) == 1


def test_pending_verification_times_out_fail_closed() -> None:
    api = FakeApi(
        [runs_payload(make_run(status="in_progress", conclusion=None))],
        repeating=True,
    )

    exit_code, sleeps = drive_require(api, timeout=120, interval=60)

    assert exit_code == 1
    assert sum(sleeps) <= 120
    assert len(api.runs_calls()) >= 2


def test_a_never_created_verdict_is_not_green() -> None:
    api = FakeApi([runs_payload()], repeating=True)

    exit_code, _sleeps = drive_require(api, timeout=90, interval=30)

    assert exit_code == 1


def test_a_green_conclusion_without_the_gate_job_is_refused() -> None:
    # Probe-mode shape: run success, aggregate gate skipped.
    api = FakeApi(
        [
            runs_payload(make_run(id=101, conclusion="success")),
            jobs_payload({"name": GATE_JOB_NAME, "conclusion": "skipped"}),
        ]
    )

    exit_code, _sleeps = drive_require(api, timeout=600, interval=60)

    assert exit_code == 1


def test_a_malformed_sha_is_refused_before_any_api_call() -> None:
    api = FakeApi([])

    exit_code = require(
        [
            "require",
            "--workflow",
            "ci.yml",
            "--repository",
            REPOSITORY,
            "--sha",
            "a" * 39,
        ],
        api=api,
        monotonic=lambda: 0.0,
        sleep=lambda _seconds: None,
    )

    assert exit_code == 1
    assert api.calls == []


# ---------------------------------------------------------------------------
# Superseded main SHAs (--superseded-on)
# ---------------------------------------------------------------------------


def branch_payload(sha: str) -> str:
    return json.dumps({"name": "main", "commit": {"sha": sha}})


def compare_payload(status: str, ahead_by: int) -> str:
    return json.dumps({"status": status, "ahead_by": ahead_by, "behind_by": 0})


def superseded_args(tmp_path: Path) -> tuple[list[str], Path]:
    output = tmp_path / "github_output"
    return ["--superseded-on", "main", "--verdict-output", str(output)], output


def test_a_cancel_that_main_moved_past_is_superseded_not_red(tmp_path: Path) -> None:
    extra, output = superseded_args(tmp_path)
    api = FakeApi(
        [
            runs_payload(make_run(conclusion="cancelled")),
            jobs_payload(),
            branch_payload(NEWER_SHA),
            compare_payload("ahead", 2),
        ]
    )

    exit_code, sleeps = drive_require(api, timeout=600, interval=60, extra=extra)

    assert exit_code == 0
    assert sleeps == []
    assert output.read_text() == "verdict=superseded\n"
    assert api.calls[1] == f"repos/{REPOSITORY}/actions/runs/101/jobs?per_page=100"
    assert api.calls[2] == f"repos/{REPOSITORY}/branches/main"
    assert api.calls[3] == f"repos/{REPOSITORY}/compare/{SHA}...{NEWER_SHA}"


def test_a_green_verdict_writes_green(tmp_path: Path) -> None:
    extra, output = superseded_args(tmp_path)
    api = FakeApi(
        [
            runs_payload(make_run(conclusion="success")),
            jobs_payload({"name": GATE_JOB_NAME, "conclusion": "success"}),
        ]
    )

    exit_code, _sleeps = drive_require(api, timeout=600, interval=60, extra=extra)

    assert exit_code == 0
    assert output.read_text() == "verdict=green\n"


def test_a_cancel_without_a_successor_still_blocks(tmp_path: Path) -> None:
    extra, output = superseded_args(tmp_path)
    api = FakeApi(
        [runs_payload(make_run(conclusion="cancelled")), jobs_payload(), branch_payload(SHA)]
    )

    exit_code, _sleeps = drive_require(api, timeout=600, interval=60, extra=extra)

    assert exit_code == 1
    assert not output.exists()
    assert len(api.calls) == 3


def test_a_cancel_off_the_branch_line_still_blocks(tmp_path: Path) -> None:
    extra, output = superseded_args(tmp_path)
    for status in ("diverged", "behind", "identical"):
        api = FakeApi(
            [
                runs_payload(make_run(conclusion="cancelled")),
                jobs_payload(),
                branch_payload(NEWER_SHA),
                compare_payload(status, 1 if status == "diverged" else 0),
            ]
        )

        exit_code, _sleeps = drive_require(api, timeout=600, interval=60, extra=extra)

        assert exit_code == 1, status
    assert not output.exists()


def test_a_real_failure_blocks_even_when_main_moved_on(tmp_path: Path) -> None:
    extra, output = superseded_args(tmp_path)
    for conclusion in ("failure", "timed_out", "action_required"):
        api = FakeApi([runs_payload(make_run(conclusion=conclusion))])

        exit_code, _sleeps = drive_require(api, timeout=600, interval=60, extra=extra)

        assert exit_code == 1, conclusion
        # The successor is never consulted for a real failure.
        assert len(api.calls) == 1
    assert not output.exists()


def test_a_self_cancelled_real_failure_still_blocks_when_main_moved_on(
    tmp_path: Path,
) -> None:
    # ci.yml cancels its own run after a quality failure: the run concludes
    # "cancelled" but its ci-gate job concludes "failure" (run 45383730357).
    extra, output = superseded_args(tmp_path)
    api = FakeApi(
        [
            runs_payload(make_run(conclusion="cancelled")),
            jobs_payload(
                {"name": "classification", "conclusion": "success"},
                {"name": "quality", "conclusion": "cancelled"},
                {"name": GATE_JOB_NAME, "conclusion": "failure"},
            ),
        ]
    )

    exit_code, sleeps = drive_require(api, timeout=600, interval=60, extra=extra)

    assert exit_code == 1
    assert sleeps == []
    assert not output.exists()
    # The successor is never consulted once the run shows a real failure.
    assert not any("/branches/" in call for call in api.calls)


def test_a_cancel_blocks_without_the_superseded_opt_in() -> None:
    api = FakeApi([runs_payload(make_run(conclusion="cancelled"))])

    exit_code, _sleeps = drive_require(api, timeout=600, interval=60)

    assert exit_code == 1
    assert len(api.calls) == 1


def test_an_unreadable_successor_fails_closed_at_the_deadline(tmp_path: Path) -> None:
    extra, output = superseded_args(tmp_path)

    class BrokenBranchApi(FakeApi):
        def __call__(self, arguments: list[str]) -> str:
            self.calls.append(arguments[0])
            if "/branches/" in arguments[0]:
                raise RuntimeError("gh api branches failed: 502")
            return runs_payload(make_run(conclusion="cancelled"))

    api = BrokenBranchApi([])

    exit_code, _sleeps = drive_require(api, timeout=90, interval=30, extra=extra)

    assert exit_code == 1
    assert not output.exists()


# ---------------------------------------------------------------------------
# A self-cancelled quality failure names the real failed job/step
# ---------------------------------------------------------------------------


def self_cancelled_quality_jobs() -> str:
    return jobs_payload(
        {"id": 1, "name": "classification", "conclusion": "success", "steps": []},
        {
            "id": 2,
            "name": "quality",
            "conclusion": "cancelled",
            "steps": [
                {"name": "Set up job", "conclusion": "success"},
                {
                    "name": "Run the current versioned quality contract",
                    "conclusion": "failure",
                },
                {
                    "name": "Cancel remaining release jobs after a quality failure",
                    "conclusion": "cancelled",
                },
            ],
        },
        {"id": 3, "name": GATE_JOB_NAME, "conclusion": "failure", "steps": []},
    )


def test_a_self_cancelled_quality_failure_names_the_failed_step_and_detail(
    tmp_path: Path,
    capsys: Any,
) -> None:
    extra, output = superseded_args(tmp_path)
    api = FakeApi(
        [
            runs_payload(make_run(conclusion="cancelled")),
            self_cancelled_quality_jobs(),
            json.dumps(
                [
                    {
                        "annotation_level": "failure",
                        "message": "quality task failed: typecheck (mypy)",
                    },
                    {"annotation_level": "notice", "message": "ignored"},
                ]
            ),
        ]
    )

    exit_code, _sleeps = drive_require(api, timeout=600, interval=60, extra=extra)

    assert exit_code == 1
    assert not output.exists()
    assert api.calls[2] == f"repos/{REPOSITORY}/check-runs/2/annotations"
    printed = capsys.readouterr().out
    assert "failed step: quality: Run the current versioned quality contract" in printed
    assert "quality: quality task failed: typecheck (mypy)" in printed
    assert "ignored" not in printed
    assert "ci-gate=failure" in printed
    assert "::error title=CI verdict blocked the release::" in printed


def test_an_unreadable_annotation_still_blocks_and_names_the_step(
    tmp_path: Path,
    capsys: Any,
) -> None:
    extra, _output = superseded_args(tmp_path)

    class NoAnnotationsApi(FakeApi):
        def __call__(self, arguments: list[str]) -> str:
            if "/annotations" in arguments[0]:
                self.calls.append(arguments[0])
                raise RuntimeError("gh api annotations failed: 502")
            return super().__call__(arguments)

    api = NoAnnotationsApi(
        [runs_payload(make_run(conclusion="cancelled")), self_cancelled_quality_jobs()]
    )

    exit_code, _sleeps = drive_require(api, timeout=600, interval=60, extra=extra)

    assert exit_code == 1
    assert "failed step: quality: Run the current versioned quality contract" in (
        capsys.readouterr().out
    )


def test_a_cancel_by_a_newer_main_still_classifies_as_superseded(tmp_path: Path) -> None:
    # Same shape as a real supersession: the run was cancelled, its steps were
    # cancelled/skipped (never "failure"), so nothing hides a real failure.
    extra, output = superseded_args(tmp_path)
    api = FakeApi(
        [
            runs_payload(make_run(conclusion="cancelled")),
            jobs_payload(
                {
                    "id": 2,
                    "name": "quality",
                    "conclusion": "cancelled",
                    "steps": [
                        {"name": "Set up job", "conclusion": "success"},
                        {
                            "name": "Run the current versioned quality contract",
                            "conclusion": "cancelled",
                        },
                    ],
                },
                {"id": 3, "name": GATE_JOB_NAME, "conclusion": "skipped", "steps": []},
            ),
            branch_payload(NEWER_SHA),
            compare_payload("ahead", 1),
        ]
    )

    exit_code, _sleeps = drive_require(api, timeout=600, interval=60, extra=extra)

    assert exit_code == 0
    assert output.read_text() == "verdict=superseded\n"
    assert not any("/annotations" in call for call in api.calls)
