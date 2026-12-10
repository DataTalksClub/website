"""``dtc projects enrichment|facets`` -- gallery descriptions, tags and facets."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from click.testing import CliRunner
from dtc_cli.cli import cli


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
    fake_client.post.return_value = {"created": 1, "updated": 1, "unchanged": 0, "errors": []}
    with patch("dtc_cli.commands.projects.get_client", return_value=fake_client):
        applied = runner.invoke(cli, ["projects", "enrichment", "import", "--file", str(source)])
    assert applied.exit_code == 0, applied.output
    bodies = [call.kwargs["json_body"] for call in fake_client.post.call_args_list]
    assert [body["dry_run"] for body in bodies] == [True, False]
    assert len(bodies[0]["records"]) == 2

    failing = MagicMock()
    failing.post.return_value = {"errors": [{"line": 2, "code": "invalid_tags"}]}
    with patch("dtc_cli.commands.projects.get_client", return_value=failing):
        refused = runner.invoke(cli, ["projects", "enrichment", "import", "--file", str(source)])
    assert refused.exit_code != 0
    assert failing.post.call_count == 1  # the dry run only; nothing written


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
    fake_client.post.return_value = {"created": 1, "rejected": 0, "results": [{"line": 1}]}
    fake_client.get.return_value = {"keys": []}
    with patch("dtc_cli.commands.projects.get_client", return_value=fake_client):
        imported = runner.invoke(cli, ["projects", "facets", "import", str(worker), "--dry-run"])
        vocab = runner.invoke(cli, ["projects", "facets", "vocab", "--course", "de"])
        shown = runner.invoke(cli, ["projects", "facets", "show", "a/b"])
    assert imported.exit_code != 0  # the paraphrased record is rejected locally
    assert "evidence_not_verbatim" in imported.output
    assert vocab.exit_code == 0, vocab.output
    assert shown.exit_code == 0, shown.output
    body = fake_client.post.call_args.kwargs["json_body"]
    assert len(json.dumps(body).encode()) <= 7000
    sent = body["items"]
    assert [item["repo"] for item in sent] == ["A/B"]
    assert "brief" not in sent[0]
    assert sent[0]["evidence_checked"] == "client"
    assert len(sent[0]["brief_sha256"]) == 64
    assert sent[0]["file_facets"] == {"has_docker": True}
    assert sent[0]["facets"]["bi_tool"] == ["other"]  # no Looker Studio link in the brief
    api = "/api/v1/admin/project-enrichment/facets"
    assert fake_client.post.call_args.args == (f"{api}/import",)
    assert fake_client.get.call_args_list[0].args == (f"{api}/vocabulary",)


def test_byte_chunks_stay_under_the_edge_limit() -> None:
    from dtc_cli.commands.projects import MAX_REQUEST_BYTES, byte_chunks

    items = [{"repo": f"o/r{i}", "description": "x" * 200} for i in range(200)]
    chunks = byte_chunks(items, key="records", extra={"dry_run": False})
    assert sum(len(chunk) for chunk in chunks) == 200
    for chunk in chunks:
        assert len(json.dumps({"records": chunk, "dry_run": False}).encode()) <= MAX_REQUEST_BYTES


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
