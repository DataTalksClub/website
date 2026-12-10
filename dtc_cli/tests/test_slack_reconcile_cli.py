"""Exercise the already-member reconciliation commands at the HTTP boundary."""

import json

import httpx
import pytest
from click.testing import CliRunner
from dtc_cli.cli import cli

API = "/api/v1/admin/slack/reconciliation/already-members"
TOKEN = "a" * 64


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
            return CliRunner().invoke(cli, ["slack", "reconcile", *args])

    return run


def test_preview_is_a_read_only_get(invoke):
    seen = []

    def handler(request):
        seen.append(request)
        assert request.method == "GET"
        assert request.url.path == API
        assert dict(request.url.params) == {"after": "0", "limit": "10"}
        return httpx.Response(200, json={"eligible_count": 1, "scope_token": TOKEN})

    result = invoke(handler, "preview", "--limit", "10")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["scope_token"] == TOKEN
    assert len(seen) == 1


def test_apply_requires_explicit_confirmation(invoke):
    def handler(request):  # pragma: no cover - must not be reached
        raise AssertionError("no request without --yes")

    result = invoke(handler, "apply", "--expected-count", "1", "--scope-token", TOKEN)
    assert result.exit_code != 0
    assert "--yes" in result.output


def test_apply_posts_the_previewed_scope_with_an_idempotency_key(invoke):
    def handler(request):
        assert request.method == "POST"
        assert request.url.path == API
        assert request.headers["Idempotency-Key"] == "retry-1"
        assert json.loads(request.content) == {
            "confirmed": True,
            "expected_count": 1,
            "scope_token": TOKEN,
        }
        return httpx.Response(200, json={"reconciled_count": 1, "replayed": False})

    result = invoke(
        handler,
        "apply",
        "--expected-count",
        "1",
        "--scope-token",
        TOKEN,
        "--yes",
        "--idempotency-key",
        "retry-1",
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["reconciled_count"] == 1
