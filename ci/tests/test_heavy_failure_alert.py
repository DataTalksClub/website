"""Unit tests for scheduled heavy failure & lag alerting (AC4, AC19)."""

from __future__ import annotations

import io
import json
import subprocess
from datetime import UTC, datetime
from typing import Any

import pytest

from ci.heavy_failure_alert import (
    DEFAULT_ISSUE_TITLE,
    OPS_ALERT_RECIPIENT,
    EmailResult,
    build_idempotency_key,
    deliver_ops_email,
    main,
    send_via_relay,
    sync_tracking_issue,
    validate_ops_recipient,
)


class _FakeHttpResponse:
    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.status = status
        self._raw = json.dumps(body).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *_: object) -> None:
        return None


def test_validate_ops_recipient_allows_only_dev_mailbox() -> None:
    assert validate_ops_recipient("  DEV@dtcdev.click ") == OPS_ALERT_RECIPIENT
    with pytest.raises(ValueError):
        validate_ops_recipient("someone@gmail.com")


def test_send_via_relay_posts_ops_alert_template_and_parses_message_id() -> None:
    captured: dict[str, Any] = {}

    def fake_urlopen(req: Any, timeout: int = 20) -> _FakeHttpResponse:
        captured["url"] = req.full_url
        captured["auth"] = req.get_header("Authorization")
        captured["payload"] = json.loads(req.data.decode("utf-8"))
        captured["timeout"] = timeout
        return _FakeHttpResponse(202, {"message": {"id": 98765, "status": "queued"}})

    res = send_via_relay(
        alert_kind="scheduled_heavy_failure",
        alert_summary="Failed jobs: playwright-full",
        idempotency_key="ci-heavy:123",
        api_key="secret-token",
        urlopen=fake_urlopen,
    )
    assert res.delivered is True
    assert res.transport == "relay"
    assert res.detail == "message_id=98765"
    assert captured["url"] == "https://relay.datatalks.club/api/transactional/send"
    assert captured["auth"] == "Bearer secret-token"
    assert captured["payload"]["email"] == OPS_ALERT_RECIPIENT
    assert captured["payload"]["template_key"] == "ops-alert"
    # The dedicated alerts@dtcdev.click sender id, never the client default
    # hello@datatalks.club that the dev mailbox refuses.
    assert captured["payload"]["from_email"] == "ops-alerts"


def test_deliver_ops_email_sends_relay_with_alerts_sender_first() -> None:
    payloads: list[dict[str, Any]] = []

    def fake_urlopen(req: Any, timeout: int = 20) -> _FakeHttpResponse:
        payloads.append(json.loads(req.data.decode("utf-8")))
        return _FakeHttpResponse(202, {"message": {"id": 7, "status": "queued"}})

    res = deliver_ops_email(
        alert_kind="prod_deploy_lag",
        subject="[DTC website] prod lag > 15m",
        summary="prod lags main",
        idempotency_key="lag:1",
        api_key="relay-key-present",
        urlopen=fake_urlopen,
        runner=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("msmtp must not be used")),
    )
    assert res.delivered is True
    assert res.transport == "relay"
    assert payloads[0]["from_email"] == "ops-alerts"
    assert payloads[0]["email"] == OPS_ALERT_RECIPIENT


def test_deliver_ops_email_falls_back_to_msmtp_alerts_sender() -> None:
    calls: list[list[str]] = []
    inputs: list[str] = []

    def fake_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        inputs.append(kwargs["input"])
        assert f"To: {OPS_ALERT_RECIPIENT}" in kwargs["input"]
        return subprocess.CompletedProcess(cmd, 0, "", "")

    res = deliver_ops_email(
        alert_kind="prod_deploy_lag",
        subject="[DTC website] prod lag > 15m",
        summary=(
            "prod <lags> main\n"
            "Run: https://github.com/DataTalksClub/website/actions/runs/1\n\n"
            "Second paragraph."
        ),
        idempotency_key="lag:1",
        api_key="",
        msmtp_ssh_host="contabo-a",
        runner=fake_runner,
        urlopen=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("relay needs a key")),
    )
    assert res.delivered is True
    assert res.transport == "msmtp"
    assert calls and "contabo-a" in calls[0]
    assert calls[0][-4:] == ["-f", "alerts@dtcdev.click", "--", OPS_ALERT_RECIPIENT]
    assert "From: DTC Alerts <alerts@dtcdev.click>" in inputs[0]
    assert "multipart/alternative" in inputs[0]
    assert "<p>prod &lt;lags&gt; main<br>Run: <a href=" in inputs[0]
    assert "<p>Second paragraph.</p>" in inputs[0]


def test_deliver_ops_email_surfaces_relay_http_error_detail() -> None:
    import urllib.error

    def fake_urlopen(_req: Any, timeout: int = 20) -> Any:
        raise urllib.error.HTTPError(
            "https://relay.datatalks.club/api/transactional/send",
            403,
            "Forbidden",
            {},  # type: ignore[arg-type]
            io.BytesIO(b'{"error":"invalid_scope"}'),
        )

    def fake_runner(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, "", "")

    res = deliver_ops_email(
        alert_kind="prod_deploy_lag",
        subject="[DTC website] test",
        summary="summary",
        idempotency_key="lag:2",
        api_key="bad-key",
        urlopen=fake_urlopen,
        runner=fake_runner,
    )
    assert res.delivered is False
    assert 'relay=http_403:{"error":"invalid_scope"}' in res.detail
    assert "msmtp=exit_1" in res.detail


def test_sync_tracking_issue_deduplicates_open_issue_and_closes_on_recovery() -> None:
    gh_calls: list[list[str]] = []
    open_issues: list[dict[str, Any]] = []

    def fake_gh(args: list[str]) -> str:
        gh_calls.append(args)
        if args[:2] == ["issue", "list"]:
            return json.dumps(open_issues)
        if args[:2] == ["issue", "create"]:
            open_issues.append({"number": 612, "title": DEFAULT_ISSUE_TITLE})
            return "https://github.com/DataTalksClub/website/issues/612\n"
        return ""

    first = sync_tracking_issue(
        repository="DataTalksClub/website",
        failed=True,
        sha="a" * 40,
        run_url="https://github.com/DataTalksClub/website/actions/runs/1",
        failed_jobs=["playwright-full"],
        gh_runner=fake_gh,
    )
    assert first.startswith("created:")

    # Second failure updates existing issue #612 instead of opening a duplicate.
    second = sync_tracking_issue(
        repository="DataTalksClub/website",
        failed=True,
        sha="b" * 40,
        run_url="https://github.com/DataTalksClub/website/actions/runs/2",
        failed_jobs=["django-full"],
        gh_runner=fake_gh,
    )
    assert second == "commented:612"

    # Recovery closes issue #612 naming the recovering commit.
    recovered = sync_tracking_issue(
        repository="DataTalksClub/website",
        failed=False,
        sha="c" * 40,
        run_url="https://github.com/DataTalksClub/website/actions/runs/3",
        failed_jobs=[],
        gh_runner=fake_gh,
    )
    assert recovered == "closed:612"
    close_call = gh_calls[-1]
    assert close_call[:3] == ["issue", "close", "612"]
    assert "c" * 40 in io.StringIO(" ".join(close_call)).getvalue()


def test_sync_tracking_issue_skips_github_mutations_for_drill_runs() -> None:
    gh_calls: list[list[str]] = []

    def fail_if_called(args: list[str]) -> str:
        gh_calls.append(args)
        raise AssertionError(f"gh must not be called for drill runs: {args}")

    assert (
        sync_tracking_issue(
            repository="DataTalksClub/website",
            failed=True,
            sha="a" * 40,
            run_url="https://github.com/DataTalksClub/website/actions/runs/99",
            failed_jobs=["failure-drill"],
            drill=True,
            gh_runner=fail_if_called,
        )
        == "skipped:drill"
    )
    assert (
        sync_tracking_issue(
            repository="DataTalksClub/website",
            failed=False,
            sha="a" * 40,
            run_url="https://github.com/DataTalksClub/website/actions/runs/99",
            failed_jobs=[],
            drill=True,
            gh_runner=fail_if_called,
        )
        == "skipped:drill"
    )
    assert gh_calls == []


def test_build_idempotency_key_is_deterministic_per_run_and_bucketed_locally() -> None:
    # Retrying the same workflow run produces the exact same Relay idempotency key.
    k1 = build_idempotency_key(
        kind_prefix="scheduled_heavy_drill",
        run_id="47865830641",
        sha="ed2a50496fc0b6d0c3b9ff52f774d6f17c381f3e",
    )
    k2 = build_idempotency_key(
        kind_prefix="scheduled_heavy_drill",
        run_id="47865830641",
        sha="ed2a50496fc0b6d0c3b9ff52f774d6f17c381f3e",
    )
    assert k1 == k2 == "ci-heavy:scheduled_heavy_drill:47865830641"

    # Local CLI invocations without a run_id share a 5-minute hysteresis bucket.
    t0 = datetime(2026, 12, 7, 18, 0, 10, tzinfo=UTC)
    t1 = datetime(2026, 12, 7, 18, 4, 50, tzinfo=UTC)
    assert build_idempotency_key(
        kind_prefix="scheduled_heavy_drill", run_id="0", sha="abcdef1234567890", now=t0
    ) == build_idempotency_key(
        kind_prefix="scheduled_heavy_drill", run_id="0", sha="abcdef1234567890", now=t1
    )

    assert (
        build_idempotency_key(
            kind_prefix="scheduled_heavy_drill",
            run_id="123",
            sha="abcdef1234567890",
            explicit_key="custom-key",
        )
        == "custom-key"
    )


def test_main_drill_routes_to_ops_only_and_skips_issue(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    captured: dict[str, Any] = {}

    def fake_deliver(**kwargs: Any) -> EmailResult:
        captured.update(kwargs)
        return EmailResult(True, "relay", "message_id=424242")

    def fail_issue(**_kwargs: Any) -> str:
        raise AssertionError("sync_tracking_issue must not run for --drill")

    monkeypatch.setattr("ci.heavy_failure_alert.deliver_ops_email", fake_deliver)
    monkeypatch.setattr("ci.heavy_failure_alert.sync_tracking_issue", fail_issue)

    rc = main(
        [
            "--repository",
            "DataTalksClub/website",
            "--sha",
            "a" * 40,
            "--run-id",
            "987654321",
            "--status",
            "failure",
            "--drill",
            "--require-email",
            "--failed-job",
            "failure-drill",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "alerted"
    assert out["recipient"] == OPS_ALERT_RECIPIENT
    assert out["drill"] is True
    assert out["alert_kind"] == "scheduled_heavy_drill"
    assert out["issue"] == "skipped:drill"
    assert out["detail"] == "message_id=424242"
    assert out["idempotency_key"] == "ci-heavy:scheduled_heavy_drill:987654321"
    assert captured["alert_kind"] == "scheduled_heavy_drill"
    assert captured["idempotency_key"] == "ci-heavy:scheduled_heavy_drill:987654321"
