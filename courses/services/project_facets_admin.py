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
from django.utils import timezone

from courses.models import ProjectRepoEnrichment, ProjectRepoFacet, ProjectSubmission
from courses.services import project_facets as vocab
from courses.services.project_enrichment_admin import (
    ProjectEnrichmentAdminError,
    _target,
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
    others apply, each in its own transaction (a replay reports
    ``unchanged``).  ``dry_run`` validates and reports without writing.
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
    seen: set[str] = set()
    results: list[dict[str, Any]] = []
    for index, item in enumerate(items, start=1):
        identity = repo_slug(str(item.get("repo") or "")) if isinstance(item, dict) else None
        result: dict[str, Any]
        if identity is not None and identity[1] in seen:
            result = {
                "repo": identity[0],
                "result": "rejected",
                "problems": ["duplicate_repo"],
                "warnings": [],
            }
        else:
            result = _one(item, apply=not dry_run)
            if identity is not None:
                seen.add(identity[1])
        results.append({"line": index, **result})
    counts = {"created": 0, "updated": 0, "unchanged": 0, "rejected": 0}
    for result in results:
        counts[result["result"]] += 1
    return {"dry_run": dry_run, "total": len(items), **counts, "results": results}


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
