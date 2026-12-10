"""Staff services for project gallery facets (``ProjectRepoFacet``).

The write path for facet rows: the management API
(``courses.project_facets.*``) and ``dtc projects facets``.  A record is a
worker's project-facets-v1 line merged with the deterministic file facets and
the brief it was read from (the brief is used to check evidence and never
stored).  Every record goes through
:func:`courses.services.project_facets.validate_record`; a valid one replaces
the repository's whole facet set in one transaction, and a replay of the same
set reports ``unchanged``.  No model is called anywhere on this path.
"""

from __future__ import annotations

from typing import Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from core.page_cache import coalesced_invalidations
from courses.models import ProjectRepoEnrichment, ProjectRepoFacet, ProjectSubmission
from courses.services import project_facets as vocab
from courses.services.project_enrichment_admin import (
    ProjectEnrichmentAdminError,
    _target,
    note_bulk_writes,
    repo_slug,
)

IMPORT_MAX_ITEMS = 100


def _row(repo_lower: str) -> ProjectRepoEnrichment | None:
    return ProjectRepoEnrichment.objects.filter(repo_lower=repo_lower).first()


def repo_scopes(repo_lower: str) -> set[str]:
    """Facet scopes of the course families this repository was submitted to."""

    owner = repo_lower.split("/", 1)[0]
    scopes: set[str] = set()
    links = ProjectSubmission.objects.filter(
        github_link__icontains=f"github.com/{owner}/"
    ).values_list("github_link", "project__course__course__slug")
    for link, family in links[:500]:
        identity = repo_slug(link)
        if identity is not None and identity[1] == repo_lower:
            scope = vocab.scope_for_family(family or "")
            if scope:
                scopes.add(scope)
    return scopes


def _facet_state(row: ProjectRepoEnrichment | None) -> dict[str, Any]:
    if row is None:
        return {
            "facets_version": "",
            "facets_evidence_checked": "",
            "facets_extracted_at": None,
            "facets": {},
            "rows": [],
        }
    rows = list(row.facet_rows.order_by("key", "value"))
    grouped: dict[str, list[str]] = {}
    for fact in rows:
        grouped.setdefault(fact.key, []).append(fact.value)
    return {
        "facets_version": row.facets_version,
        "facets_evidence_checked": row.facets_evidence_checked,
        "facets_extracted_at": (
            row.facets_extracted_at.isoformat() if row.facets_extracted_at else None
        ),
        "facets": grouped,
        "rows": [
            {
                "key": fact.key,
                "value": fact.value,
                "confidence": fact.confidence,
                "evidence": fact.evidence,
            }
            for fact in rows
        ],
    }


def read_project_facets(payload: dict[str, Any], *, context: Any = None) -> dict[str, Any]:
    """A repository's stored facets, grouped by key, with evidence."""

    del context
    repo, repo_lower, submission_id = _target(payload)
    row = _row(repo_lower)
    return {
        "repo": row.repo if row is not None else repo,
        "submission": submission_id,
        "has_enrichment_row": row is not None,
        "scopes": sorted(repo_scopes(repo_lower)),
        **_facet_state(row),
    }


def read_facet_vocabulary(payload: dict[str, Any], *, context: Any = None) -> dict[str, Any]:
    """The project-facets-v1 vocabulary, optionally for one course scope."""

    del context
    course = str(payload.get("course") or "")
    scope = vocab.scope_for_family(course) if course else ""
    if course and not scope:
        raise ProjectEnrichmentAdminError(
            400, "unknown_scope", f"course is one of {', '.join(vocab.SCOPES)} or a family slug."
        )
    return vocab.vocabulary(scope)


def _check(record: Any) -> tuple[ProjectRepoEnrichment, vocab.ValidatedRecord]:
    """Validate one record against the vocabulary and the repository's course."""

    if not isinstance(record, dict):
        raise vocab.FacetRecordError(["record_not_object"])
    identity = repo_slug(str(record.get("repo") or ""))
    if identity is None:
        raise vocab.FacetRecordError(["repo_missing"])
    row = _row(identity[1])
    if row is None:
        raise vocab.FacetRecordError(["no_enrichment_row"])
    scopes = repo_scopes(identity[1])
    course = str(record.get("course") or "")
    course_scope = course if course in scopes or not scopes else sorted(scopes)[0]
    validated = vocab.validate_record(record, course_scope=course_scope)
    return row, validated


def _replace(row: ProjectRepoEnrichment, validated: vocab.ValidatedRecord, *, apply: bool) -> str:
    """Replace ``row``'s facet set; return ``created``/``updated``/``unchanged``."""

    wanted = sorted(fact.as_tuple() for fact in validated.facts)
    current = sorted(row.facet_rows.values_list("key", "value", "confidence", "evidence"))
    if (
        current == wanted
        and row.facets_version == vocab.SCHEMA
        and row.facets_evidence_checked == validated.evidence_checked
        and row.facets_brief_sha256 == validated.brief_sha256
    ):
        return "unchanged"
    outcome = "updated" if row.facets_version or current else "created"
    if apply:
        with transaction.atomic():
            locked = ProjectRepoEnrichment.objects.get(pk=row.pk)
            ProjectRepoFacet.objects.filter(enrichment=locked).delete()
            ProjectRepoFacet.objects.bulk_create(
                [
                    ProjectRepoFacet(
                        enrichment=locked,
                        key=key,
                        value=value,
                        confidence=confidence,
                        evidence=evidence,
                    )
                    for key, value, confidence, evidence in wanted
                ]
            )
            locked.facets_version = vocab.SCHEMA
            locked.facets_extracted_at = timezone.now()
            locked.facets_evidence_checked = validated.evidence_checked
            locked.facets_brief_sha256 = validated.brief_sha256
            locked.save(
                update_fields=[
                    "facets_version",
                    "facets_extracted_at",
                    "facets_evidence_checked",
                    "facets_brief_sha256",
                    "updated_at",
                ]
            )
    return outcome


def _one(record: Any, *, apply: bool) -> dict[str, Any]:
    repo = str(record.get("repo") or "") if isinstance(record, dict) else ""
    try:
        row, validated = _check(record)
    except vocab.FacetRecordError as error:
        return {"repo": repo, "result": "rejected", "problems": error.problems, "warnings": []}
    outcome = _replace(row, validated, apply=apply)
    return {
        "repo": row.repo,
        "result": outcome,
        "facts": len(validated.facts),
        "problems": [],
        "warnings": validated.warnings,
    }


def set_project_facets(payload: dict[str, Any], *, context: Any = None) -> dict[str, Any]:
    """Replace one repository's facet set (PUT); ``dry_run`` writes nothing."""

    del context
    body = dict(payload)
    dry_run = body.pop("dry_run", False)
    if not isinstance(dry_run, bool):
        raise ProjectEnrichmentAdminError(400, "invalid_dry_run", "dry_run is a boolean.")
    result = _one(body, apply=not dry_run)
    if result["result"] == "rejected":
        status = 404 if result["problems"] == ["no_enrichment_row"] else 400
        raise ProjectEnrichmentAdminError(
            status, "invalid_facets", "; ".join(result["problems"])[:900]
        )
    identity = repo_slug(str(body.get("repo")))
    row = _row(identity[1]) if identity else None
    return {**result, "dry_run": dry_run, **_facet_state(row)}


def import_project_facets(payload: dict[str, Any], *, context: Any = None) -> dict[str, Any]:
    """Validate and apply up to 100 records; each valid one replaces its repo's set.

    Rejected records are listed with every problem and change nothing; the
    others apply together in one transaction (a replay reports
    ``unchanged``).  ``dry_run`` validates and reports without writing.

    The statements do not grow with the items (intake 5dc7f3e2): one read of
    the enrichment rows with their stored facets, one of the repositories'
    course families, then one delete, one insert and one update for every
    changed repository together.  Bulk writes send no model signal, so the
    page cache and the shared TTL caches are told once per model, inside one
    ``coalesced_invalidations`` block: one project-gallery bump per call.
    """

    del context
    if set(payload) - {"items", "dry_run"}:
        raise ProjectEnrichmentAdminError(400, "invalid_fields", "Send items and dry_run only.")
    items = payload.get("items")
    dry_run = payload.get("dry_run", False)
    if not isinstance(dry_run, bool):
        raise ProjectEnrichmentAdminError(400, "invalid_dry_run", "dry_run is a boolean.")
    if not isinstance(items, list) or not items:
        raise ProjectEnrichmentAdminError(400, "invalid_items", "items is a non-empty list.")
    if len(items) > IMPORT_MAX_ITEMS:
        raise ProjectEnrichmentAdminError(
            400, "too_many_items", f"Send at most {IMPORT_MAX_ITEMS} items per request."
        )
    with coalesced_invalidations():
        results = _import_items(items, apply=not dry_run)
    counts = {"created": 0, "updated": 0, "unchanged": 0, "rejected": 0}
    for result in results:
        counts[result["result"]] += 1
    return {"dry_run": dry_run, "total": len(items), **counts, "results": results}


def _bulk_repo_scopes(repo_keys: set[str]) -> dict[str, set[str]]:
    """``repo_scopes`` for many repositories in one read."""

    owners = sorted({key.split("/", 1)[0] for key in repo_keys})
    scopes: dict[str, set[str]] = {key: set() for key in repo_keys}
    if not owners:
        return scopes
    match = Q()
    for owner in owners:
        match |= Q(github_link__icontains=f"github.com/{owner}/")
    links = ProjectSubmission.objects.filter(match).values_list(
        "github_link", "project__course__course__slug"
    )
    for link, family in links:
        identity = repo_slug(link)
        if identity is None or identity[1] not in scopes:
            continue
        scope = vocab.scope_for_family(family or "")
        if scope:
            scopes[identity[1]].add(scope)
    return scopes


#: The enrichment columns the facet import compares and writes.
_ROW_FIELDS = ("id", "repo", "repo_lower", "facets_version", "facets_evidence_checked")
_FACET_FIELDS = ("key", "value", "confidence", "evidence")


def _rows_with_facets(
    keys: set[str],
) -> tuple[dict[str, ProjectRepoEnrichment], dict[int, list[tuple[str, str, str, str]]]]:
    """The enrichment rows named by ``keys`` and their stored facets, in one read.

    One LEFT JOIN row per facet (or one per row without facets).  The rows
    come back as partial instances: the import updates only the facet
    columns (``bulk_update``).
    """

    rows: dict[str, ProjectRepoEnrichment] = {}
    facets: dict[int, list[tuple[str, str, str, str]]] = {}
    if not keys:
        return rows, facets
    joined = ProjectRepoEnrichment.objects.filter(repo_lower__in=keys).values_list(
        *_ROW_FIELDS,
        "facets_brief_sha256",
        *(f"facet_rows__{field}" for field in _FACET_FIELDS),
    )
    for pk, repo, repo_lower, version, checked, brief, *fact in joined:
        if repo_lower not in rows:
            rows[repo_lower] = ProjectRepoEnrichment(
                pk=pk,
                repo=repo,
                repo_lower=repo_lower,
                facets_version=version,
                facets_evidence_checked=checked,
                facets_brief_sha256=brief,
            )
            facets[pk] = []
        if fact[0] is not None:
            facets[pk].append((fact[0], fact[1], fact[2], fact[3]))
    return rows, facets


def _rejected(repo: str, problems: list[str]) -> dict[str, Any]:
    return {"repo": repo, "result": "rejected", "problems": problems, "warnings": []}


def _import_items(items: list[Any], *, apply: bool) -> list[dict[str, Any]]:
    """The per-line results of an import; writes every changed set together when ``apply``."""

    identities = [
        repo_slug(str(item.get("repo") or "")) if isinstance(item, dict) else None for item in items
    ]
    keys = {identity[1] for identity in identities if identity is not None}
    rows, current = _rows_with_facets(keys)
    scopes = _bulk_repo_scopes(set(rows))
    results: list[dict[str, Any]] = []
    accepted: list[tuple[int, ProjectRepoEnrichment, vocab.ValidatedRecord]] = []
    seen: set[str] = set()
    for index, (item, identity) in enumerate(zip(items, identities, strict=True), start=1):
        repo = str(item.get("repo") or "") if isinstance(item, dict) else ""
        if identity is not None and identity[1] in seen:
            results.append({"line": index, **_rejected(identity[0], ["duplicate_repo"])})
            continue
        if identity is not None:
            seen.add(identity[1])
        if not isinstance(item, dict):
            results.append({"line": index, **_rejected(repo, ["record_not_object"])})
            continue
        if identity is None:
            results.append({"line": index, **_rejected(repo, ["repo_missing"])})
            continue
        row = rows.get(identity[1])
        if row is None:
            results.append({"line": index, **_rejected(repo, ["no_enrichment_row"])})
            continue
        known = scopes.get(identity[1], set())
        course = str(item.get("course") or "")
        course_scope = course if course in known or not known else sorted(known)[0]
        try:
            validated = vocab.validate_record(item, course_scope=course_scope)
        except vocab.FacetRecordError as error:
            results.append({"line": index, **_rejected(repo, error.problems)})
            continue
        results.append(
            {
                "line": index,
                "repo": row.repo,
                "result": "",
                "facts": len(validated.facts),
                "problems": [],
                "warnings": validated.warnings,
            }
        )
        accepted.append((len(results) - 1, row, validated))
    if not accepted:
        return results
    changed: list[tuple[ProjectRepoEnrichment, vocab.ValidatedRecord, list[tuple]]] = []
    for position, row, validated in accepted:
        wanted = sorted(fact.as_tuple() for fact in validated.facts)
        stored = sorted(current[row.pk])
        if (
            stored == wanted
            and row.facets_version == vocab.SCHEMA
            and row.facets_evidence_checked == validated.evidence_checked
            and row.facets_brief_sha256 == validated.brief_sha256
        ):
            results[position]["result"] = "unchanged"
            continue
        results[position]["result"] = "updated" if row.facets_version or stored else "created"
        changed.append((row, validated, wanted))
    if apply and changed:
        _write_facet_sets(changed)
    return results


def _write_facet_sets(
    changed: list[tuple[ProjectRepoEnrichment, vocab.ValidatedRecord, list[tuple]]],
) -> None:
    """Replace the facet sets of ``changed`` rows: one delete, one insert, one update."""

    now = timezone.now()
    with transaction.atomic():
        # A raw delete: facets have no dependants, and the collector's
        # per-row SELECT and signals are what the bulk path avoids.
        stale = ProjectRepoFacet.objects.filter(enrichment_id__in=[row.pk for row, _, _ in changed])
        stale._raw_delete(stale.db)
        ProjectRepoFacet.objects.bulk_create(
            [
                ProjectRepoFacet(
                    enrichment_id=row.pk,
                    key=key,
                    value=value,
                    confidence=confidence,
                    evidence=evidence,
                )
                for row, _, wanted in changed
                for key, value, confidence, evidence in wanted
            ]
        )
        for row, validated, _ in changed:
            row.facets_version = vocab.SCHEMA
            row.facets_extracted_at = now
            row.facets_evidence_checked = validated.evidence_checked
            row.facets_brief_sha256 = validated.brief_sha256
            row.updated_at = now
        ProjectRepoEnrichment.objects.bulk_update(
            [row for row, _, _ in changed],
            [
                "facets_version",
                "facets_extracted_at",
                "facets_evidence_checked",
                "facets_brief_sha256",
                "updated_at",
            ],
        )
        note_bulk_writes(ProjectRepoFacet, ProjectRepoEnrichment)


def _clear_facet_sets(rows: list[ProjectRepoEnrichment]) -> None:
    """Remove every stored facet and facet metadata for ``rows`` in one transaction."""

    now = timezone.now()
    with transaction.atomic():
        stale = ProjectRepoFacet.objects.filter(enrichment_id__in=[row.pk for row in rows])
        stale._raw_delete(stale.db)
        for row in rows:
            row.facets_version = ""
            row.facets_extracted_at = None
            row.facets_evidence_checked = ""
            row.facets_brief_sha256 = ""
            row.updated_at = now
        ProjectRepoEnrichment.objects.bulk_update(
            rows,
            [
                "facets_version",
                "facets_extracted_at",
                "facets_evidence_checked",
                "facets_brief_sha256",
                "updated_at",
            ],
        )
        note_bulk_writes(ProjectRepoFacet, ProjectRepoEnrichment)


def clear_project_facets(payload: dict[str, Any], *, context: Any = None) -> dict[str, Any]:
    """Delete stored facets for up to 100 repositories (with dry run).

    Keeps the ``ProjectRepoEnrichment`` row (description/tags) intact and clears
    only its ``ProjectRepoFacet`` rows and facet extraction metadata.
    """

    del context
    if set(payload) - {"repos", "dry_run"}:
        raise ProjectEnrichmentAdminError(400, "invalid_fields", "Send repos and dry_run only.")
    repos = payload.get("repos")
    dry_run = payload.get("dry_run", False)
    if not isinstance(dry_run, bool):
        raise ProjectEnrichmentAdminError(400, "invalid_dry_run", "dry_run is a boolean.")
    if not isinstance(repos, list) or not repos:
        raise ProjectEnrichmentAdminError(400, "invalid_repos", "repos is a non-empty list.")
    if len(repos) > IMPORT_MAX_ITEMS:
        raise ProjectEnrichmentAdminError(
            400, "too_many_items", f"Send at most {IMPORT_MAX_ITEMS} repos per request."
        )

    identities = [repo_slug(str(item or "")) if isinstance(item, str) else None for item in repos]
    keys = {identity[1] for identity in identities if identity is not None}
    rows, current = _rows_with_facets(keys)
    results: list[dict[str, Any]] = []
    to_clear: list[ProjectRepoEnrichment] = []
    seen: set[str] = set()
    for index, (raw, identity) in enumerate(zip(repos, identities, strict=True), start=1):
        label = str(raw or "") if isinstance(raw, str) else ""
        if identity is None:
            results.append({"line": index, "repo": label, "result": "rejected", "facts_deleted": 0})
            continue
        if identity[1] in seen:
            results.append(
                {"line": index, "repo": identity[0], "result": "unchanged", "facts_deleted": 0}
            )
            continue
        seen.add(identity[1])
        row = rows.get(identity[1])
        if row is None:
            results.append(
                {"line": index, "repo": identity[0], "result": "not_found", "facts_deleted": 0}
            )
            continue
        stored = current.get(row.pk, [])
        has_metadata = bool(
            row.facets_version or row.facets_evidence_checked or row.facets_brief_sha256
        )
        if not stored and not has_metadata:
            results.append(
                {"line": index, "repo": row.repo, "result": "unchanged", "facts_deleted": 0}
            )
            continue
        results.append(
            {
                "line": index,
                "repo": row.repo,
                "result": "cleared",
                "facts_deleted": len(stored),
            }
        )
        to_clear.append(row)

    if not dry_run and to_clear:
        with coalesced_invalidations():
            _clear_facet_sets(to_clear)

    counts = {"cleared": 0, "unchanged": 0, "not_found": 0, "rejected": 0}
    for result in results:
        counts[result["result"]] += 1
    return {"dry_run": dry_run, "total": len(repos), **counts, "results": results}


QUEUE_MAX_LIMIT = 5000


def list_facet_queue(payload: dict[str, Any], *, context: Any = None) -> dict[str, Any]:
    """Repositories to extract facets for: the prepare script's input list.

    One item per repository with an enrichment row (its newest submission),
    in a course family that has a facet scope.  ``passed`` (default true)
    keeps repositories with at least one passed submission; ``pending``
    (default true) keeps those not yet extracted with the current schema.
    """

    del context

    def flag(name: str, default: bool) -> bool:
        raw = str(payload.get(name, "")).strip().lower()
        if not raw:
            return default
        if raw in {"true", "1", "yes"}:
            return True
        if raw in {"false", "0", "no"}:
            return False
        raise ProjectEnrichmentAdminError(400, "invalid_flag", f"{name} is true or false.")

    passed_only = flag("passed", True)
    pending_only = flag("pending", True)
    try:
        limit = int(payload.get("limit") or QUEUE_MAX_LIMIT)
    except (TypeError, ValueError) as error:
        raise ProjectEnrichmentAdminError(400, "invalid_page", "limit is an integer.") from error
    if not 1 <= limit <= QUEUE_MAX_LIMIT:
        raise ProjectEnrichmentAdminError(400, "invalid_page", f"limit is 1-{QUEUE_MAX_LIMIT}.")
    course = str(payload.get("course") or "")
    wanted_scope = vocab.scope_for_family(course) if course else ""
    if course and not wanted_scope:
        raise ProjectEnrichmentAdminError(400, "unknown_scope", "Unknown course scope.")

    submissions = ProjectSubmission.objects.values_list(
        "github_link",
        "passed",
        "project__course__course__slug",
        "project__course__identifier",
    ).order_by("-submitted_at", "-pk")
    repos: dict[str, dict[str, Any]] = {}
    for link, passed, family, cohort in submissions.iterator(chunk_size=2000):
        identity = repo_slug(link)
        if identity is None:
            continue
        scope = vocab.scope_for_family(family or "")
        if not scope or (wanted_scope and scope != wanted_scope):
            continue
        item = repos.get(identity[1])
        if item is None:
            repos[identity[1]] = {
                "repo": identity[0],
                "course": family,
                "scope": scope,
                "cohort": cohort,
                "passed": bool(passed),
            }
        elif passed:
            item["passed"] = True
    rows = {
        repo_lower: (repo, version)
        for repo_lower, repo, version in ProjectRepoEnrichment.objects.filter(
            repo_lower__in=list(repos)
        ).values_list("repo_lower", "repo", "facets_version")
    }
    items = []
    without_row = 0
    for repo_lower, item in repos.items():
        if passed_only and not item["passed"]:
            continue
        if repo_lower not in rows:
            without_row += 1
            continue
        repo, version = rows[repo_lower]
        if pending_only and version == vocab.SCHEMA:
            continue
        items.append({**item, "repo": repo, "facets_version": version})
    items.sort(key=lambda entry: (entry["scope"], entry["repo"].lower()))
    return {
        "schema": vocab.SCHEMA,
        "total": len(items),
        "without_enrichment_row": without_row,
        "items": items[:limit],
    }
