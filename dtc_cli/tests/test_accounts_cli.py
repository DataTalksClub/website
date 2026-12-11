"""Exercise ``dtc accounts reset-test-user`` at the HTTP boundary."""

import json

import httpx
import pytest
from click.testing import CliRunner
from dtc_cli.cli import cli

RESET_API = "/api/accounts/reset-test-user/"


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
            return CliRunner().invoke(cli, ["accounts", *args])

    return run


def test_reset_test_user_posts_email_and_emits_summary(invoke):
    def handler(request):
        assert request.method == "POST"
        assert request.url.path == RESET_API
        assert json.loads(request.content) == {"email": "orin.vale.ops@gmail.com"}
        return httpx.Response(
            200,
            json={
                "email": "orin.vale.ops@gmail.com",
                "deleted": True,
                "reason": "deleted",
                "deleted_user_ids": [42],
                "deleted_counts": {"accounts.User": 1},
                "unlinked_counts": {},
            },
        )

    result = invoke(handler, "reset-test-user", "orin.vale.ops@gmail.com")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["deleted"] is True
    assert data["deleted_user_ids"] == [42]
