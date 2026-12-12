"""Unit tests for the staging consecutive-failure watcher (alert-triage core 10)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

import ci.staging_watch as sw
from ci.heavy_failure_alert import OPS_ALERT_RECIPIENT

ROOT = Path(__file__).resolve().parents[2]


class FakeGh:
    """Scripted `gh` replacement: endpoint -> response factory."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.runs: list[dict[str, Any]] = []
        self.main_head = "a" * 40
        self.artifacts: dict[str, list[str]] = {}
        self.jobs: dict[str, list[dict[str, Any]]] = {}
        self.issues: list[dict[str, Any]] = []
        self.created_issue_bodies: list[str] = []
        self.closed: list[int] = []
        self.patched_bodies: dict[int, str] = {}
        self._next_issue = 101

    def __call__(self, args: list[str]) -> str:
        self.calls.append(list(args))
        if args[0] == "api":
            path = args[1]
            if "actions/workflows/" in path and "/runs" in path:
                return json.dumps({"workflow_runs": self.runs})
            if path.startswith("repos/") and path.endswith("/commits/main?per_page=1"):
                return json.dumps({"sha": self.main_head})
            if "/actions/runs/" in path and path.endswith("/artifacts?per_page=30"):
                run_id = path.split("/actions/runs/")[1].split("/")[0]
                names = self.artifacts.get(run_id, [])
                return json.dumps({"artifacts": [{"name": n, "expired": False} for n in names]})
            if "/actions/runs/" in path and path.endswith("/jobs?per_page=30"):
                run_id = path.split("/actions/runs/")[1].split("/")[0]
                return json.dumps({"jobs": self.jobs.get(run_id, [])})
            if "/issues/" in path and "--jq" in args:
                number = int(path.rstrip("/").split("/issues/")[1].split("?")[0].split("/")[0])
                for issue in self.issues:
                    if issue.get("number") == number:
                        return str(issue.get("body") or "")
                return ""
            if "/issues/" in path and "-X" in args:
                number = int(path.rstrip("/").split("/issues/")[1].split("?")[0].split("/")[0])
                for pair in args:
                    if pair.startswith("body="):
                        self.patched_bodies[number] = pair[len("body=") :]
                        for issue in self.issues:
                            if issue.get("number") == number:
                                issue["body"] = pair[len("body=") :]
                return "{}"
            raise AssertionError(f"unexpected api path: {path}")
        if args[0] == "issue":
            if args[1] == "list":
                return json.dumps(self.issues)
            if args[1] == "create":
                body = ""
                if "--body" in args:
                    body = args[args.index("--body") + 1]
                elif "--body-file" in args:
                    with open(args[args.index("--body-file") + 1], encoding="utf-8") as fh:
                        body = fh.read()
                number = self._next_issue
                self._next_issue += 1
                self.issues.append({"number": number, "title": sw.ISSUE_TITLE, "body": body})
                self.created_issue_bodies.append(body)
                return f"https://github.com/o/r/issues/{number}\n"
            if args[1] == "close":
                self.closed.append(int(args[2]))
                self.issues = [i for i in self.issues if i.get("number") != int(args[2])]
                return ""
        raise AssertionError(f"unexpected gh call: {args}")


def _run(run_id: int, sha: str, conclusion: str, age_min: float = 10.0) -> dict[str, Any]:
    created = (datetime.now(UTC) - timedelta(minutes=age_min)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "id": run_id,
        "head_sha": sha,
        "conclusion": conclusion,
        "status": "completed",
        "created_at": created,
        "html_url": f"https://github.com/o/r/actions/runs/{run_id}",
    }


def _mailbox(monkeypatch) -> list[dict[str, Any]]:
    sent: list[dict[str, Any]] = []

    def fake_deliver(*, alert_kind, subject, summary, idempotency_key, **kwargs):
        assert kwargs.get("recipient", OPS_ALERT_RECIPIENT) == "dev@dtcdev.click"
        sent.append(
            {
                "alert_kind": alert_kind,
                "subject": subject,
                "summary": summary,
                "idempotency_key": idempotency_key,
            }
        )
        return type("R", (), {"delivered": True, "transport": "relay", "detail": "message_id=1"})()

    monkeypatch.setattr(sw, "deliver_ops_email", fake_deliver)
    return sent


def test_two_consecutive_failures_create_issue_and_mail(monkeypatch) -> None:
    gh = FakeGh()
    gh.runs = [
        _run(3, "c" * 40, "failure"),
        _run(2, "b" * 40, "failure"),
        _run(1, "a" * 40, "success"),
    ]
    gh.artifacts = {"1": [sw.CERTIFIED_ARTIFACT_NAME]}
    gh.main_head = "c" * 40
    gh.jobs = {
        "3": [
            {
                "name": sw.DEPLOY_JOB_NAME,
                "conclusion": "failure",
                "steps": [{"name": "Point staging at the pushed release", "conclusion": "failure"}],
            }
        ]
    }
    sent = _mailbox(monkeypatch)
    out = sw.run_watch(
        repository="o/r", run_id="3", run_url="http://x/3", sha="c" * 40, gh_runner=gh
    )
    assert out["status"] == "alerted"
    assert out["verdict"]["newest"] == "red"
    assert len(gh.created_issue_bodies) == 1
    assert sw.MAIL_PENDING_MARKER in gh.created_issue_bodies[0]
    assert len(sent) == 1
    assert "c" * 8 in sent[0]["subject"]
    assert sw.DEPLOY_JOB_NAME in sent[0]["summary"]
    assert "Point staging at the pushed release" in sent[0]["summary"]
    assert "http://x/3" in sent[0]["summary"]
    assert sent[0]["idempotency_key"].startswith("ci-staging:")
    assert out["verdict"]["red_streak"] == 2
    # Delivery flips the marker so the next red run stays silent.
    assert sw.MAIL_SENT_MARKER in gh.patched_bodies[101]


def test_red_with_open_issue_stays_silent(monkeypatch) -> None:
    gh = FakeGh()
    gh.runs = [_run(3, "c" * 40, "failure"), _run(2, "b" * 40, "failure")]
    gh.main_head = "c" * 40
    gh.issues = [{"number": 7, "title": sw.ISSUE_TITLE, "body": f"red\n{sw.MAIL_SENT_MARKER}\n"}]
    gh.jobs = {"3": []}
    sent = _mailbox(monkeypatch)
    out = sw.run_watch(
        repository="o/r", run_id="3", run_url="http://x/3", sha="c" * 40, gh_runner=gh
    )
    assert out["status"] == "already_alerted"
    assert sent == []
    assert gh.created_issue_bodies == []


def test_red_with_pending_marker_retries_same_key(monkeypatch) -> None:
    gh = FakeGh()
    gh.runs = [_run(3, "c" * 40, "failure"), _run(2, "b" * 40, "failure")]
    gh.main_head = "c" * 40
    gh.issues = [{"number": 7, "title": sw.ISSUE_TITLE, "body": f"red\n{sw.MAIL_PENDING_MARKER}\n"}]
    gh.jobs = {"3": []}
    sent = _mailbox(monkeypatch)
    out = sw.run_watch(
        repository="o/r", run_id="4", run_url="http://x/4", sha="c" * 40, gh_runner=gh
    )
    assert out["status"] == "alerted_retry"
    assert len(sent) == 1
    assert sent[0]["idempotency_key"] == "ci-staging:7"


def test_green_with_open_issue_recovers(monkeypatch) -> None:
    gh = FakeGh()
    gh.runs = [_run(4, "d" * 40, "success"), _run(3, "c" * 40, "failure")]
    gh.artifacts = {"4": [sw.CERTIFIED_ARTIFACT_NAME]}
    gh.main_head = "d" * 40
    gh.issues = [{"number": 7, "title": sw.ISSUE_TITLE, "body": "red"}]
    sent = _mailbox(monkeypatch)
    out = sw.run_watch(
        repository="o/r", run_id="4", run_url="http://x/4", sha="d" * 40, gh_runner=gh
    )
    assert out["status"] == "recovered"
    assert gh.closed == [7]
    assert len(sent) == 1
    assert sent[0]["alert_kind"] == sw.RECOVERED_KIND
    assert "d" * 40 in sent[0]["summary"]


def test_green_without_issue_is_noop(monkeypatch) -> None:
    gh = FakeGh()
    gh.runs = [_run(4, "d" * 40, "success")]
    gh.artifacts = {"4": [sw.CERTIFIED_ARTIFACT_NAME]}
    gh.main_head = "d" * 40
    sent = _mailbox(monkeypatch)
    out = sw.run_watch(
        repository="o/r", run_id="4", run_url="http://x/4", sha="d" * 40, gh_runner=gh
    )
    assert out["status"] == "noop_green"
    assert sent == []


def test_superseded_success_without_artifact_does_not_break_streak(monkeypatch) -> None:
    gh = FakeGh()
    gh.runs = [
        _run(5, "e" * 40, "failure"),
        _run(4, "d" * 40, "success"),  # superseded-skip: no artifact
        _run(3, "c" * 40, "failure"),
    ]
    gh.artifacts = {}
    gh.main_head = "e" * 40
    gh.jobs = {"5": []}
    sent = _mailbox(monkeypatch)
    out = sw.run_watch(
        repository="o/r", run_id="5", run_url="http://x/5", sha="e" * 40, gh_runner=gh
    )
    assert out["status"] == "alerted"
    assert out["verdict"]["red_streak"] == 2
    assert len(sent) == 1


def test_stale_single_failure_with_moved_main_alerts(monkeypatch) -> None:
    gh = FakeGh()
    gh.runs = [_run(3, "c" * 40, "failure", age_min=180.0)]
    gh.main_head = "f" * 40
    gh.jobs = {"3": []}
    sent = _mailbox(monkeypatch)
    out = sw.run_watch(
        repository="o/r", run_id="3", run_url="http://x/3", sha="c" * 40, gh_runner=gh
    )
    assert out["status"] == "alerted"
    assert out["verdict"]["stale"] is True
    assert sent[0]["alert_kind"] == sw.STALE_KIND


def test_drill_sends_mail_without_touching_issues(monkeypatch) -> None:
    gh = FakeGh()
    gh.runs = [_run(3, "c" * 40, "failure")]
    sent = _mailbox(monkeypatch)
    out = sw.run_watch(
        repository="o/r", run_id="3", run_url="http://x/3", sha="c" * 40, drill=True, gh_runner=gh
    )
    assert out["status"] == "drill_mailed"
    assert len(sent) == 1
    assert "DRILL" in sent[0]["subject"]
    assert gh.created_issue_bodies == [] and gh.closed == []


def _workflow(name: str) -> dict[str, Any]:
    return yaml.load(
        (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8"),
        Loader=yaml.BaseLoader,
    )


def test_watch_job_wired_after_certify_and_never_fails_the_run() -> None:
    jobs = _workflow("deploy-coolify.yml")["jobs"]
    watch = jobs["watch-staging"]
    assert set(watch["needs"]) >= {"deploy", "certify-release"}
    assert "always()" in str(watch["if"])
    assert int(watch["timeout-minutes"]) <= 5
    assert watch["permissions"].get("issues") == "write"
    script = "\n".join(
        step["run"] for step in watch["steps"] if isinstance(step, dict) and "run" in step
    )
    assert "python3 -m ci.staging_watch" in script
    assert "--require-email" not in script
    env: dict[str, Any] = {}
    for step in watch["steps"]:
        if isinstance(step, dict):
            env.update(step.get("env") or {})
    assert env.get("RELAY_OPS_ALERT_API_KEY") == "${{ secrets.RELAY_OPS_ALERT_API_KEY }}"
    assert env.get("GH_TOKEN") == "${{ github.token }}"


def test_scheduled_watch_covers_quiet_gaps_with_drill_input() -> None:
    data = _workflow("staging-watch.yml")
    crons = [t.get("cron") for t in data["on"]["schedule"]]
    assert crons == ["*/15 * * * *"]
    drill = data["on"]["workflow_dispatch"]["inputs"]["drill"]
    assert drill["default"] == "true"
    watch = data["jobs"]["watch"]
    assert int(watch["timeout-minutes"]) <= 5
    assert data["permissions"].get("issues") == "write"
    script = "\n".join(
        step["run"] for step in watch["steps"] if isinstance(step, dict) and "run" in step
    )
    assert "python3 -m ci.staging_watch" in script
    assert "--drill" in script
    env: dict[str, Any] = {}
    for step in watch["steps"]:
        if isinstance(step, dict):
            env.update(step.get("env") or {})
    assert env.get("RELAY_OPS_ALERT_API_KEY") == "${{ secrets.RELAY_OPS_ALERT_API_KEY }}"
