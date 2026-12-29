"""Unit tests for the ``dtc`` CLI."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner
from dtc_cli.cli import cli
from dtc_cli.config import ConfigError, resolve_origin


def test_cli_help() -> None:
    runner = CliRunner()
    result = runner.invoke(cli, ["--help"])
    assert result.exit_code == 0
    assert "events" in result.output
    assert "login" in result.output


def test_apex_is_the_default_origin_without_overriding_saved_profiles(monkeypatch) -> None:
    monkeypatch.delenv("DTC_URL", raising=False)
    with patch("dtc_cli.config.read_profile", return_value={}):
        assert resolve_origin() == "https://datatalks.club"
    with patch("dtc_cli.config.read_profile", return_value={"url": "https://dev.datatalks.club"}):
        assert resolve_origin() == "https://dev.datatalks.club"
        assert resolve_origin("https://datatalks.club") == "https://datatalks.club"
    for args in (["--help"], ["login", "--help"]):
        result = CliRunner().invoke(cli, args)
        assert result.exit_code == 0
        assert "https://datatalks.club" in result.output


def test_whoami_reports_unreadable_profile_as_a_cli_error() -> None:
    message = "Credential profile is accessible to other Windows accounts."
    with patch("dtc_cli.commands.auth.read_profile", side_effect=ConfigError(message)):
        result = CliRunner().invoke(cli, ["whoami"])
    assert result.exit_code == 1
    assert result.output == f"Error: {message}\n"


PNG_BYTES = b"\x89PNG\r\n\x1a\n" + (b"x" * 10_000)
CREATE_ARGS = [
    "events",
    "create",
    "--title",
    "Test Event",
    "--type",
    "webinar",
    "--description",
    "What it is about.",
    "--start-datetime",
    "2026-12-01T17:00:00+01:00",
    "--speakers",
    "alexeygrigorev",
    "--sponsor-sharing",
    "--collect-company",
    "--reminder-intervals",
    "24h",
]


LARGE_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + (b"x" * 790_000)


def test_events_create_sends_the_picture_staged_then_the_event(tmp_path) -> None:
    banner = tmp_path / "banner.png"
    banner.write_bytes(LARGE_PNG_BYTES)
    runner = CliRunner()
    fake_client = MagicMock()
    fake_client.post.return_value = {
        "event": {"id": "11111111-1111-1111-1111-111111111111", "public_id": 999}
    }
    with patch("dtc_cli.commands.events.get_client", return_value=fake_client):
        result = runner.invoke(cli, [*CREATE_ARGS, "--banner", str(banner)])
    assert result.exit_code == 0, result.output
    calls = fake_client.post.call_args_list
    # A ~790 KB picture in 96 KiB chunks: nine staged chunks, then the create
    # call -- 10 requests where 4 KB chunks took 194 (intake cc786590).
    assert len(calls) == 10
    chunks = [c.kwargs["json_body"]["picture_chunk"] for c in calls[:9]]
    assert {chunk["upload_id"] for chunk in chunks} == {chunks[0]["upload_id"]}
    assert [chunk["chunk_index"] for chunk in chunks] == list(range(9))
    assert {chunk["chunk_count"] for chunk in chunks} == {9}
    assert calls[0].kwargs["extra_headers"] is None
    assert calls[1].kwargs["extra_headers"] == {"X-Banner-Upload-Chunk": "1"}
    path, body = calls[9].args[0], calls[9].kwargs["json_body"]
    assert path == "/api/v1/admin/events"
    assert body["picture"] == {"upload_id": chunks[0]["upload_id"]}
    assert body["title"] == "Test Event"
    assert body["type"] == "webinar"
    assert body["speakers"] == ["alexeygrigorev"]
    assert body["sponsor_sharing_enabled"] is True
    assert body["collect_company"] is True
    assert body["reminder_intervals"] == "24h"
    assert body["publish"] is True


def test_events_create_renders_the_standard_picture_without_banner(tmp_path) -> None:
    runner = CliRunner()
    fake_client = MagicMock()
    fake_client.post.return_value = {"event": {"id": "x"}}

    def fake_render(body, *, client, generator_dir, output):
        assert body["title"] == "Test Event"
        output.write_bytes(PNG_BYTES[:100])
        return output

    with (
        patch("dtc_cli.commands.events.get_client", return_value=fake_client),
        patch("dtc_cli.commands.events.render_standard_picture", side_effect=fake_render),
    ):
        result = runner.invoke(cli, CREATE_ARGS)
    assert result.exit_code == 0, result.output
    calls = fake_client.post.call_args_list
    assert len(calls) == 2
    assert calls[0].kwargs["json_body"]["picture_chunk"]["content_type"] == "image/png"
    assert "upload_id" in calls[1].kwargs["json_body"]["picture"]


def test_events_create_requires_a_description() -> None:
    runner = CliRunner()
    args = [a for a in CREATE_ARGS if a not in {"--description", "What it is about."}]
    with patch("dtc_cli.commands.events.get_client", return_value=MagicMock()):
        result = runner.invoke(cli, args)
    assert result.exit_code == 2
    assert "description" in result.output


def test_picture_labels_use_the_events_timezone() -> None:
    from dtc_cli.commands.events import _picture_labels

    assert _picture_labels("2022-12-13T16:00:00+00:00", "Europe/Berlin") == (
        "Tue 13 Dec 2022",
        "17:00 CET",
    )


def test_events_export_registrants_csv(tmp_path) -> None:
    runner = CliRunner()
    fake_client = MagicMock()
    fake_client.get.return_value = {
        "items": [
            {
                "email": "a@example.com",
                "display_name": "Alice",
                "status": "confirmed",
                "company": "Acme",
                "newsletter_consent": True,
                "sponsor_sharing_consent": True,
                "created_at": "2026-11-15T12:00:00+00:00",
                "verified_at": "2026-11-15T12:01:00+00:00",
                "attended_at": None,
            }
        ]
    }
    out_file = tmp_path / "regs.csv"
    with patch("dtc_cli.commands.events.get_client", return_value=fake_client):
        result = runner.invoke(
            cli,
            [
                "events",
                "export-registrants",
                "11111111-1111-1111-1111-111111111111",
                "--output",
                str(out_file),
            ],
        )
    assert result.exit_code == 0, result.output
    content = out_file.read_text(encoding="utf-8")
    assert "a@example.com" in content
    assert "Acme" in content
    assert json.loads(result.output)["exported"] == 1


MESSAGE_ARGS = [
    "events",
    "message",
    "479",
    "--subject",
    "New time",
    "--body",
    "We moved the event.",
    "--audience",
    "confirmed",
]
MESSAGE_PATH = "/api/v1/admin/events/479/message"
MESSAGE_REQUEST = {"subject": "New time", "body": "We moved the event.", "audience": "confirmed"}
# The same cutoff as the operator writes it (CET) and as the server echoes it (UTC).
CUTOFF = "2026-12-10T15:32:05+01:00"
CUTOFF_UTC = "2026-12-10T14:32:05+00:00"
SCOPED_PREVIEW = {
    "event_id": "11111111-1111-1111-1111-111111111111",
    "dry_run": True,
    "audience": "confirmed",
    "registered_before": CUTOFF_UTC,
    "recipient_count": 97,
    "queued": 0,
}


def test_events_message_dry_run_shows_the_cutoff_date_and_the_scoped_count() -> None:
    fake_client = MagicMock()
    fake_client.post.return_value = SCOPED_PREVIEW

    with patch("dtc_cli.commands.events.get_client", return_value=fake_client):
        result = CliRunner().invoke(
            cli, [*MESSAGE_ARGS, "--registered-before", CUTOFF, "--dry-run"]
        )

    assert result.exit_code == 0, result.output
    fake_client.post.assert_called_once_with(
        MESSAGE_PATH, json_body={**MESSAGE_REQUEST, "registered_before": CUTOFF, "dry_run": True}
    )
    assert json.loads(result.stdout) == SCOPED_PREVIEW
    assert "@" not in result.output


def test_events_message_without_a_cutoff_keeps_the_existing_requests() -> None:
    fake_client = MagicMock()
    fake_client.post.return_value = {**SCOPED_PREVIEW, "registered_before": None}

    with patch("dtc_cli.commands.events.get_client", return_value=fake_client):
        preview = CliRunner().invoke(cli, [*MESSAGE_ARGS, "--dry-run"])
        sent = CliRunner().invoke(cli, MESSAGE_ARGS)

    assert preview.exit_code == 0, preview.output
    assert sent.exit_code == 0, sent.output
    # One request each, neither carrying the cutoff: the existing workflow.
    assert [call.kwargs["json_body"] for call in fake_client.post.call_args_list] == [
        {**MESSAGE_REQUEST, "dry_run": True},
        {**MESSAGE_REQUEST, "dry_run": False},
    ]


def test_events_message_checks_the_scoped_preview_before_it_sends() -> None:
    receipt = {**SCOPED_PREVIEW, "dry_run": False, "queued": 97}
    fake_client = MagicMock()
    fake_client.post.side_effect = [SCOPED_PREVIEW, receipt]

    with patch("dtc_cli.commands.events.get_client", return_value=fake_client):
        result = CliRunner().invoke(cli, [*MESSAGE_ARGS, "--registered-before", CUTOFF])

    assert result.exit_code == 0, result.output
    # The preview is the same request with dry_run on; the receipt is the send's.
    assert [call.kwargs["json_body"] for call in fake_client.post.call_args_list] == [
        {**MESSAGE_REQUEST, "registered_before": CUTOFF, "dry_run": True},
        {**MESSAGE_REQUEST, "registered_before": CUTOFF, "dry_run": False},
    ]
    assert json.loads(result.stdout) == receipt
    assert f"Scoped preview: 97 recipient(s) registered before {CUTOFF_UTC}. Sending." in (
        result.stderr
    )


def test_events_message_refuses_a_reply_that_does_not_confirm_the_cutoff() -> None:
    whole_audience = {
        "event_id": "11111111-1111-1111-1111-111111111111",
        "dry_run": True,
        "audience": "confirmed",
        "recipient_count": 214,
        "queued": 0,
    }
    other_instant = {**SCOPED_PREVIEW, "registered_before": "2026-12-09T14:32:05+00:00"}

    for unconfirmed in (
        whole_audience,
        {**whole_audience, "registered_before": None},
        other_instant,
    ):
        fake_client = MagicMock()
        fake_client.post.return_value = unconfirmed
        with patch("dtc_cli.commands.events.get_client", return_value=fake_client):
            preview = CliRunner().invoke(
                cli, [*MESSAGE_ARGS, "--registered-before", CUTOFF, "--dry-run"]
            )
            # A send stops at its preview: the request that can send is never made.
            fake_client.post.reset_mock()
            send = CliRunner().invoke(cli, [*MESSAGE_ARGS, "--registered-before", CUTOFF])

        assert preview.exit_code == 1, preview.output
        assert "did not confirm --registered-before" in preview.output
        assert "Nothing was sent." in preview.output
        assert "recipient_count" not in preview.output
        assert send.exit_code == 1, send.output
        assert "Nothing was sent." in send.output
        assert [
            call.kwargs["json_body"]["dry_run"] for call in fake_client.post.call_args_list
        ] == [True]


def _device_transport(seen: list[str], token_responses: list):
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/api/auth/device":
            return httpx.Response(
                200,
                json={
                    "device_code": "dc",
                    "user_code": "ABCD-EFGH",
                    "verification_uri": "https://x/device",
                    "expires_in": 600,
                    "interval": 1,
                },
            )
        if request.url.path == "/api/auth/device/token":
            item = token_responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def _patched_httpx(transport):
    import httpx
    from dtc_cli.commands import auth

    return patch.object(
        auth, "make_http_client", lambda url: httpx.Client(base_url=url, transport=transport)
    )


def test_device_login_runs_the_shared_community_base_loop() -> None:
    """dtc login has no loop of its own: it runs community_base.device_login."""
    import community_base.device_login as shared
    import dtc_device_login
    from dtc_cli.commands import auth

    assert auth.device_login is shared.device_login
    assert auth.DeviceLoginError is dtc_device_login.DeviceLoginError


def test_device_login_uses_server_routes_and_retries_network_errors() -> None:
    """Shared routes (slashless, /token to poll); a dropped connection is retried."""
    import httpx
    from dtc_cli.commands import auth

    seen: list[str] = []
    transport = _device_transport(
        seen,
        [httpx.ConnectError("TLS handshake timeout"), httpx.Response(200, json={"token": "tok"})],
    )
    with _patched_httpx(transport):
        token = auth._device_login("https://x", "t")
    assert token == {"token": "tok"}
    assert seen == ["/api/auth/device", "/api/auth/device/token", "/api/auth/device/token"]


def test_device_login_denial_shows_the_shared_concrete_error() -> None:
    import httpx

    seen: list[str] = []
    denial = httpx.Response(
        400,
        json={
            "error": "access_denied",
            "error_description": "The approving account cannot get a CLI credential: "
            "approver needs course launch or event management read access",
        },
    )
    transport = _device_transport(seen, [denial])
    with _patched_httpx(transport):
        result = CliRunner().invoke(cli, ["login", "--url", "https://x", "--label", "t"])
    assert result.exit_code == 1
    assert "Confirm this code:  ABCD-EFGH" in result.output
    assert (
        "Error: The login was denied in the browser. The approving account cannot get a CLI "
        "credential: approver needs course launch or event management read access."
    ) in result.output


def test_token_stdin_login_skips_the_device_flow() -> None:
    fake_client = MagicMock()
    fake_client.get.return_value = {"status": "ok"}
    with (
        patch("dtc_cli.commands.auth.get_client", return_value=fake_client) as get_client,
        patch("dtc_cli.commands.auth.write_profile", return_value="/tmp/p.json") as write,
        patch("dtc_cli.commands.auth._device_login") as device,
    ):
        result = CliRunner().invoke(
            cli, ["login", "--url", "https://x", "--token-stdin"], input="scoped-token\n"
        )
    assert result.exit_code == 0, result.output
    device.assert_not_called()
    get_client.assert_called_once_with(url="https://x", token="scoped-token")
    write.assert_called_once_with({"url": "https://x", "token": "scoped-token"})


def test_courses_peer_reviews_and_assign_commands() -> None:
    runner = CliRunner()
    fake_client = MagicMock()
    fake_client.get.return_value = {"course": "ml-zoomcamp", "projects": []}
    fake_client.post.return_value = {
        "course": "ml-zoomcamp",
        "batched": 3,
        "reviews_assigned": 3,
        "projects": [],
    }
    with patch("dtc_cli.commands.courses.get_client", return_value=fake_client):
        r1 = runner.invoke(
            cli,
            ["courses", "peer-reviews", "ml-zoomcamp", "--cohort", "2026", "--json"],
        )
        r2 = runner.invoke(
            cli,
            ["courses", "assign-peer-reviews", "ml-zoomcamp", "--project", "capstone", "--json"],
        )
    assert r1.exit_code == 0, r1.output
    assert r2.exit_code == 0, r2.output
    fake_client.get.assert_called_once_with(
        "/api/v1/admin/courses/ml-zoomcamp/peer-reviews",
        params={"cohort": "2026"},
    )
    fake_client.post.assert_called_once_with(
        "/api/v1/admin/courses/ml-zoomcamp/peer-reviews/assignments",
        json_body={"project": "capstone"},
    )
    assert json.loads(r2.output)["reviews_assigned"] == 3


def test_courses_instructors_show_and_set_commands() -> None:
    runner = CliRunner()
    fake_client = MagicMock()
    fake_client.get.return_value = {"course": "de-zoomcamp", "instructors": []}
    fake_client.put.return_value = {"course": "de-zoomcamp", "instructors": []}
    with patch("dtc_cli.commands.courses.get_client", return_value=fake_client):
        r1 = runner.invoke(cli, ["courses", "instructors", "show", "de-zoomcamp"])
        r2 = runner.invoke(
            cli,
            [
                "courses",
                "instructors",
                "set",
                "de-zoomcamp",
                "--instructor",
                "Ada Lovelace=https://example.com/ada",
                "--instructor",
                "Alan Turing",
            ],
        )
    assert r1.exit_code == 0, r1.output
    assert r2.exit_code == 0, r2.output
    fake_client.get.assert_called_once_with("/api/v1/admin/courses/de-zoomcamp/instructors")
    fake_client.put.assert_called_once_with(
        "/api/v1/admin/courses/de-zoomcamp/instructors",
        json_body={
            "instructors": [
                {"name": "Ada Lovelace", "url": "https://example.com/ada"},
                {"name": "Alan Turing", "url": ""},
            ]
        },
    )


def test_courses_self_paced_show_and_open_commands() -> None:
    runner = CliRunner()
    fake_client = MagicMock()
    fake_client.get.return_value = {"course": "llm-zoomcamp", "changes": []}
    fake_client.post.return_value = {"course": "mlops-zoomcamp", "changes": ["cohort_created"]}
    with patch("dtc_cli.commands.courses.get_client", return_value=fake_client):
        r1 = runner.invoke(cli, ["courses", "self-paced", "show", "llm-zoomcamp"])
        r2 = runner.invoke(
            cli, ["courses", "self-paced", "open", "mlops-zoomcamp", "--self-paced-only"]
        )
        r3 = runner.invoke(cli, ["courses", "self-paced", "open", "llm-zoomcamp"])
    assert r1.exit_code == 0, r1.output
    assert r2.exit_code == 0, r2.output
    assert r3.exit_code == 0, r3.output
    fake_client.get.assert_called_once_with("/api/v1/admin/courses/llm-zoomcamp/self-paced")
    assert fake_client.post.call_args_list[0].args == (
        "/api/v1/admin/courses/mlops-zoomcamp/self-paced",
    )
    assert fake_client.post.call_args_list[0].kwargs == {"json_body": {"self_paced_only": True}}
    assert fake_client.post.call_args_list[1].kwargs == {"json_body": {}}


def test_certificates_preview_and_issue_commands(tmp_path) -> None:
    import base64

    runner = CliRunner()
    fake_client = MagicMock()
    fake_client.post.side_effect = [
        {
            "filename": "preview.pdf",
            "date": "9 February 2026",
            "content_base64": base64.b64encode(b"%PDF-x").decode(),
        },
        {"executed": False, "graduate_count": 2},
        {"executed": True, "graduate_count": 2},
    ]
    out = tmp_path / "p.pdf"
    with patch("dtc_cli.commands.certificates.get_client", return_value=fake_client):
        r1 = runner.invoke(
            cli, ["certificates", "preview", "c-2026", "--name", "Rick Astley", "--out", str(out)]
        )
        r2 = runner.invoke(cli, ["certificates", "issue", "c-2026"])
        r3 = runner.invoke(cli, ["certificates", "issue", "c-2026", "--yes"])
    assert r1.exit_code == 0, r1.output
    assert out.read_bytes() == b"%PDF-x"
    assert "9 February 2026" in r1.output
    assert r2.exit_code == 0 and r3.exit_code == 0
    calls = fake_client.post.call_args_list
    assert calls[1].kwargs["json_body"] == {}
    assert calls[2].kwargs["json_body"] == {"confirm": "c-2026"}


def test_certificates_signer_and_named_issue_commands(tmp_path) -> None:
    runner = CliRunner()
    fake_client = MagicMock()
    fake_client.get.return_value = {"cohort": {"signer": None}}
    fake_client.put.return_value = {"cohort": {"signer": {"instructor_name": "Ivan"}}}
    fake_client.post.return_value = {"executed": True}
    image = tmp_path / "ivan.png"
    image.write_bytes(b"\x89PNG")
    with patch("dtc_cli.commands.certificates.get_client", return_value=fake_client):
        show = runner.invoke(cli, ["certificates", "signer", "c-2026"])
        write = runner.invoke(
            cli, ["certificates", "signer", "c-2026", "--name", "Ivan", "--signature", str(image)]
        )
        ids = [part for pk in range(1, 5) for part in ("--enrollment-id", str(pk))]
        issue = runner.invoke(cli, ["certificates", "issue", "c-2026", "--yes", *ids])
    for result in (show, write, issue):
        assert result.exit_code == 0, result.output
    path = "/api/v1/admin/courses/c-2026/certificate-template"
    fake_client.get.assert_called_once_with(path)
    fake_client.put.assert_called_once_with(
        path,
        json_body={
            "instructor_name": "Ivan",
            "signature_image": "data:image/png;base64,iVBORw==",
        },
    )
    # The server renders at most three certificates inside one request.
    assert [call.kwargs["json_body"]["enrollment_ids"] for call in fake_client.post.mock_calls] == [
        [1, 2, 3],
        [4],
    ]


def test_events_upload_banner_chunks_large_png(tmp_path) -> None:
    from dtc_cli.client import EdgeBlockedError

    banner = tmp_path / "banner.png"
    raw = b"\x89PNG\r\n\x1a\n" + (b"x" * 10_000)
    banner.write_bytes(raw)
    runner = CliRunner()
    fake_client = MagicMock()
    fake_client.post.side_effect = [
        # The edge refuses the first (large) chunk: the CLI starts over in
        # chunks that fit under the edge's 8 KB body limit.
        EdgeBlockedError("HTTP 403 (CloudFront/WAF blocked request)"),
        {
            "upload_id": "u",
            "chunk_index": 0,
            "received_chunks": 1,
            "chunk_count": 2,
            "complete": False,
        },
        {
            "event": {"id": "11111111-1111-1111-1111-111111111111"},
            "size_bytes": len(raw),
            "complete": True,
        },
    ]
    with patch("dtc_cli.commands.events.get_client", return_value=fake_client):
        result = runner.invoke(
            cli,
            [
                "events",
                "upload-banner",
                "11111111-1111-1111-1111-111111111111",
                "--file",
                str(banner),
            ],
        )
    assert result.exit_code == 0, result.output
    assert fake_client.post.call_count == 3
    calls = fake_client.post.call_args_list
    large, small = calls[0].kwargs["json_body"], [c.kwargs["json_body"] for c in calls[1:]]
    assert large["chunk_count"] == 1
    assert [body["chunk_count"] for body in small] == [2, 2]
    assert calls[1].kwargs["extra_headers"] is None
    assert calls[2].kwargs["extra_headers"] == {"X-Banner-Upload-Chunk": "1"}
    assert len({body["upload_id"] for body in small}) == 1
    assert small[0]["upload_id"] != large["upload_id"]
    for call in calls[1:]:
        assert len(json.dumps(call.kwargs["json_body"]).encode()) < 8_192
    assert json.loads(result.output)["complete"] is True


def test_events_banner_fallback_chunks_fit_the_edge_body_limit() -> None:
    from dtc_cli.client import EdgeBlockedError
    from dtc_cli.commands.events import BANNER_CHUNK_RAW_BYTES, _send_in_chunks

    sizes: list[int] = []

    def send(body, headers):
        size = len(json.dumps({"picture_chunk": body}).encode())
        if size >= 8_192:
            raise EdgeBlockedError("blocked")
        sizes.append(size)
        return {}

    raw = bytes(range(256)) * 4000
    _send_in_chunks(raw, send, "image/jpeg")
    assert sizes and max(sizes) < 8_192
    assert len(sizes) == -(-len(raw) // BANNER_CHUNK_RAW_BYTES)


def test_events_banner_refused_after_the_first_chunk_is_not_retried() -> None:
    import pytest
    from dtc_cli.client import EdgeBlockedError
    from dtc_cli.commands.events import _send_in_chunks

    calls: list[int] = []

    def send(body, headers):
        calls.append(body["chunk_index"])
        if body["chunk_index"] == 1:
            raise EdgeBlockedError("blocked")
        return {}

    with pytest.raises(EdgeBlockedError):
        _send_in_chunks(b"x" * 300_000, send, "image/png")
    assert calls == [0, 1]


def test_events_get_names_the_event_in_the_path_without_a_list_call() -> None:
    fake_client = MagicMock()
    fake_client.get.return_value = {"event": {"id": "x"}}
    with patch("dtc_cli.commands.events.get_client", return_value=fake_client):
        for ref in ("1234", "data-engineering-chat", "11111111-1111-1111-1111-111111111111"):
            fake_client.get.reset_mock()
            result = CliRunner().invoke(cli, ["events", "get", ref])
            assert result.exit_code == 0, result.output
            fake_client.get.assert_called_once_with(f"/api/v1/admin/events/{ref}")


def test_events_list_passes_the_limit_and_renders_the_table() -> None:
    fake_client = MagicMock()
    fake_client.get.return_value = {
        "items": [
            {
                "public_id": 7,
                "type": "podcast",
                "status": "upcoming",
                "start_datetime": "2026-12-20T17:00:00+00:00",
                "title": "Chat",
                "public_url": "https://datatalks.club/events/7/chat",
                "qna_url": "",
            }
        ],
        "total_count": 1,
        "limit": 5,
        "has_more": False,
    }
    with patch("dtc_cli.commands.events.get_client", return_value=fake_client):
        result = CliRunner().invoke(
            cli, ["events", "list", "--upcoming", "--limit", "5", "--format", "table"]
        )
    assert result.exit_code == 0, result.output
    fake_client.get.assert_called_once_with(
        "/api/v1/admin/events", params={"limit": "5", "upcoming": "true"}
    )
    assert "Chat" in result.output
    refused = CliRunner().invoke(cli, ["events", "list", "--limit", "500"])
    assert refused.exit_code != 0


def test_client_formats_cloudfront_403_clearly() -> None:
    import httpx
    import pytest
    from dtc_cli.client import APIError, DtcClient

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            text="<HTML><TITLE>ERROR</TITLE><PRE>Generated by cloudfront</PRE></HTML>",
            headers={"server": "CloudFront", "x-amz-cf-id": "test-cf-id"},
        )

    client = DtcClient("https://datatalks.club", "tok")
    client._force_ipv4 = True
    client._http = httpx.Client(
        base_url="https://datatalks.club", transport=httpx.MockTransport(handler)
    )
    with pytest.raises(APIError) as exc_info:
        client.get("/api/v1/admin/health")
    assert "CloudFront/WAF blocked request" in str(exc_info.value)
    assert "test-cf-id" in str(exc_info.value)


def test_client_write_verbs_send_through_the_public_methods_and_gzip_helper_stays_public() -> None:
    import gzip

    import httpx
    from dtc_cli.client import DtcClient

    from dtc_cli import client as client_module

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    client = DtcClient("https://datatalks.club", "tok")
    client._force_ipv4 = True
    client._http = httpx.Client(
        base_url="https://datatalks.club", transport=httpx.MockTransport(handler)
    )
    assert client.patch("/api/v1/admin/events/1", json_body={"a": 1}, idempotency_key="k1") == {
        "ok": True
    }
    client.put("/api/v1/admin/events/1", json_body={"b": 2}, idempotency_key="k2")
    client.delete("/api/v1/admin/events/1", idempotency_key="k3")
    client.post_gzip("/api/v1/admin/x", json_body={"c": 3}, idempotency_key="k4")

    assert [r.method for r in seen] == ["PATCH", "PUT", "DELETE", "POST"]
    assert [r.headers["Idempotency-Key"] for r in seen] == ["k1", "k2", "k3", "k4"]
    assert json.loads(seen[0].content) == {"a": 1}
    assert json.loads(seen[1].content) == {"b": 2}
    assert seen[2].content == b""
    assert seen[3].headers["Content-Encoding"] == "gzip"
    assert seen[3].content == client_module.gzip_body({"c": 3})
    assert json.loads(gzip.decompress(seen[3].content)) == {"c": 3}
    assert client_module.gzip_body({"c": 3}) == client_module.gzip_body({"c": 3})


def test_events_create_stops_a_hung_picture_render_with_a_clear_error(tmp_path) -> None:
    import subprocess

    generator = tmp_path / "banner-generator"
    generator.mkdir()
    (generator / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    fake_client = MagicMock()
    fake_client.get.return_value = {"items": []}
    fake_client.base_url = ""
    seen: dict[str, object] = {}

    def hung(*args, **kwargs):
        seen["timeout"] = kwargs.get("timeout")
        raise subprocess.TimeoutExpired(args[0], kwargs.get("timeout"))

    with (
        patch("dtc_cli.commands.events.get_client", return_value=fake_client),
        patch("dtc_cli.commands.events.shutil.which", return_value="/usr/bin/uv"),
        patch("dtc_cli.commands.events.subprocess.run", side_effect=hung),
    ):
        result = CliRunner().invoke(cli, [*CREATE_ARGS, "--banner-generator-dir", str(generator)])
    assert result.exit_code == 1
    assert isinstance(seen["timeout"], (int, float)) and seen["timeout"] > 0
    assert "Rendering the standard picture" in result.output
    assert "did not finish rendering" in result.output and "no event was created" in result.output
    fake_client.post.assert_not_called()


def test_client_timeout_is_a_clear_api_error() -> None:
    import httpx
    import pytest
    from dtc_cli.client import APIError, DtcClient

    client = DtcClient("https://example.test", "synthetic", timeout=5)
    with patch.object(client._http, "request", side_effect=httpx.ReadTimeout("slow")):
        with pytest.raises(
            APIError, match=r"POST /api/v1/admin/events timed out after 5s.*unknown whether"
        ):
            client._request("POST", "/api/v1/admin/events")


def test_events_update_stages_the_picture_and_sends_it_with_the_description(tmp_path) -> None:
    picture = tmp_path / "picture.png"
    picture.write_bytes(PNG_BYTES)
    description = tmp_path / "description.md"
    description.write_text("What it is about.\n", encoding="utf-8")
    event_uuid = "11111111-1111-1111-1111-111111111111"
    fake_client = MagicMock()
    fake_client.patch.return_value = {"event": {"id": event_uuid}}
    with patch("dtc_cli.commands.events.get_client", return_value=fake_client):
        result = CliRunner().invoke(
            cli,
            [
                "events",
                "update",
                event_uuid,
                "--description-file",
                str(description),
                "--picture",
                str(picture),
            ],
        )
    assert result.exit_code == 0, result.output
    staged = [c.kwargs["json_body"]["picture_chunk"] for c in fake_client.post.call_args_list]
    assert len(staged) == 1
    assert all(c.args[0] == "/api/v1/admin/events" for c in fake_client.post.call_args_list)
    path, body = (
        fake_client.patch.call_args.args[0],
        fake_client.patch.call_args.kwargs["json_body"],
    )
    assert path == f"/api/v1/admin/events/{event_uuid}"
    assert body == {
        "description": "What it is about.\n",
        "picture": {"upload_id": staged[0]["upload_id"]},
    }


def test_events_update_sends_the_cohort_and_qna_host() -> None:
    event_uuid = "11111111-1111-1111-1111-111111111111"
    fake_client = MagicMock()
    fake_client.patch.return_value = {"event": {"id": event_uuid}}
    with patch("dtc_cli.commands.events.get_client", return_value=fake_client):
        result = CliRunner().invoke(
            cli,
            ["events", "update", event_uuid, "--cohort", "de-zoomcamp/2027", "--cohort-qna-host"],
        )
        assert result.exit_code == 0, result.output
        assert fake_client.patch.call_args.kwargs["json_body"] == {
            "cohort": "de-zoomcamp/2027",
            "cohort_qna_host": True,
        }
        result = CliRunner().invoke(cli, ["events", "update", event_uuid, "--cohort", ""])
        assert result.exit_code == 0, result.output
        assert fake_client.patch.call_args.kwargs["json_body"] == {"cohort": ""}


def test_events_update_refuses_a_picture_that_is_not_an_image(tmp_path) -> None:
    picture = tmp_path / "picture.png"
    picture.write_bytes(b"not an image")
    fake_client = MagicMock()
    with patch("dtc_cli.commands.events.get_client", return_value=fake_client):
        result = CliRunner().invoke(
            cli,
            ["events", "update", "11111111-1111-1111-1111-111111111111", "--picture", str(picture)],
        )
    assert result.exit_code != 0
    fake_client.post.assert_not_called()
    fake_client.patch.assert_not_called()


def test_profile_roundtrip_and_whoami_with_synthetic_credentials(tmp_path, monkeypatch) -> None:
    from dtc_cli.config import clear_profile, read_profile, resolve_credentials, write_profile

    profile_file = tmp_path / "dtc" / "credentials.json"
    monkeypatch.setenv("DTC_PROFILE_PATH", str(profile_file))
    monkeypatch.delenv("DTC_URL", raising=False)
    monkeypatch.delenv("DTC_TOKEN", raising=False)

    saved = write_profile({"url": "https://example.test", "token": "synthetic-token-1"})
    assert saved == profile_file
    assert read_profile() == {"url": "https://example.test", "token": "synthetic-token-1"}
    assert resolve_credentials() == ("https://example.test", "synthetic-token-1")

    # Overwriting an existing protected profile must also succeed.
    write_profile({"url": "https://example.test", "token": "synthetic-token-2"})
    assert read_profile()["token"] == "synthetic-token-2"

    # End-to-end whoami command exercises read_profile + resolve_credentials without network.
    with patch("dtc_cli.client.DtcClient.get", return_value={"status": "ok"}):
        result = CliRunner().invoke(cli, ["whoami"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["url"] == "https://example.test"
    assert payload["configured"] is True
    assert payload["health"] == {"status": "ok"}

    clear_profile()
    assert not profile_file.exists()


def test_windows_profile_acl_allows_private_and_rejects_broad_access(tmp_path, monkeypatch) -> None:
    import os
    import subprocess

    import pytest
    from dtc_cli.config import ConfigError, read_profile, write_profile

    if os.name != "nt":
        pytest.skip("Windows ACL verification requires native Windows")

    profile_file = tmp_path / "credentials.json"
    monkeypatch.setenv("DTC_PROFILE_PATH", str(profile_file))

    # Pre-existing legitimate ACL-backed profile (like one written by dtc 0.1.0).
    profile_file.write_text(
        json.dumps({"url": "https://example.test", "token": "synthetic-preexisting"}),
        encoding="utf-8",
    )
    assert (profile_file.stat().st_mode & 0o777) == 0o666
    assert read_profile() == {"url": "https://example.test", "token": "synthetic-preexisting"}

    # Hardened profile written by write_profile() is readable and protected.
    write_profile({"url": "https://example.test", "token": "synthetic-hardened"})
    assert read_profile() == {"url": "https://example.test", "token": "synthetic-hardened"}

    # Granting Everyone (S-1-1-0) read access must be rejected on read_profile().
    grant = subprocess.run(
        ["icacls", str(profile_file), "/grant", "*S-1-1-0:(R)"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert grant.returncode == 0, grant.stderr or grant.stdout
    with pytest.raises(ConfigError, match="accessible to other Windows accounts"):
        read_profile()

    # Re-writing restores a private protected DACL and makes the profile readable again.
    write_profile({"url": "https://example.test", "token": "synthetic-restored"})
    assert read_profile() == {"url": "https://example.test", "token": "synthetic-restored"}


def test_posix_mode_enforcement_preserved(tmp_path, monkeypatch) -> None:
    import os
    from types import SimpleNamespace

    import pytest

    from dtc_cli import config

    profile_file = tmp_path / "credentials.json"
    profile_file.write_text(
        json.dumps({"url": "https://example.test", "token": "synthetic-posix"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("DTC_PROFILE_PATH", str(profile_file))

    if os.name != "nt":
        profile_file.chmod(0o644)
        with pytest.raises(config.ConfigError, match="must have mode 0600"):
            config.read_profile()
        profile_file.chmod(0o600)
        assert config.read_profile() == {"url": "https://example.test", "token": "synthetic-posix"}
        return

    # On Windows, verify the POSIX branch logic directly without mutating global os.name.
    monkeypatch.setattr(config, "_is_windows", lambda: False)
    with patch.object(type(profile_file), "stat", return_value=SimpleNamespace(st_mode=0o100644)):
        with pytest.raises(config.ConfigError, match="must have mode 0600"):
            config.read_profile()
    with patch.object(type(profile_file), "stat", return_value=SimpleNamespace(st_mode=0o100600)):
        assert config.read_profile() == {"url": "https://example.test", "token": "synthetic-posix"}


def test_events_series_cli_commands() -> None:
    runner = CliRunner()
    client = MagicMock()
    client.get.return_value = {"items": [], "total_count": 0}
    client.post.return_value = {"series": {"slug": "modern-data-engineering"}}
    client.patch.return_value = {"series": {"slug": "modern-data-engineering"}}

    with patch("dtc_cli.commands.events.get_client", return_value=client):
        res_list = runner.invoke(cli, ["events", "series", "list", "--visibility", "public"])
        assert res_list.exit_code == 0
        client.get.assert_called_with("/api/v1/admin/event-series", params={"visibility": "public"})

        res_create = runner.invoke(
            cli,
            [
                "events",
                "series",
                "create",
                "--name",
                "Modern Data Engineering",
                "--slug",
                "modern-data-engineering",
            ],
        )
        assert res_create.exit_code == 0
        client.post.assert_called_with(
            "/api/v1/admin/event-series",
            json_body={
                "name": "Modern Data Engineering",
                "slug": "modern-data-engineering",
                "description": "",
                "visibility": "public",
                "cadence": "none",
                "is_active": True,
            },
        )

        res_attach = runner.invoke(
            cli,
            ["events", "series", "attach", "modern-data-engineering", "477", "--position", "5"],
        )
        assert res_attach.exit_code == 0
        client.post.assert_called_with(
            "/api/v1/admin/event-series/modern-data-engineering/events",
            json_body={"event_id": "477", "position": 5},
        )

        res_detach = runner.invoke(
            cli,
            ["events", "series", "detach", "modern-data-engineering", "477"],
        )
        assert res_detach.exit_code == 0
        client.post.assert_called_with(
            "/api/v1/admin/event-series/modern-data-engineering/events/detach",
            json_body={"event_id": "477"},
        )


def test_courses_catalog_show_and_update_commands() -> None:
    runner = CliRunner()
    fake_client = MagicMock()
    rows = [
        {"course": "de-zoomcamp", "title": "DE", "level": "beginner", "outcome": "Build."},
        {"course": "media", "title": "Media", "level": "experienced", "outcome": ""},
    ]
    fake_client.get.side_effect = [{"courses": rows}, {"courses": rows}, rows[1]]
    fake_client.patch.return_value = {**rows[1], "outcome": "Ship agents.", "changed": ["outcome"]}
    with patch("dtc_cli.commands.courses.get_client", return_value=fake_client):
        listed = runner.invoke(cli, ["courses", "catalog", "--format", "json"])
        missing = runner.invoke(
            cli, ["courses", "catalog", "--missing-outcome", "--format", "json"]
        )
        shown = runner.invoke(cli, ["courses", "show", "media"])
        updated = runner.invoke(
            cli,
            [
                "courses",
                "update",
                "media",
                "--outcome",
                "Ship agents.",
                "--duration-weeks",
                "4",
                "--tools",
                "Modal, Python",
            ],
        )
        empty = runner.invoke(cli, ["courses", "update", "media"])
        bad = runner.invoke(cli, ["courses", "update", "media", "--duration-weeks", "x"])
        span = runner.invoke(
            cli, ["courses", "update", "de-zoomcamp", "--duration-from-cohort-dates", "on"]
        )
        curriculum = runner.invoke(
            cli, ["courses", "update", "de-zoomcamp", "--duration-from-cohort-dates", "off"]
        )
    for result in (listed, missing, shown, updated, span, curriculum):
        assert result.exit_code == 0, result.output
    assert len(json.loads(listed.output)) == 2
    assert [row["course"] for row in json.loads(missing.output)] == ["media"]
    assert json.loads(shown.output)["course"] == "media"
    fake_client.get.assert_any_call("/api/v1/admin/course-catalog")
    fake_client.get.assert_any_call("/api/v1/admin/courses/media/catalog")
    fake_client.patch.assert_any_call(
        "/api/v1/admin/courses/media/catalog",
        json_body={"outcome": "Ship agents.", "duration_weeks": 4, "tools": ["Modal", "Python"]},
    )
    fake_client.patch.assert_any_call(
        "/api/v1/admin/courses/de-zoomcamp/catalog",
        json_body={"duration_from_cohort_dates": True},
    )
    fake_client.patch.assert_any_call(
        "/api/v1/admin/courses/de-zoomcamp/catalog",
        json_body={"duration_from_cohort_dates": False},
    )
    assert json.loads(updated.output)["changed"] == ["outcome"]
    assert empty.exit_code != 0
    assert bad.exit_code != 0


def test_courses_project_show_and_update_commands() -> None:
    runner = CliRunner()
    fake_client = MagicMock()
    fake_client.get.return_value = {"project": "midterm", "instructions_url": ""}
    fake_client.patch.return_value = {"project": "midterm", "changed": ["instructions_url"]}
    url = "https://github.com/x/y/blob/main/cohorts/2026/projects.md"
    with patch("dtc_cli.commands.courses.get_client", return_value=fake_client):
        shown = runner.invoke(cli, ["courses", "project-show", "ml", "2026", "midterm"])
        updated = runner.invoke(
            cli,
            ["courses", "project-update", "ml", "2026", "midterm", "--instructions-url", url],
        )
        empty = runner.invoke(cli, ["courses", "project-update", "ml", "2026", "midterm"])
    assert shown.exit_code == 0, shown.output
    assert updated.exit_code == 0, updated.output
    assert empty.exit_code != 0
    path = "/api/v1/admin/courses/ml/cohorts/2026/projects/midterm"
    fake_client.get.assert_called_once_with(path)
    fake_client.patch.assert_called_once_with(path, json_body={"instructions_url": url})


def test_courses_sponsors_add_note_and_remove_replace_the_list() -> None:
    runner = CliRunner()
    fake_client = MagicMock()
    fake_client.get.return_value = {
        "course": "pai",
        "sponsors": [{"sponsor": "acme", "note": "", "name": "Acme", "url": "", "position": 0}],
    }
    fake_client.post.return_value = {"course": "pai", "sponsors": [], "changed": True}
    with patch("dtc_cli.commands.courses.get_client", return_value=fake_client):
        added = runner.invoke(cli, ["courses", "sponsors", "add", "pai", "nebius", "--note", "GPU"])
        noted = runner.invoke(cli, ["courses", "sponsors", "note", "pai", "acme", "Credits"])
        removed = runner.invoke(cli, ["courses", "sponsors", "remove", "pai", "acme"])
        missing = runner.invoke(cli, ["courses", "sponsors", "note", "pai", "nobody", "x"])
    assert added.exit_code == 0, added.output
    assert noted.exit_code == 0, noted.output
    assert removed.exit_code == 0, removed.output
    assert missing.exit_code != 0
    bodies = [call.kwargs["json_body"]["sponsors"] for call in fake_client.post.call_args_list]
    assert bodies == [
        [{"sponsor": "acme", "note": ""}, {"sponsor": "nebius", "note": "GPU"}],
        [{"sponsor": "acme", "note": "Credits"}],
        [],
    ]
    assert fake_client.post.call_args_list[0].args == ("/api/v1/admin/courses/pai/sponsors/set",)


def test_sponsors_list_and_create_use_the_directory_api() -> None:
    runner = CliRunner()
    fake_client = MagicMock()
    fake_client.get.return_value = {"items": []}
    fake_client.post.return_value = {"sponsor": {"key": "acme"}}
    with patch("dtc_cli.commands.sponsors.get_client", return_value=fake_client):
        listed = runner.invoke(cli, ["sponsors", "list", "--key", "acme"])
        created = runner.invoke(
            cli, ["sponsors", "create", "acme", "--name", "Acme", "--url", "https://acme.test"]
        )
    assert listed.exit_code == 0, listed.output
    assert created.exit_code == 0, created.output
    fake_client.get.assert_called_once_with("/api/v1/admin/sponsors", params={"key": "acme"})
    fake_client.post.assert_called_once_with(
        "/api/v1/admin/sponsors",
        json_body={
            "key": "acme",
            "name": "Acme",
            "url": "https://acme.test",
            "lifecycle": "active",
            "assignments": [],
        },
    )


def test_courses_cohorts_and_set_format_commands() -> None:
    runner = CliRunner()
    fake_client = MagicMock()
    fake_client.get.return_value = {
        "courses": [
            {"slug": "sma-zoomcamp-2026", "curriculum_format": "legacy"},
            {"slug": "ml-zoomcamp-2026", "curriculum_format": "shared"},
        ]
    }
    fake_client.patch.return_value = {"slug": "sma-zoomcamp-2026", "curriculum_format": "legacy"}
    with patch("dtc_cli.commands.courses.get_client", return_value=fake_client):
        listed = runner.invoke(cli, ["courses", "cohorts", "sma-zoomcamp"])
        updated = runner.invoke(cli, ["courses", "set-format", "sma-zoomcamp-2026", "legacy"])
        rejected = runner.invoke(cli, ["courses", "set-format", "sma-zoomcamp-2026", "flat"])
    assert listed.exit_code == 0, listed.output
    assert [row["slug"] for row in json.loads(listed.output)["cohorts"]] == ["sma-zoomcamp-2026"]
    assert updated.exit_code == 0, updated.output
    fake_client.patch.assert_called_once_with(
        "/api/courses/sma-zoomcamp-2026/",
        json_body={"curriculum_format": "legacy"},
    )
    assert rejected.exit_code != 0


def test_resource_update_passes_selected_landing_fields_and_dry_run() -> None:
    fake = MagicMock()
    fake.patch.return_value = {"slug": "tracker"}
    with patch("dtc_cli.commands.resources.get_client", return_value=fake):
        result = CliRunner().invoke(
            cli,
            [
                "resources",
                "update",
                "tracker",
                "--description",
                "Short public description.",
                "--from-json",
                "-",
                "--dry-run",
            ],
            input='{"target_url": "https://files.example.org/checklist", "course_slug": ""}',
        )
    assert result.exit_code == 0, result.output
    fake.patch.assert_called_once_with(
        "/api/v1/admin/resources/tracker",
        json_body={
            "page_lead": "Short public description.",
            "target_url": "https://files.example.org/checklist",
            "course_slug": "",
            "dry_run": True,
        },
    )


def test_courses_repos_list_and_set() -> None:
    fake = MagicMock()
    fake.get.return_value = {
        "counts": {"available": 1, "not_found": 1, "private": 0, "unknown": 0},
        "submissions": [
            {
                "id": 7,
                "course": "llm-zoomcamp",
                "cohort": "2026",
                "project": "project-1",
                "repo": "a/gone",
                "github_link": "https://github.com/a/gone",
                "repo_status": "not_found",
                "repo_status_checked_at": "2026-12-09T22:00:00+00:00",
            }
        ],
    }
    fake.patch.return_value = {"id": 7, "repo_status": "private"}
    with patch("dtc_cli.commands.courses.get_client", return_value=fake):
        listed = CliRunner().invoke(
            cli, ["courses", "repos", "list", "--status", "not_found", "--format", "csv"]
        )
        changed = CliRunner().invoke(cli, ["courses", "repos", "set", "7", "private"])
        rejected = CliRunner().invoke(cli, ["courses", "repos", "set", "7", "gone"])
    assert listed.exit_code == 0, listed.output
    fake.get.assert_called_once_with("/api/v1/admin/project-repos", params={"status": "not_found"})
    assert "https://github.com/a/gone" in listed.output
    assert changed.exit_code == 0, changed.output
    fake.patch.assert_called_once_with(
        "/api/v1/admin/project-repos/7", json_body={"repo_status": "private"}
    )
    assert rejected.exit_code != 0


def test_courses_submission_link_and_gallery_titles_commands(tmp_path) -> None:
    runner = CliRunner()
    fake_client = MagicMock()
    fake_client.patch.return_value = {"id": 7, "changed": True}
    fake_client.post.return_value = {"counts": {"created": 1, "updated": 0, "unchanged": 0}}
    rows = tmp_path / "titles.jsonl"
    rows.write_text('{"repo": "a/b/midterm", "title": "Car Price Prediction"}\n\n')
    link = "https://github.com/a/b/tree/main/midterm"
    with patch("dtc_cli.commands.courses.get_client", return_value=fake_client):
        r1 = runner.invoke(
            cli, ["courses", "submission-link", "ml-zoomcamp-2021", "project-midterm", "7", link]
        )
        r2 = runner.invoke(cli, ["courses", "gallery-titles", str(rows), "--dry-run"])
    assert r1.exit_code == 0, r1.output
    assert r2.exit_code == 0, r2.output
    fake_client.patch.assert_called_once_with(
        "/api/courses/ml-zoomcamp-2021/projects/by-slug/project-midterm/submissions/7/",
        json_body={"github_link": link},
    )
    fake_client.post.assert_called_once_with(
        "/api/project-gallery/titles/",
        json_body={
            "rows": [{"repo": "a/b/midterm", "title": "Car Price Prediction"}],
            "dry_run": True,
        },
    )


def test_courses_submission_status_and_empty_audit_commands() -> None:
    runner = CliRunner()
    fake_client = MagicMock()
    fake_client.patch.return_value = {"id": 7, "passed": False, "changed": True}
    fake_client.get.return_value = {"candidate_count": 0, "candidates": []}
    with patch("dtc_cli.commands.courses.get_client", return_value=fake_client):
        r1 = runner.invoke(
            cli,
            [
                "courses",
                "submission-status",
                "ml-zoomcamp-2021",
                "project-midterm",
                "7",
                "--failed",
                "--project-score",
                "0",
                "--total-score",
                "0",
            ],
        )
        r2 = runner.invoke(cli, ["courses", "empty-project-audit"])
    assert r1.exit_code == 0, r1.output
    assert r2.exit_code == 0, r2.output
    fake_client.patch.assert_called_once_with(
        "/api/courses/ml-zoomcamp-2021/projects/by-slug/project-midterm/submissions/7/status/",
        json_body={"passed": False, "project_score": 0, "total_score": 0},
    )
    fake_client.get.assert_called_once_with(
        "/api/project-gallery/empty-audit/",
        params=None,
    )


def test_courses_creation_deadline_questions_and_waitlist_commands(tmp_path) -> None:
    runner = CliRunner()
    fake = MagicMock()
    fake.post.return_value = {"ok": True}
    fake.patch.return_value = {"ok": True}
    fake.get.return_value = {"id": 42, "slug": "homework-1"}
    fake.delete.return_value = {"deleted": True}

    qfile = tmp_path / "questions.json"
    qfile.write_text(json.dumps([{"text": "Q1?", "question_type": "FF", "correct_answer": "42"}]))

    with patch("dtc_cli.commands.courses.get_client", return_value=fake):
        r_cohort = runner.invoke(
            cli,
            [
                "courses",
                "cohort-create",
                "de-zoomcamp-2027",
                "--title",
                "DE Zoomcamp 2027",
                "--start-date",
                "2027-01-15",
                "--year",
                "2027",
            ],
        )
        r_hw = runner.invoke(
            cli,
            [
                "courses",
                "homework-create",
                "de-zoomcamp-2027",
                "--name",
                "Homework 1",
                "--due-date",
                "2027-01-22T23:59:00Z",
            ],
        )
        r_hw_dl = runner.invoke(
            cli,
            [
                "courses",
                "homework-deadline",
                "de-zoomcamp-2027",
                "homework-1",
                "--due-date",
                "2027-01-25T23:59:00Z",
                "--state",
                "CL",
            ],
        )
        r_proj = runner.invoke(
            cli,
            [
                "courses",
                "project-create",
                "de-zoomcamp-2027",
                "--name",
                "Capstone",
                "--submission-due-date",
                "2027-03-01T23:59:00Z",
                "--peer-review-due-date",
                "2027-03-08T23:59:00Z",
            ],
        )
        r_proj_dl = runner.invoke(
            cli,
            [
                "courses",
                "project-deadline",
                "de-zoomcamp-2027",
                "capstone",
                "--submission-due-date",
                "2027-03-03T23:59:00Z",
            ],
        )
        r_q_add = runner.invoke(
            cli,
            ["courses", "questions", "add", "de-zoomcamp-2027", "homework-1", "--file", str(qfile)],
        )
        r_q_del = runner.invoke(
            cli, ["courses", "questions", "delete", "de-zoomcamp-2027", "42", "99"]
        )
        r_wl = runner.invoke(
            cli,
            [
                "courses",
                "waitlist-move",
                "de-zoomcamp",
                "--from-cohort",
                "de-zoomcamp-2026",
                "--dry-run",
            ],
        )

    for res in (r_cohort, r_hw, r_hw_dl, r_proj, r_proj_dl, r_q_add, r_q_del, r_wl):
        assert res.exit_code == 0, res.output

    fake.post.assert_any_call(
        "/api/courses/",
        json_body={
            "slug": "de-zoomcamp-2027",
            "title": "DE Zoomcamp 2027",
            "start_date": "2027-01-15",
            "year": 2027,
        },
    )
    fake.post.assert_any_call(
        "/api/courses/de-zoomcamp-2027/homeworks/",
        json_body={"name": "Homework 1", "due_date": "2027-01-22T23:59:00Z"},
    )
    fake.patch.assert_any_call(
        "/api/courses/de-zoomcamp-2027/homeworks/by-slug/homework-1/",
        json_body={"due_date": "2027-01-25T23:59:00Z", "state": "CL"},
    )
    fake.post.assert_any_call(
        "/api/courses/de-zoomcamp-2027/projects/",
        json_body={
            "name": "Capstone",
            "submission_due_date": "2027-03-01T23:59:00Z",
            "peer_review_due_date": "2027-03-08T23:59:00Z",
        },
    )
    fake.patch.assert_any_call(
        "/api/courses/de-zoomcamp-2027/projects/by-slug/capstone/",
        json_body={"submission_due_date": "2027-03-03T23:59:00Z"},
    )
    fake.post.assert_any_call(
        "/api/courses/de-zoomcamp-2027/homeworks/42/questions/",
        json_body=[{"text": "Q1?", "question_type": "FF", "correct_answer": "42"}],
    )
    fake.delete.assert_called_once_with("/api/courses/de-zoomcamp-2027/homeworks/42/questions/99/")
    fake.post.assert_any_call(
        "/api/registration-campaigns/de-zoomcamp/registrations/move-to-waitlist/",
        json_body={"rollover": True, "dry_run": True, "from_cohort": "de-zoomcamp-2026"},
    )


def test_courses_registration_show_and_stop() -> None:
    runner = CliRunner()
    fake = MagicMock()
    fake.get.return_value = {"slug": "genmedia", "current_course": "genmedia-2026"}
    fake.patch.return_value = {"slug": "genmedia", "current_course": None}
    with patch("dtc_cli.commands.courses.get_client", return_value=fake):
        shown = runner.invoke(cli, ["courses", "registration", "show", "genmedia"])
        stopped = runner.invoke(cli, ["courses", "registration", "stop", "genmedia", "--yes"])
        refused = runner.invoke(cli, ["courses", "registration", "stop", "genmedia"], input="n\n")
    assert shown.exit_code == 0, shown.output
    assert stopped.exit_code == 0, stopped.output
    assert refused.exit_code != 0
    fake.get.assert_called_once_with("/api/registration-campaigns/genmedia/")
    fake.patch.assert_called_once_with(
        "/api/registration-campaigns/genmedia/", json_body={"current_course": None}
    )


def test_production_client_ignores_invalid_ambient_proxy_configuration(monkeypatch) -> None:
    from dtc_cli.client import TransportError, make_http_client

    for key in ("no_proxy", "all_proxy", "https_proxy", "http_proxy", "DTC_FORCE_IPV4"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("DTC_USE_ENV_PROXY", raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "https://proxy.invalid:8080")
    monkeypatch.setenv("NO_PROXY", "fc00::/7,::1")
    origin = "https://datatalks.club"
    with make_http_client(origin) as client:
        assert client._mounts == {}
    monkeypatch.setenv("DTC_USE_ENV_PROXY", "1")
    with pytest.raises(TransportError, match="Check the URL and proxy settings"):
        make_http_client(origin)
    monkeypatch.setenv("DTC_FORCE_IPV4", "1")
    with make_http_client(origin) as client:
        assert client._mounts == {}


def test_retired_production_origin_points_to_current_sign_in() -> None:
    with pytest.raises(ConfigError, match="dtc login --url https://datatalks.club"):
        resolve_origin("https://prod.datatalks.club")


@pytest.mark.parametrize("command,extra_args", [("add", ["--text", "Prompt"]), ("update", ["99"])])
def test_question_authoring_uses_current_answer_types(command: str, extra_args: list[str]) -> None:
    runner = CliRunner()
    args = ["courses", "questions", command, "de-zoomcamp-2027", "42", *extra_args]
    help_result = runner.invoke(cli, [*args, "--help"])
    assert help_result.exit_code == 0
    assert "[ANY|EXS|CTS]" in help_result.output

    with patch("dtc_cli.commands.courses.get_client") as get_client:
        for retired in ("FLT", "INT", "FLOAT"):
            result = runner.invoke(cli, [*args, "--answer-type", retired])
            assert result.exit_code == 2, result.output
        get_client.assert_not_called()
