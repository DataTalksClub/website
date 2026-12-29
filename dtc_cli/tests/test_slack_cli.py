"""Exercise the Slack review commands at the HTTP boundary."""

import json

import httpx
import pytest
from click.testing import CliRunner
from dtc_cli.cli import cli

API = "/api/v1/admin/slack/applications"
PREFIX = ["slack", "applications"]
TARGET = "a18f4395-1a73-43cd-8b12-cc0dd9188af5"
OTHER = "b2bcfe9c-aeed-4a82-bb18-7262fb5cd422"


@pytest.fixture
def invoke(monkeypatch, tmp_path):
    monkeypatch.setenv("DTC_URL", "https://controlled.example")
    monkeypatch.setenv("DTC_TOKEN", "test-token")
    monkeypatch.setenv("DTC_PROFILE_PATH", str(tmp_path / "profile.json"))

    def run(handler, *args, input=None):
        with httpx.Client(
            base_url="https://controlled.example",
            headers={"Authorization": "Bearer test-token"},
            transport=httpx.MockTransport(handler),
        ) as http:
            monkeypatch.setattr("dtc_cli.client._make_http_client", lambda *a, **k: http)
            return CliRunner().invoke(cli, [*PREFIX, *args], input=input)

    return run


def _application(public_id, state="pending"):
    return {
        "id": public_id,
        "user_id": 42,
        "sponsor_id": OTHER,
        "state": state,
        "approval_source": "staff" if state == "approved" else "",
        "email": "applicant@example.test",
        "application_code": "DTC-AB2345",
        "who": "Controlled applicant",
        "work": "",
        "what": "",
        "linkedin": None,
    }


def test_linkedin_verify_batch_sends_all_stdin_ids_in_one_call(invoke):
    responses = []
    outcome = {"results": [{"application_id": TARGET, "result": {"linkedin_status": "verified"}}]}

    def handler(request):
        responses.append(request)
        assert request.method == "POST"
        assert request.url.path == f"{API}/linkedin-verify-batch"
        assert request.headers["Idempotency-Key"] == "controlled-batch"
        assert json.loads(request.content) == {
            "application_ids": [TARGET, OTHER],
            "checklist": {
                "post_public": True,
                "author_is_claimed_profile": True,
                "profile_identity_verified": True,
                "post_matches_template_and_code": True,
            },
        }
        return httpx.Response(200, json=outcome)

    result = invoke(
        handler,
        "linkedin-verify-batch",
        "--ids-file",
        "-",
        "--post-public",
        "--author-matches",
        "--identity-verified",
        "--template-and-code-match",
        "--idempotency-key",
        "controlled-batch",
        input=f"{TARGET}\n{OTHER}\n",
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == outcome
    assert len(responses) == 1


def test_approve_batch_outputs_every_outcome_and_exits_nonzero_on_partial_failure(invoke):
    outcome = {
        "results": [
            {"application_id": TARGET, "error": {"code": "state_conflict", "message": "Stale."}},
            {"application_id": OTHER, "result": {"application": {"state": "approved"}}},
        ]
    }

    def handler(request):
        assert request.method == "POST"
        assert request.url.path == f"{API}/approve-batch"
        assert json.loads(request.content) == {"application_ids": [TARGET, OTHER]}
        return httpx.Response(200, json=outcome)

    result = invoke(handler, "approve-batch", "--id", TARGET, "--id", OTHER)
    assert result.exit_code == 1
    assert json.loads(result.output) == outcome


def test_linkedin_verify_batch_requires_every_checklist_flag(invoke):
    def handler(request):
        pytest.fail(f"Unexpected request to {request.url.path}")

    result = invoke(handler, "linkedin-verify-batch", "--id", TARGET, "--post-public")
    assert result.exit_code == 2
    assert "Verification requires all four checklist flags." in result.output


def test_review_sends_an_applicant_facing_rejection_reason(invoke):
    reason = "We couldn't verify the original vouch for your renewal request."

    def handler(request):
        assert request.method == "POST"
        assert request.url.path == f"{API}/{TARGET}/review"
        assert json.loads(request.content) == {
            "action": "reject",
            "expected_state": "pending",
            "reason": reason,
        }
        return httpx.Response(200, json={"application": {"id": TARGET, "state": "rejected"}})

    result = invoke(handler, "review", TARGET, "reject", "--reason", reason)
    assert result.exit_code == 0, result.output


def test_list_returns_summaries_and_cursor(invoke):
    def handler(request):
        assert request.method == "GET"
        assert request.url.path == API
        assert dict(request.url.params) == {"state": "pending", "after": "5", "limit": "10"}
        return httpx.Response(200, json={"applications": [_application(TARGET)], "next_after": 15})

    result = invoke(handler, "list", "--after", "5", "--limit", "10")
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["next_after"] == 15
    assert data["applications"] == [
        {
            "id": TARGET,
            "user_id": 42,
            "sponsor_id": OTHER,
            "state": "pending",
            "approval_source": "",
            "email": "applicant@example.test",
            "application_code": "DTC-AB2345",
        }
    ]


def test_list_with_evidence_returns_full_rows_in_one_request(invoke):
    with_linkedin = {
        **_application(TARGET),
        "linkedin": {
            "status": "submitted",
            "profile_url": "https://www.linkedin.com/in/synthetic-person/",
            "post_url": "https://www.linkedin.com/posts/synthetic-person_dtc",
        },
    }
    without_linkedin = {**_application(OTHER), "application_code": None}
    page = {"applications": [with_linkedin, without_linkedin], "next_after": 150}
    requests = []

    def handler(request):
        requests.append(request)
        assert request.method == "GET"
        assert request.url.path == API
        assert dict(request.url.params) == {"state": "pending", "after": "50", "limit": "100"}
        return httpx.Response(200, json=page)

    result = invoke(handler, "list", "--with-evidence", "--after", "50", "--limit", "100")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == page
    assert len(requests) == 1


def test_review_targets_exact_uuid_and_reads_back_evidence(invoke):
    state = "pending"
    attribution = {
        "heard_from": "other",
        "heard_from_label": "Other",
        "heard_from_other": "A study group",
    }

    def handler(request):
        nonlocal state
        assert request.headers["Authorization"] == "Bearer test-token"
        if request.method == "POST":
            assert request.url.path == f"{API}/{TARGET}/review"
            assert request.headers["Idempotency-Key"] == "controlled-review"
            assert json.loads(request.content) == {"action": "approve", "expected_state": "pending"}
            state = "approved"
            return httpx.Response(
                200,
                json={"application": {"id": TARGET, "state": state, "approval_source": "staff"}},
            )
        assert request.url.path == API
        assert request.url.params["attribution_for"] == TARGET
        if state == "approved" and request.url.params["state"] == "pending":
            return httpx.Response(200, json={"applications": [], "next_after": None})
        assert request.url.params["state"] == state
        if request.url.params["after"] == "0":
            return httpx.Response(
                200, json={"applications": [_application(OTHER, state)], "next_after": 100}
            )
        assert request.url.params["after"] == "100"
        return httpx.Response(
            200,
            json={
                "applications": [{**_application(TARGET, state), **attribution}],
                "next_after": None,
            },
        )

    pending = invoke(handler, "show", TARGET)
    assert pending.exit_code == 0, pending.output
    assert json.loads(pending.output) == {**_application(TARGET), **attribution}
    approved = invoke(
        handler, "review", TARGET, "approve", "--idempotency-key", "controlled-review"
    )
    assert approved.exit_code == 0, approved.output
    assert json.loads(approved.output)["application"] == {
        "id": TARGET,
        "state": "approved",
        "approval_source": "staff",
    }
    readback = invoke(handler, "show", TARGET)
    assert readback.exit_code == 0, readback.output
    assert json.loads(readback.output) == {**_application(TARGET, "approved"), **attribution}


def test_show_searches_every_state_when_uuid_is_missing(invoke):
    states = []

    def handler(request):
        assert request.url.path == API
        assert request.url.params["after"] == "0"
        states.append(request.url.params["state"])
        return httpx.Response(200, json={"applications": [], "next_after": None})

    result = invoke(handler, "show", TARGET)
    assert result.exit_code == 1
    assert "was not found in any state" in result.output
    assert states == ["pending", "approved", "joined", "rejected", "banned"]

    states.clear()
    result = invoke(handler, "show", TARGET, "--state", "approved")
    assert result.exit_code == 1
    assert "was not found in approved" in result.output
    assert states == ["approved"]


def test_review_surfaces_permission_refusal(invoke):
    def handler(request):
        assert request.url.path == f"{API}/{TARGET}/review"
        return httpx.Response(
            403, json={"error": {"code": "permission_denied", "message": "Scope required."}}
        )

    result = invoke(handler, "review", TARGET, "approve")
    assert result.exit_code == 1
    lines = result.output.splitlines()
    # The server's answer stays the first line; what follows says which scope
    # and permission the decision needed and how to sign in for it.
    assert lines[0] == "Error: permission_denied: Scope required."
    assert lines[1] == "Used DTC_TOKEN at https://controlled.example."
    assert "credential scope slack.applications.review" in result.output
    assert "slack_access.review_applications" in result.output
    assert "dtc login --url https://controlled.example" in result.output


def test_review_surfaces_owner_only_refusal(invoke):
    message = "Only Alexey can approve a Slack application on staff grounds."

    def handler(request):
        assert request.url.path == f"{API}/{TARGET}/review"
        assert json.loads(request.content) == {"action": "approve", "expected_state": "pending"}
        return httpx.Response(
            403, json={"error": {"code": "staff_approval_owner_only", "message": message}}
        )

    result = invoke(handler, "review", TARGET, "approve")
    assert result.exit_code == 1
    assert result.output.strip() == f"Error: staff_approval_owner_only: {message}"


def test_linkedin_correction_preserves_the_pending_application(invoke):
    def handler(request):
        assert request.url.path == f"{API}/{TARGET}/linkedin-review"
        assert json.loads(request.content) == {
            "outcome": "mismatch",
            "issue": "private",
            "expected_status": "submitted",
        }
        return httpx.Response(
            200, json={"application": {"state": "pending"}, "linkedin_status": "mismatched"}
        )

    result = invoke(handler, "linkedin-correct", TARGET, "private")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["application"]["state"] == "pending"


def test_linkedin_correction_records_a_profile_without_identity_verification(invoke):
    def handler(request):
        assert request.url.path == f"{API}/{TARGET}/linkedin-review"
        assert json.loads(request.content) == {
            "outcome": "mismatch",
            "issue": "unverified",
            "expected_status": "submitted",
        }
        return httpx.Response(
            200,
            json={
                "application": {"id": TARGET, "state": "pending"},
                "linkedin_status": "mismatched",
                "issue": "unverified",
            },
        )

    # The reason is offered and documented, and nothing else is accepted.
    shown = invoke(handler, "linkedin-correct", "--help")
    assert shown.exit_code == 0, shown.output
    assert "{missing|private|mismatched|unverified}" in "".join(shown.output.split())
    unknown = invoke(handler, "linkedin-correct", TARGET, "no-identity-proof")
    assert unknown.exit_code == 2
    result = invoke(handler, "linkedin-correct", TARGET, "unverified")
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["application"] == {"id": TARGET, "state": "pending"}
    assert json.loads(result.output)["issue"] == "unverified"


def test_linkedin_verification_requires_and_translates_all_four_checks(invoke):
    def handler(request):
        assert request.url.path == f"{API}/{TARGET}/linkedin-review"
        assert json.loads(request.content) == {
            "outcome": "verify",
            "expected_status": "submitted",
            "checklist": {
                "post_public": True,
                "author_is_claimed_profile": True,
                "profile_identity_verified": True,
                "post_matches_template_and_code": True,
            },
        }
        return httpx.Response(200, json={"linkedin_status": "verified"})

    flags = [
        "--post-public",
        "--author-matches",
        "--identity-verified",
        "--template-and-code-match",
    ]
    missing = invoke(handler, "linkedin-verify", TARGET, *flags[:-1])
    assert missing.exit_code == 2
    assert "all four checklist flags" in missing.output
    verified = invoke(handler, "linkedin-verify", TARGET, *flags)
    assert verified.exit_code == 0, verified.output
    assert json.loads(verified.output)["linkedin_status"] == "verified"
