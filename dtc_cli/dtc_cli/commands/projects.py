"""``dtc projects`` -- learner-project gallery data (courses.project_enrichment.*).

The gallery's per-repository description and tags live in the database and
are set here, never by a code push.  Nothing in these commands calls a model:
every value is the one you pass.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import click

from dtc_cli import facet_evidence
from dtc_cli.client import get_client, gzip_body
from dtc_cli.output import emit

API = "/api/v1/admin/project-enrichment"
#: The site's edge refuses request bodies over 8 KB; stay under it.  Import
#: bodies are sent gzip-encoded, so the limit applies to the compressed bytes.
MAX_REQUEST_BYTES = 7000
#: Items per request the server accepts at most (enrichment 500, facets 100).
MAX_ITEMS = 100


def gzip_chunks(
    items: list[dict[str, Any]], *, key: str = "items", extra: dict[str, Any] | None = None
) -> list[list[dict[str, Any]]]:
    """Split ``items`` into requests of at most ``MAX_ITEMS`` whose gzip body fits the edge.

    On 10 Dec 2026 the plain 7,000-byte bodies held one or two facet records,
    so an import of a few thousand repositories made thousands of calls
    (intake 5dc7f3e2); compressed, a request carries up to 100.
    """

    def compressed(chunk: list[dict[str, Any]]) -> int:
        return len(gzip_body({key: chunk, **(extra or {})}))

    chunks: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for item in items:
        if compressed([item]) > MAX_REQUEST_BYTES:
            raise click.ClickException(
                f"{item.get('repo') or item.get('submission')}: one record is over the "
                f"{MAX_REQUEST_BYTES}-byte request limit even compressed."
            )
        if current and (
            len(current) >= MAX_ITEMS or compressed([*current, item]) > MAX_REQUEST_BYTES
        ):
            chunks.append(current)
            current = []
        current.append(item)
    if current:
        chunks.append(current)
    return chunks


@click.group()
def projects() -> None:
    """Learner-project gallery data: descriptions, tags and facets."""


@projects.group("enrichment")
def enrichment() -> None:
    """A submitted repository's gallery description and tags.

    Name the repository by submission id (--submission) or by its GitHub URL
    or owner/name (--repo).  Rows written here are marked with their source
    (manual, or agent-<kind>) and the editor, and ingest runs never overwrite
    them.
    """


def _target(submission: int | None, repo: str) -> dict[str, Any]:
    if submission is None and not repo:
        raise click.UsageError("Give --submission ID or --repo URL.")
    target: dict[str, Any] = {}
    if submission is not None:
        target["submission"] = submission
    if repo:
        target["repo"] = repo
    return target


@enrichment.command("get")
@click.option("--submission", type=int, default=None, help="Project submission id.")
@click.option("--repo", default="", help="GitHub repository URL or owner/name.")
def enrichment_get_cmd(submission: int | None, repo: str) -> None:
    """Show a repository's description, tags, source and submissions."""
    emit(get_client().get(API, params=_target(submission, repo)), "json")


@enrichment.command("set")
@click.option("--submission", type=int, default=None, help="Project submission id.")
@click.option("--repo", default="", help="GitHub repository URL or owner/name.")
@click.option("--description", default=None, help="One line, at most 200 characters.")
@click.option(
    "--tags",
    default=None,
    help="1-6 comma-separated lowercase kebab-case tags, e.g. 'rag,qdrant,fastapi'.",
)
@click.option(
    "--source",
    default="manual",
    show_default=True,
    help="Who wrote it: manual, or agent-<kind> (e.g. agent-readme).",
)
@click.option("--dry-run", is_flag=True, help="Validate and show the change; write nothing.")
def enrichment_set_cmd(
    submission: int | None,
    repo: str,
    description: str | None,
    tags: str | None,
    source: str,
    dry_run: bool,
) -> None:
    """Set the description and/or tags (fields not given keep their value)."""
    body = _target(submission, repo)
    if description is None and tags is None:
        raise click.UsageError("Give --description and/or --tags.")
    if description is not None:
        body["description"] = description
    if tags is not None:
        body["tags"] = [tag.strip() for tag in tags.split(",") if tag.strip()]
    body["source"] = source
    if dry_run:
        body["dry_run"] = True
    emit(get_client().post(f"{API}/set", json_body=body), "json")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError as exc:
            raise click.ClickException(f"{path}:{number}: not JSON ({exc}).") from exc
        if not isinstance(record, dict):
            raise click.ClickException(f"{path}:{number}: a line is one JSON object.")
        records.append(record)
    if not records:
        raise click.ClickException(f"{path} has no records.")
    return records


def _import(records: list[dict[str, Any]], *, dry_run: bool) -> dict[str, Any]:
    client = get_client()
    total: dict[str, Any] = {
        "dry_run": dry_run,
        "total": len(records),
        "created": 0,
        "updated": 0,
        "unchanged": 0,
        "errors": [],
        "results": [],
    }
    start = 0
    for chunk in gzip_chunks(records, key="records", extra={"dry_run": dry_run}):
        data = client.post_gzip(f"{API}/import", json_body={"records": chunk, "dry_run": dry_run})
        for key in ("created", "updated", "unchanged"):
            total[key] += int(data.get(key, 0))
        total["errors"] += [
            {**error, "line": int(error.get("line", 0)) + start} for error in data.get("errors", [])
        ]
        total["results"] += data.get("results", [])
        start += len(chunk)
    return total


@enrichment.command("import")
@click.option(
    "--file",
    "path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    required=True,
    help="JSONL, one record per line: {repo|submission, description, tags, source}.",
)
@click.option("--dry-run", is_flag=True, help="Validate every record and report; write nothing.")
def enrichment_import_cmd(path: Path, dry_run: bool) -> None:
    """Bulk upsert descriptions and tags from a JSONL file.

    The whole file is validated first (a dry run on the server); if any line
    fails, nothing is written and the failing lines are listed.
    """
    records = _read_jsonl(path)
    checked = _import(records, dry_run=True)
    if dry_run or checked["errors"]:
        emit(checked, "json")
        if checked["errors"]:
            raise click.ClickException(
                f"{len(checked['errors'])} record(s) failed; nothing written."
            )
        return
    emit(_import(records, dry_run=False), "json")


@enrichment.command("missing")
@click.option("--course", default="", help="Course family slug, e.g. llm-zoomcamp.")
@click.option("--cohort", default="", help="Cohort slug or identifier, e.g. 2025.")
@click.option("--project", default="", help="Project slug.")
@click.option("--limit", type=int, default=100, show_default=True)
@click.option("--offset", type=int, default=0, show_default=True)
@click.option("--format", "fmt", type=click.Choice(["json", "table"]), default="json")
def enrichment_missing_cmd(
    course: str, cohort: str, project: str, limit: int, offset: int, fmt: str
) -> None:
    """List submitted repositories that have no gallery description yet."""
    params: dict[str, Any] = {
        name: value
        for name, value in (("course", course), ("cohort", cohort), ("project", project))
        if value
    }
    params["limit"] = limit
    if offset:
        params["offset"] = offset
    data = get_client().get(f"{API}/missing", params=params)
    if fmt == "table":
        rows = [
            {
                "submission": item["submission"]["id"],
                "repo": item["repo"],
                "missing": item["missing"],
                "course": item["submission"]["course"],
                "cohort": item["submission"]["cohort"],
                "project": item["submission"]["project"],
            }
            for item in data.get("items", [])
        ]
        emit(
            rows, "table", columns=["submission", "repo", "missing", "course", "cohort", "project"]
        )
        click.echo(f"{data.get('total', 0)} missing in total")
        return
    emit(data, "json")


# --- facets (courses.project_facets.*) -------------------------------------

FACETS_API = f"{API}/facets"


@projects.group("facets")
def facets() -> None:
    """Filterable project facets (cloud, deployment, stack, ...), project-facets-v1.

    Workers write one JSONL line per brief from `scripts/project_facets_prepare.py`;
    `import` merges each line with its brief and file facets and the server
    validates it against the vocabulary (`dtc projects facets vocab`).
    """


@facets.command("show")
@click.argument("repo", required=False, default="")
@click.option("--submission", type=int, default=None, help="Project submission id.")
def facets_show_cmd(repo: str, submission: int | None) -> None:
    """Show a repository's stored facets with confidence and evidence."""
    emit(get_client().get(FACETS_API, params=_target(submission, repo)), "json")


@facets.command("vocab")
@click.option("--course", default="", help="Scope (de, ml, mlops, llm, adt, sma) or family slug.")
def facets_vocab_cmd(course: str) -> None:
    """Print the facet vocabulary (keys, values, scopes, aliases)."""
    params = {"course": course} if course else {}
    emit(get_client().get(f"{FACETS_API}/vocabulary", params=params), "json")


def _briefs(path: Path | None) -> dict[str, dict[str, Any]]:
    if path is None:
        return {}
    files = sorted(path.glob("*.briefs.jsonl")) if path.is_dir() else [path]
    found: dict[str, dict[str, Any]] = {}
    for file in files:
        for record in _read_jsonl(file):
            repo = str(record.get("repo") or "").lower()
            if repo:
                found[repo] = record
    return found


@facets.command("import")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option(
    "--briefs",
    type=click.Path(exists=True, path_type=Path),
    default=None,
    help="The prepare output (a *.briefs.jsonl file or its directory); "
    "default: <PATH stem>.briefs.jsonl next to PATH when present.",
)
@click.option("--dry-run", is_flag=True, help="Validate every record and report; write nothing.")
def facets_import_cmd(path: Path, briefs: Path | None, dry_run: bool) -> None:
    """Import a worker's facets JSONL (each valid line replaces that repo's facets)."""
    if briefs is None:
        stem = path.name.split(".")[0]
        sibling = path.with_name(f"{stem}.briefs.jsonl")
        briefs = sibling if sibling.exists() else None
    by_repo = _briefs(briefs)
    items: list[dict[str, Any]] = []
    local: list[dict[str, Any]] = []
    for line, record in enumerate(_read_jsonl(path), start=1):
        brief = by_repo.get(str(record.get("repo") or "").lower())
        if brief is None:
            items.append(record)
            continue
        if "file_facets" not in record:
            record = {**record, "file_facets": brief.get("file_facets", {})}
        sent, problems = facet_evidence.check(record, str(brief.get("brief") or ""))
        if problems:
            local.append(
                {
                    "line": line,
                    "repo": record.get("repo", ""),
                    "result": "rejected",
                    "problems": problems,
                    "warnings": [],
                }
            )
            continue
        items.append(sent)
    client = get_client()
    total: dict[str, Any] = {
        "dry_run": dry_run,
        "total": len(items) + len(local),
        "created": 0,
        "updated": 0,
        "unchanged": 0,
        "rejected": len(local),
        "results": list(local),
    }
    start = 0
    for chunk in gzip_chunks(items, extra={"dry_run": dry_run}):
        data = client.post_gzip(
            f"{FACETS_API}/import", json_body={"items": chunk, "dry_run": dry_run}
        )
        for key in ("created", "updated", "unchanged", "rejected"):
            total[key] += int(data.get(key, 0))
        total["results"] += [
            {**result, "line": int(result.get("line", 0)) + start}
            for result in data.get("results", [])
        ]
        start += len(chunk)
    emit(total, "json")
    if total["rejected"]:
        raise click.ClickException(f"{total['rejected']} record(s) rejected (see results).")


@facets.command("queue")
@click.option("--course", default="", help="Scope (de, ml, ...) or family slug.")
@click.option("--include-failed", is_flag=True, help="Also repos with no passed submission.")
@click.option("--all", "include_done", is_flag=True, help="Also repos already extracted.")
@click.option(
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="Write the items as JSONL (the prepare script's --repos-from input).",
)
def facets_queue_cmd(
    course: str, include_failed: bool, include_done: bool, output: Path | None
) -> None:
    """List repositories waiting for facet extraction (passed, not yet extracted)."""
    params: dict[str, Any] = {}
    if course:
        params["course"] = course
    if include_failed:
        params["passed"] = "false"
    if include_done:
        params["pending"] = "false"
    data = get_client().get(f"{FACETS_API}/queue", params=params)
    if output is not None:
        output.write_text(
            "".join(json.dumps(item) + "\n" for item in data.get("items", [])), encoding="utf-8"
        )
        click.echo(f"{len(data.get('items', []))} repositories written to {output}")
        return
    emit(data, "json")


def _read_repo_lines(path: Path) -> list[str]:
    repos: list[str] = []
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("{"):
            try:
                record = json.loads(line)
            except ValueError as exc:
                raise click.ClickException(f"{path}:{number}: not JSON ({exc}).") from exc
            if not isinstance(record, dict) or not str(record.get("repo") or "").strip():
                raise click.ClickException(f"{path}:{number}: JSON line must have a 'repo' field.")
            repos.append(str(record["repo"]).strip())
        else:
            repos.append(line)
    return repos


@facets.command("clear")
@click.argument("repos", nargs=-1)
@click.option(
    "--file",
    "path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Plain text (one owner/name or URL per line) or JSONL with a 'repo' field.",
)
@click.option("--dry-run", is_flag=True, help="Report what would be cleared; write nothing.")
def facets_clear_cmd(repos: tuple[str, ...], path: Path | None, dry_run: bool) -> None:
    """Clear (delete) stored facets for one or more repositories."""
    targets = [r.strip() for r in repos if r.strip()]
    if path is not None:
        targets.extend(_read_repo_lines(path))
    if not targets:
        raise click.UsageError("Pass at least one REPO argument or --file PATH.")

    client = get_client()
    total: dict[str, Any] = {
        "dry_run": dry_run,
        "total": len(targets),
        "cleared": 0,
        "unchanged": 0,
        "not_found": 0,
        "rejected": 0,
        "results": [],
    }
    start = 0
    for index in range(0, len(targets), MAX_ITEMS):
        chunk = targets[index : index + MAX_ITEMS]
        data = client.post_gzip(
            f"{FACETS_API}/clear", json_body={"repos": chunk, "dry_run": dry_run}
        )
        for key in ("cleared", "unchanged", "not_found", "rejected"):
            total[key] += int(data.get(key, 0))
        total["results"] += [
            {**result, "line": int(result.get("line", 0)) + start}
            for result in data.get("results", [])
        ]
        start += len(chunk)
    emit(total, "json")
    if total["rejected"]:
        raise click.ClickException(f"{total['rejected']} repo(s) rejected (see results).")
