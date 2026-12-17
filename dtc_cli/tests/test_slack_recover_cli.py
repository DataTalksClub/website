"""Exercise the invite recovery commands at the HTTP boundary."""

import json

import httpx
import pytest
from click.testing import CliRunner
from dtc_cli.cli import cli

API = "/api/v1/admin/slack/recovery/invites"
APPLICATION = "6f1c2b8e-3c55-4f39-9b0e-0f6a0c7d2e11"
TOKEN = "b" * 64


@pytest.fixture
def invoke(monkeypatch, tmp_path):
    monkeypatch.setenv("DTC_URL", "https://controlled.example")
    monkeypatch.setenv("DTC_TOKEN", "test-token")
    monkeypatch.setenv("DTC_PROFILE_PATH", str(tmp_path / "profile.json"))

    def run(handler, *args):
        with httpx.Client(
            base_url="https://controlled.example",
            headers={"Authorization": "Bearer test-token"},
            transport=httpx.MockTransport(handler),
        ) as http:
            monkeypatch.setattr("dtc_cli.client._make_http_client", lambda *a, **k: http)
            return CliRunner().invoke(cli, ["slack", "recover", *args])

    return run


def test_preview_reads_back_one_application(invoke):
    def handler(request):
        assert request.method == "GET"
        assert request.url.path == API
        assert dict(request.url.params) == {
            "after": "0",
            "limit": "25",
            "application_id": APPLICATION,
        }
        return httpx.Response(200, json={"eligible_count": 1, "applications": []})

    result = invoke(handler, "preview", "--application-id", APPLICATION)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["eligible_count"] == 1


def test_apply_requires_explicit_confirmation(invoke):
    def handler(request):  # pragma: no cover - must not be reached
        raise AssertionError("no request without --yes")

    result = invoke(handler, "apply", APPLICATION, "--scope-token", TOKEN)
    assert result.exit_code != 0
    assert "--yes" in result.output


def test_apply_posts_one_application_with_a_stable_idempotency_key(invoke):
    keys = []

    def handler(request):
        assert request.method == "POST"
        assert request.url.path == API
        keys.append(request.headers["Idempotency-Key"])
        assert json.loads(request.content) == {
            "application_id": APPLICATION,
            "confirmed": True,
            "scope_token": TOKEN,
        }
        return httpx.Response(200, json={"invite_status": "active", "replayed": len(keys) > 1})

    for _ in range(2):
        result = invoke(handler, "apply", APPLICATION, "--scope-token", TOKEN, "--yes")
        assert result.exit_code == 0, result.output
    assert keys[0] == keys[1] == f"slack-invite-recovery:{APPLICATION}:{TOKEN[:16]}"


@pytest.mark.parametrize("browser", [False, True])
def test_recovery_login_and_whoami_use_only_the_recovery_profile(tmp_path, monkeypatch, browser):
    from dtc_cli.commands import slack_recover

    from dtc_cli import config

    origin = "https://datatalks.club"
    default = tmp_path / "credentials.json"
    monkeypatch.setenv("DTC_PROFILE_PATH", str(default))
    monkeypatch.delenv("DTC_URL", raising=False)
    monkeypatch.delenv("DTC_TOKEN", raising=False)
    config.write_profile({"url": "https://prod.datatalks.club", "token": "ordinary-token"})
    reviewer = config.slack_reviewer_profile_path()
    config.write_profile({"url": origin, "token": "reviewer-token"}, reviewer)

    def device(base, label):
        assert base == origin
        assert label == "DTC Slack invite recovery"
        return {"token": "recovery-token"}

    def factory(base_url, token, **kwargs):
        assert token == "recovery-token"

        def handler(request):
            assert request.url.path == API
            assert request.url.params["application_id"] == "00000000-0000-0000-0000-000000000000"
            return httpx.Response(
                404,
                json={"error": {"code": "not_found", "message": "The application was not found."}},
            )

        return httpx.Client(base_url=base_url, transport=httpx.MockTransport(handler))

    monkeypatch.setattr(slack_recover, "device_credential", device)
    monkeypatch.setattr("dtc_cli.client._make_http_client", factory)
    runner = CliRunner()
    command = ["slack", "recover", "login", "--url", origin]
    if not browser:
        command.append("--token-stdin")
    login = runner.invoke(cli, command, input="" if browser else "recovery-token")
    assert login.exit_code == 0, login.output
    whoami = runner.invoke(cli, ["slack", "recover", "whoami"])
    assert whoami.exit_code == 0, whoami.output
    assert json.loads(whoami.output)["profile_kind"] == "recovery"
    assert config.read_profile()["token"] == "ordinary-token"
    assert config.read_profile(reviewer)["token"] == "reviewer-token"


@pytest.mark.parametrize("status, code", [(403, "permission_denied"), (404, "not_found")])
def test_recovery_login_refusal_preserves_saved_profiles(tmp_path, monkeypatch, status, code):
    from dtc_cli import config

    origin = "https://datatalks.club"
    monkeypatch.setenv("DTC_PROFILE_PATH", str(tmp_path / "credentials.json"))
    monkeypatch.delenv("DTC_URL", raising=False)
    path = config.slack_recovery_profile_path()
    config.write_profile(
        {"url": origin, "token": "previous-token", "purpose": config.SLACK_RECOVERY_PURPOSE}, path
    )

    def denied(request):
        return httpx.Response(status, json={"error": {"code": code, "message": "Not found."}})

    with httpx.Client(base_url=origin, transport=httpx.MockTransport(denied)) as http:
        monkeypatch.setattr("dtc_cli.client._make_http_client", lambda *a, **k: http)
        result = CliRunner().invoke(
            cli, ["slack", "recover", "login", "--token-stdin"], input="wrong-token"
        )
    assert result.exit_code == 1
    assert code in result.output
    assert "Nothing was saved" in result.output
    assert config.read_profile(path)["token"] == "previous-token"


def test_explicit_recovery_token_uses_default_origin_when_only_recovery_profile_exists(
    tmp_path, monkeypatch
):
    from dtc_cli import config

    monkeypatch.setenv("DTC_PROFILE_PATH", str(tmp_path / "credentials.json"))
    monkeypatch.delenv("DTC_URL", raising=False)
    monkeypatch.setenv("DTC_TOKEN", "operator-token")
    config.write_profile(
        {"url": "https://other.example", "token": "recovery-token"},
        config.slack_recovery_profile_path(),
    )

    def factory(origin, token, **kwargs):
        assert origin == "https://datatalks.club"
        assert token == "operator-token"
        return httpx.Client(
            base_url=origin,
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})),
        )

    monkeypatch.setattr("dtc_cli.client._make_http_client", factory)
    result = CliRunner().invoke(cli, ["slack", "recover", "whoami"])
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("owns_profile", [False, True])
def test_logout_removes_only_the_owned_recovery_profile(tmp_path, monkeypatch, owns_profile):
    from dtc_cli import config

    monkeypatch.setenv("DTC_PROFILE_PATH", str(tmp_path / "credentials.json"))
    path = config.slack_recovery_profile_path()
    config.write_profile(
        {"purpose": config.SLACK_RECOVERY_PURPOSE if owns_profile else "unrelated"}, path
    )

    result = CliRunner().invoke(cli, ["logout"])
    assert result.exit_code == 0, result.output
    assert path.exists() is not owns_profile
