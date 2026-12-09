"""``dtc projects enrichment|facets`` -- gallery descriptions, tags and facets."""

from __future__ import annotations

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


def test_projects_facets_import_merges_briefs_and_chunks(tmp_path) -> None:
    worker = tmp_path / "batch-001.out.jsonl"
    worker.write_text(
        '{"repo": "A/B", "schema": "project-facets-v1", "course": "de"}\n', encoding="utf-8"
    )
    (tmp_path / "batch-001.briefs.jsonl").write_text(
        '{"repo": "a/b", "brief": "README text", "file_facets": {"has_docker": true}}\n',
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
    assert imported.exit_code == 0, imported.output
    assert vocab.exit_code == 0, vocab.output
    assert shown.exit_code == 0, shown.output
    body = fake_client.post.call_args.kwargs["json_body"]
    assert body["dry_run"] is True
    assert body["items"][0]["brief"] == "README text"
    assert body["items"][0]["file_facets"] == {"has_docker": True}
    api = "/api/v1/admin/project-enrichment/facets"
    assert fake_client.post.call_args.args == (f"{api}/import",)
    assert fake_client.get.call_args_list[0].args == (f"{api}/vocabulary",)
    assert fake_client.get.call_args_list[1].kwargs == {"params": {"repo": "a/b"}}
