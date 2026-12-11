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
