"""``dtc projects enrichment|facets`` -- gallery descriptions, tags and facets."""

from __future__ import annotations

import gzip
import hashlib
import json
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
from click.testing import CliRunner
from dtc_cli.cli import cli
from dtc_cli.client import DtcClient, gzip_body


def test_projects_enrichment_get_set_and_missing_call_the_api() -> None:
    runner = CliRunner()
    fake_client = MagicMock()
    fake_client.get.return_value = {"items": [], "total": 0}
    fake_client.post.return_value = {"result": "updated"}
    with patch("dtc_cli.commands.projects.get_client", return_value=fake_client):
        got = runner.invoke(cli, ["projects", "enrichment", "get", "--submission", "42"])
        updated = runner.invoke(
            cli,
            [
                "projects",
                "enrichment",
                "set",
                "--repo",
                "learner/rag-bot",
                "--description",
                "FAQ assistant.",
                "--tags",
                "rag, qdrant",
                "--source",
                "agent-readme",
                "--dry-run",
            ],
        )
        missing = runner.invoke(
            cli, ["projects", "enrichment", "missing", "--course", "llm-zoomcamp", "--limit", "5"]
        )
        nothing = runner.invoke(cli, ["projects", "enrichment", "set", "--repo", "a/b"])
    assert got.exit_code == 0, got.output
    assert updated.exit_code == 0, updated.output
    assert missing.exit_code == 0, missing.output
    assert nothing.exit_code != 0
    api = "/api/v1/admin/project-enrichment"
    assert fake_client.get.call_args_list[0].args == (api,)
    assert fake_client.get.call_args_list[0].kwargs == {"params": {"submission": 42}}
    assert fake_client.get.call_args_list[1].kwargs == {
        "params": {"course": "llm-zoomcamp", "limit": 5}
    }
    fake_client.post.assert_called_once_with(
        f"{api}/set",
        json_body={
            "repo": "learner/rag-bot",
            "description": "FAQ assistant.",
            "tags": ["rag", "qdrant"],
            "source": "agent-readme",
            "dry_run": True,
        },
    )


def test_projects_enrichment_import_validates_everything_before_writing(tmp_path) -> None:
    source = tmp_path / "rows.jsonl"
    source.write_text(
        '{"repo": "a/b", "tags": ["rag"]}\n\n{"repo": "c/d", "tags": ["llm"]}\n',
        encoding="utf-8",
    )
    runner = CliRunner()
    fake_client = MagicMock()
    fake_client.post_gzip.return_value = {
        "created": 1,
        "updated": 1,
        "unchanged": 0,
        "errors": [],
    }
    with patch("dtc_cli.commands.projects.get_client", return_value=fake_client):
        applied = runner.invoke(cli, ["projects", "enrichment", "import", "--file", str(source)])
    assert applied.exit_code == 0, applied.output
    bodies = [call.kwargs["json_body"] for call in fake_client.post_gzip.call_args_list]
    assert [body["dry_run"] for body in bodies] == [True, False]
    assert len(bodies[0]["records"]) == 2

    failing = MagicMock()
    failing.post_gzip.return_value = {"errors": [{"line": 2, "code": "invalid_tags"}]}
    with patch("dtc_cli.commands.projects.get_client", return_value=failing):
        refused = runner.invoke(cli, ["projects", "enrichment", "import", "--file", str(source)])
    assert refused.exit_code != 0
    assert failing.post_gzip.call_count == 1  # the dry run only; nothing written


def test_projects_facets_import_checks_evidence_locally_and_sends_no_brief(tmp_path) -> None:
    brief = "=== a/b | course=de\nFILE FACTS: iac=terraform(google)\n--- README ---\n" + (
        "Pipeline on **BigQuery** with Kestra. " * 400
    )
    good = {
        "repo": "A/B",
        "schema": "project-facets-v1",
        "course": "de",
        "facets": {"warehouse": ["bigquery"], "cloud": ["gcp"], "bi_tool": ["looker"]},
        "evidence": {
            "warehouse": "Pipeline on **BigQuery** with Kestra.",
            "cloud": "FILE: terraform provider google",
            "bi_tool": "Pipeline on **BigQuery**",
        },
    }
    bad = {**good, "repo": "c/d", "evidence": {"warehouse": "Paraphrased text"}}
    worker = tmp_path / "batch-001.out.jsonl"
    worker.write_text(json.dumps(good) + "\n" + json.dumps(bad) + "\n", encoding="utf-8")
    (tmp_path / "batch-001.briefs.jsonl").write_text(
        json.dumps({"repo": "a/b", "brief": brief, "file_facets": {"has_docker": True}})
        + "\n"
        + json.dumps({"repo": "c/d", "brief": brief, "file_facets": {}})
        + "\n",
        encoding="utf-8",
    )
    runner = CliRunner()
    fake_client = MagicMock()
    fake_client.post_gzip.return_value = {"created": 1, "rejected": 0, "results": [{"line": 1}]}
    fake_client.get.return_value = {"keys": []}
    with patch("dtc_cli.commands.projects.get_client", return_value=fake_client):
        imported = runner.invoke(cli, ["projects", "facets", "import", str(worker), "--dry-run"])
        vocab = runner.invoke(cli, ["projects", "facets", "vocab", "--course", "de"])
        shown = runner.invoke(cli, ["projects", "facets", "show", "a/b"])
    assert imported.exit_code != 0  # the paraphrased record is rejected locally
    assert "evidence_not_verbatim" in imported.output
    assert vocab.exit_code == 0, vocab.output
    assert shown.exit_code == 0, shown.output
    body = fake_client.post_gzip.call_args.kwargs["json_body"]
    assert len(gzip_body(body)) <= 7000
    sent = body["items"]
    assert [item["repo"] for item in sent] == ["A/B"]
    assert "brief" not in sent[0]
    assert sent[0]["evidence_checked"] == "client"
    assert len(sent[0]["brief_sha256"]) == 64
    assert sent[0]["file_facets"] == {"has_docker": True}
    assert sent[0]["facets"]["bi_tool"] == ["other"]  # no Looker Studio link in the brief
    api = "/api/v1/admin/project-enrichment/facets"
    assert fake_client.post_gzip.call_args.args == (f"{api}/import",)
    assert fake_client.get.call_args_list[0].args == (f"{api}/vocabulary",)


def _facet_record(index: int) -> dict[str, Any]:
    """A facet import item shaped like a worker's line after the local evidence check."""

    words = ["pipeline", "terraform", "bigquery", "kestra", "dbt", "spark", "docker", "looker"]
    pick = [words[(index + step) % len(words)] for step in range(4)]
    return {
        "repo": f"learner{index}/de-zoomcamp-project-{index}",
        "schema": "project-facets-v1",
        "course": "de",
        "readme_state": "full",
        "facets": {"warehouse": ["bigquery"], "cloud": ["gcp"], "orchestrator": ["kestra"]},
        "evidence": {
            key: (
                f"The {pick[step % 4]} stage of project {index} reads the {key} data, "
                f"then {pick[(step + 1) % 4]} writes partitioned tables (run {index * 7 + step}); "
                f"see the {pick[(step + 2) % 4]} folder and the README section {step}."
            )
            for step, key in enumerate(
                ("warehouse", "cloud", "orchestrator", "iac", "dashboard", "ingestion", "batch")
            )
        },
        "evidence_checked": "client",
        "brief_sha256": hashlib.sha256(str(index).encode()).hexdigest(),
        "file_facets": {"has_docker": index % 2 == 0, "iac": ["terraform"]},
    }


def test_imports_send_gzip_bodies_of_up_to_100_items_under_the_edge_limit() -> None:
    """Intake 5dc7f3e2: plain 7,000-byte bodies held one to four facet records."""

    from dtc_cli.commands.projects import MAX_ITEMS, MAX_REQUEST_BYTES, gzip_chunks

    items = [_facet_record(index) for index in range(250)]
    plain_per_call = MAX_REQUEST_BYTES // len(json.dumps(items[0]).encode())
    chunks = gzip_chunks(items, extra={"dry_run": False})
    assert [item for chunk in chunks for item in chunk] == items
    assert max(len(chunk) for chunk in chunks) <= MAX_ITEMS
    for chunk in chunks:
        assert len(gzip_body({"items": chunk, "dry_run": False})) <= MAX_REQUEST_BYTES
    # Several times the items per call of the plain bodies, which fit only a few.
    assert plain_per_call <= 6
    assert len(items) / len(chunks) >= 4 * plain_per_call

    # Repetitive records (descriptions and tags) fill the 100-item ceiling.
    records = [{"repo": f"o/r{i}", "tags": ["rag", "llm"], "source": "agent"} for i in range(250)]
    assert [len(chunk) for chunk in gzip_chunks(records, key="records")] == [100, 100, 50]


def test_the_facet_import_posts_gzip_and_the_server_reads_it(tmp_path) -> None:
    worker = tmp_path / "batch-001.out.jsonl"
    items = [_facet_record(index) for index in range(120)]
    worker.write_text("".join(json.dumps(item) + "\n" for item in items), encoding="utf-8")
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        body = json.loads(gzip.decompress(request.content))
        return httpx.Response(200, json={"created": len(body["items"]), "results": []})

    client = DtcClient("https://example.invalid", "token")
    client._http = httpx.Client(
        base_url="https://example.invalid", transport=httpx.MockTransport(handler)
    )
    with patch("dtc_cli.commands.projects.get_client", return_value=client):
        imported = CliRunner().invoke(cli, ["projects", "facets", "import", str(worker)])
    assert imported.exit_code == 0, imported.output
    assert json.loads(imported.output)["created"] == 120
    assert 2 <= len(sent) <= 6
    for request in sent:
        assert request.headers["content-encoding"] == "gzip"
        assert request.headers["content-type"] == "application/json"
        assert len(request.content) <= 7000


def test_local_live_url_is_rejected_before_sending() -> None:
    from dtc_cli import facet_evidence

    record = {
        "repo": "a/b",
        "facets": {"deployment": "live", "live_url": "http://localhost:8000"},
        "evidence": {},
    }
    _sent, problems = facet_evidence.check(record, "Open http://localhost:8000 to use it.")
    assert "live_url:local_address_use_deployment_local_only" in problems
    assert not facet_evidence.is_local_url("https://18.197.170.116.sslip.io/app")


def test_facets_clear_cli_chunks_plain_text_and_reports(tmp_path) -> None:
    repo_list = tmp_path / "unavailable.txt"
    repo_list.write_text(
        "# comment\n" + "\n".join(f"owner/repo-{i}" for i in range(105)) + "\n",
        encoding="utf-8",
    )
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/admin/project-enrichment/facets/clear"
        body = json.loads(gzip.decompress(request.content))
        sent.append(body)
        return httpx.Response(
            200,
            json={
                "dry_run": body["dry_run"],
                "total": len(body["repos"]),
                "cleared": len(body["repos"]),
                "unchanged": 0,
                "not_found": 0,
                "rejected": 0,
                "results": [
                    {"line": i, "repo": r, "result": "cleared", "facts_deleted": 3}
                    for i, r in enumerate(body["repos"], start=1)
                ],
            },
        )

    client = DtcClient("https://datatalks.club", "tok")
    client._http = httpx.Client(
        base_url="https://datatalks.club", transport=httpx.MockTransport(handler)
    )
    with patch("dtc_cli.commands.projects.get_client", return_value=client):
        res = CliRunner().invoke(
            cli, ["projects", "facets", "clear", "--file", str(repo_list), "--dry-run"]
        )
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["total"] == 105
    assert data["cleared"] == 105
    assert [len(call["repos"]) for call in sent] == [100, 5]
    assert all(call["dry_run"] is True for call in sent)
