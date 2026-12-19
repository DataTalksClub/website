"""The outside watcher of the production mail canary: one alert per incident."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

import ci.mail_canary_watch as watch
from ci.heavy_failure_alert import EmailResult

ROOT = Path(__file__).resolve().parents[2]
REPO = "DataTalksClub/website"
FAILING = {
    "status": "failing",
    "stage": "send",
    "reason": "relay_http_error",
    "http_status": 403,
    "delivery_state": "dead",
    "canary": "2026121903",
    "checked_at": "2026-12-19T03:05:02+00:00",
}
OK = {"status": "ok", "canary": "2026121904", "relay_status": "delivered"}


class FakeGh:
    def __init__(self) -> None:
        self.issues: list[dict[str, Any]] = []
        self.closed: list[int] = []
        self.created = 0

    def __call__(self, args: list[str]) -> str:
        if args[:2] == ["issue", "list"]:
            return json.dumps(self.issues)
        if args[:2] == ["issue", "create"]:
            self.created += 1
            body = Path(args[args.index("--body-file") + 1]).read_text(encoding="utf-8")
            self.issues.append({"number": 77, "title": watch.ISSUE_TITLE, "body": body})
            return f"https://github.com/{REPO}/issues/77\n"
        if args[:2] == ["issue", "close"]:
            self.closed.append(int(args[2]))
            self.issues = [issue for issue in self.issues if issue["number"] != int(args[2])]
            return ""
        if args[0] == "api" and "--jq" in args:
            return str(self.issues[0]["body"])
        if args[0] == "api" and "PATCH" in args:
            self.issues[0]["body"] = next(a for a in args if a.startswith("body="))[5:]
            return ""
        raise AssertionError(args)


class Site:
    """The site's answer on /health/mail-canary; ``None`` is an unreachable site."""

    def __init__(self, report: dict[str, Any] | None) -> None:
        self.report = report

    def __call__(self, request: Any, timeout: float) -> Any:
        del timeout
        assert request.full_url == watch.DEFAULT_URL
        if self.report is None:
            raise OSError("connection refused")
        return io.BytesIO(json.dumps(self.report).encode())


@pytest.fixture
def notices(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, str]]:
    sent: list[dict[str, str]] = []

    def fake(**kwargs: str) -> EmailResult:
        sent.append(kwargs)
        return EmailResult(True, "relay", "message_id=1")

    monkeypatch.setattr(watch, "send_notice", fake)
    return sent


def tick(gh: FakeGh, report: dict[str, Any] | None) -> dict[str, Any]:
    return watch.run_watch(
        repository=REPO,
        run_id="9",
        run_url="https://github.com/DataTalksClub/website/actions/runs/9",
        gh_runner=gh,
        urlopen=Site(report),
    )


def test_alerts_once_when_failing_starts_and_once_when_it_recovers(
    notices: list[dict[str, str]],
) -> None:
    gh = FakeGh()

    assert tick(gh, OK)["status"] == "noop_green"
    assert tick(gh, FAILING)["status"] == "alerted"
    # Every later red tick of the same incident stays silent.
    assert tick(gh, FAILING)["status"] == "already_alerted"
    assert tick(gh, FAILING | {"reason": "relay_ack_unknown"})["status"] == "already_alerted"
    assert tick(gh, OK)["status"] == "recovered"
    assert tick(gh, OK)["status"] == "noop_green"

    assert [notice["kind"] for notice in notices] == [watch.ALERT_KIND, watch.RECOVERED_KIND]
    assert (gh.created, gh.closed) == (1, [77])
    alert = notices[0]
    assert "HTTP 403 relay_http_error" in alert["subject"]
    assert "http_status: 403" in alert["summary"]
    assert "trusted-caller IP sets" in alert["summary"]
    assert alert["key"] == "mail-canary:77"
    assert notices[1]["key"] == "mail-canary:77:recovered"


def test_a_stopped_canary_job_alerts_as_stale(notices: list[dict[str, str]]) -> None:
    gh = FakeGh()

    outcome = tick(gh, {"status": "stale", "reason": "canary_job_not_running"})

    assert outcome["status"] == "alerted"
    assert notices[0]["kind"] == watch.STALE_KIND
    assert "the canary job stopped running" in notices[0]["subject"]


@pytest.mark.parametrize(
    "report",
    [None, {"status": "disabled"}, {"status": "unknown"}, {"checks": {}}],
)
def test_an_unreadable_verdict_neither_opens_nor_closes_an_incident(
    notices: list[dict[str, str]], report: dict[str, Any] | None
) -> None:
    gh = FakeGh()
    tick(gh, FAILING)

    assert tick(gh, report)["status"] == "noop_neutral"
    assert (len(notices), gh.closed, len(gh.issues)) == (1, [], 1)


def test_an_unconfirmed_first_mail_is_retried_once(monkeypatch: pytest.MonkeyPatch) -> None:
    gh = FakeGh()
    results = [
        EmailResult(False, "none", "relay_and_msmtp_unavailable"),
        EmailResult(True, "msmtp", "sent"),
    ]
    keys: list[str] = []

    def fake(**kwargs: str) -> EmailResult:
        keys.append(kwargs["key"])
        return results.pop(0)

    monkeypatch.setattr(watch, "send_notice", fake)

    assert tick(gh, FAILING)["status"] == "email_failed"
    assert watch.MAIL_PENDING_MARKER in gh.issues[0]["body"]
    assert tick(gh, FAILING)["status"] == "alerted_retry"
    assert watch.MAIL_SENT_MARKER in gh.issues[0]["body"]
    assert tick(gh, FAILING)["status"] == "already_alerted"
    assert keys == ["mail-canary:77", "mail-canary:77"]


def test_a_drill_mails_without_touching_issues(notices: list[dict[str, str]]) -> None:
    gh = FakeGh()

    outcome = watch.run_watch(
        repository=REPO, run_id="9", run_url="u", drill=True, gh_runner=gh, urlopen=Site(FAILING)
    )

    assert outcome["status"] == "drill_mailed"
    assert notices[0]["kind"] == "mail_canary_watch_drill"
    assert (gh.created, gh.closed) == (0, [])


def test_the_notice_goes_through_the_ci_ops_mail(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, str]] = []

    def fake(**kwargs: str) -> EmailResult:
        calls.append(kwargs)
        return EmailResult(True, "relay", "ok")

    monkeypatch.setattr(watch, "deliver_ops_email", fake)

    watch.send_notice(kind="k", subject="s", summary="b", key="i")

    assert calls == [{"alert_kind": "k", "subject": "s", "summary": "b", "idempotency_key": "i"}]


def test_main_never_fails_the_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(**kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("gh is down")

    monkeypatch.setattr(watch, "run_watch", boom)

    assert watch.main([]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "error_type": "RuntimeError",
        "status": "watch_error",
    }


def test_the_workflow_runs_the_watcher_outside_the_production_host() -> None:
    data = yaml.safe_load((ROOT / ".github/workflows/mail-canary-watch.yml").read_text())
    triggers = data.get("on") or data.get(True)
    assert triggers["schedule"] == [{"cron": "11,26,41,56 * * * *"}]
    job = data["jobs"]["watch"]
    assert job["if"] == "github.ref == 'refs/heads/main'"
    assert data["permissions"] == {"contents": "read", "issues": "write"}
    step = job["steps"][-1]
    assert "python3 -m ci.mail_canary_watch" in step["run"]
    assert step["env"]["RELAY_OPS_ALERT_API_KEY"] == "${{ secrets.RELAY_OPS_ALERT_API_KEY }}"
