"""Staff services for the project gallery's repository enrichment.

``courses.ProjectRepoEnrichment`` holds one row per submitted GitHub
repository; the gallery shows its ``card_summary`` (the description) and
``topics`` (the tags).  This is the sanctioned write path for people and
agents -- the management API (``courses.project_enrichment.*``) and the
``dtc projects enrichment`` CLI -- and it makes no model calls: every value
comes from the request.

A row written here records who wrote it (``source`` ``manual`` or
``agent-*``, ``edited_by``, ``edited_at``); the LLM ingest and the JSONL
importer skip such rows, so a reviewed description is never replaced by a
generated one.
"""

from __future__ import annotations

import re
from typing import Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from courses.models import ProjectRepoEnrichment, ProjectSubmission
from courses.models.project_repo_enrichment import MANUAL_SOURCE
from courses.services.project_gallery_links import github_location
from courses.services.project_titles import summary_problems

DESCRIPTION_MAX_CHARS = ProjectRepoEnrichment._meta.get_field("card_summary").max_length or 200
TAGS_MIN = 1
TAGS_MAX = 6
TAG_MAX_CHARS = 40
IMPORT_MAX_RECORDS = 500
MISSING_MAX_LIMIT = 1000

_TAG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_SOURCE = re.compile(r"manual|agent(?:-[a-z0-9]+)*")
_SLUG_PART = re.compile(r"[A-Za-z0-9_.-]+")
_FOLDER_PART = re.compile(r"[^\x00-\x1f\x7f]+")
RECORD_KEYS = frozenset({"submission", "repo", "description", "tags", "source"})


class ProjectEnrichmentAdminError(Exception):
    """Domain error mapped to HTTP status codes by the adapters."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


# --- identity ------------------------------------------------------------


def repo_slug(raw: str) -> tuple[str, str] | None:
    """``(project, project key)`` of a GitHub URL or of an ``owner/name[/folder]`` key.

    The key is the gallery's project key
    (:func:`courses.services.project_gallery_links.github_location`):
    ``owner/name`` for a whole repository, ``owner/name/<folder>`` for a
    folder inside one (``/tree/<ref>/`` dropped, lowercased).  A folder never
    resolves to the repository around it.
    """

    raw = (raw or "").strip()
    if not raw:
        return None
    if "://" in raw:
        location = github_location(raw)
        if location is None:
            return None
        return location.project_repo, location.project_key
    parts = [part for part in raw.removeprefix("github.com/").strip("/").split("/") if part]
    if len(parts) < 2:
        return None
    parts[1] = parts[1].removesuffix(".git").removesuffix(".GIT")
    if not all(_SLUG_PART.fullmatch(part) for part in parts[:2]) or not all(
        _FOLDER_PART.fullmatch(part) for part in parts[2:]
    ):
        return None
    key = "/".join(parts)
    if len(key) > 300:
        return None
    return key, key.lower()


def _submission_pk(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError) as error:
        raise ProjectEnrichmentAdminError(
            400, "invalid_submission", "submission must be a submission id."
        ) from error


def _submission(value: Any, known: dict[int, ProjectSubmission] | None = None) -> ProjectSubmission:
    pk = _submission_pk(value)
    if known is not None:
        submission = known.get(pk)
    else:
        submission = ProjectSubmission.objects.filter(pk=pk).only("pk", "github_link").first()
    if submission is None:
        raise ProjectEnrichmentAdminError(404, "unknown_submission", "Submission was not found.")
    return submission


def _target(
    payload: dict[str, Any], submissions: dict[int, ProjectSubmission] | None = None
) -> tuple[str, str, int | None]:
    """``(repo, repo_lower, submission id)`` named by ``submission`` or ``repo``.

    ``submissions`` are the submissions a bulk import already read by id.
    """

    submission_value = payload.get("submission")
    repo_value = payload.get("repo")
    if submission_value in (None, "") and not repo_value:
        raise ProjectEnrichmentAdminError(
            400, "missing_target", "Name a submission id or a repository URL."
        )
    submission_id = None
    identity = None
    if submission_value not in (None, ""):
        submission = _submission(submission_value, submissions)
        submission_id = submission.pk
        identity = repo_slug(submission.github_link)
        if identity is None:
            raise ProjectEnrichmentAdminError(
                409, "not_a_github_repository", "The submission does not link a GitHub repository."
            )
    if repo_value:
        if not isinstance(repo_value, str):
            raise ProjectEnrichmentAdminError(400, "invalid_repo", "repo must be a string.")
        named = repo_slug(repo_value)
        if named is None:
            raise ProjectEnrichmentAdminError(
                400, "invalid_repo", "repo must be a GitHub repository URL or owner/name."
            )
        if identity is not None and identity[1] != named[1]:
            raise ProjectEnrichmentAdminError(
                400, "target_mismatch", "The submission links a different repository."
            )
        identity = identity or named
    assert identity is not None
    return identity[0], identity[1], submission_id


# --- serialisation -------------------------------------------------------


def _row_state(row: ProjectRepoEnrichment | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "repo": row.repo,
        "description": row.card_summary,
        "tags": row.topic_list,
        "source": row.source,
        "edited_by": row.edited_by,
        "edited_at": row.edited_at.isoformat() if row.edited_at else None,
        "title": row.display_title,
        "confidence": row.confidence,
        "is_unavailable": row.is_unavailable,
        "is_coursework": row.is_coursework,
        "shown_description": row.public_summary,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _submissions_for(repo_lower: str, limit: int = 20) -> list[dict[str, Any]]:
    owner = repo_lower.split("/", 1)[0]
    candidates = (
        ProjectSubmission.objects.filter(github_link__icontains=f"github.com/{owner}/")
        .select_related("project__course__course")
        .only(
            "pk",
            "github_link",
            "project__slug",
            "project__course__slug",
            "project__course__identifier",
            "project__course__course__slug",
        )
        .order_by("-submitted_at", "-pk")
    )
    found = []
    for submission in candidates[:500]:
        identity = repo_slug(submission.github_link)
        if identity is None or identity[1] != repo_lower:
            continue
        found.append(_submission_state(submission))
        if len(found) >= limit:
            break
    return found


def _submission_state(submission: ProjectSubmission) -> dict[str, Any]:
    cohort = submission.project.course
    return {
        "id": submission.pk,
        "github_link": submission.github_link,
        "course": cohort.course.slug if cohort.course_id else "",
        "cohort": cohort.slug,
        "cohort_identifier": cohort.identifier,
        "project": submission.project.slug,
    }


# --- validation ----------------------------------------------------------


def _description(value: Any, owner: str) -> str:
    if not isinstance(value, str):
        raise ProjectEnrichmentAdminError(400, "invalid_description", "description is a string.")
    text = " ".join(value.split())
    if not text:
        raise ProjectEnrichmentAdminError(400, "invalid_description", "description is empty.")
    if len(text) > DESCRIPTION_MAX_CHARS:
        raise ProjectEnrichmentAdminError(
            400,
            "invalid_description",
            f"description is longer than {DESCRIPTION_MAX_CHARS} characters.",
        )
    problems = [
        problem
        for problem in summary_problems(text, owner)
        if not problem.startswith("longer than") and problem != "empty"
    ]
    if problems:
        raise ProjectEnrichmentAdminError(400, "invalid_description", f"description {problems[0]}.")
    return text


def _tags(value: Any) -> list[str]:
    if isinstance(value, str):
        value = [part for part in value.split(",")]
    if not isinstance(value, list) or not all(isinstance(tag, str) for tag in value):
        raise ProjectEnrichmentAdminError(400, "invalid_tags", "tags is a list of strings.")
    tags = [tag.strip() for tag in value if tag.strip()]
    if not TAGS_MIN <= len(tags) <= TAGS_MAX:
        raise ProjectEnrichmentAdminError(
            400, "invalid_tags", f"Give {TAGS_MIN} to {TAGS_MAX} tags."
        )
    for tag in tags:
        if len(tag) > TAG_MAX_CHARS or _TAG.fullmatch(tag) is None:
            raise ProjectEnrichmentAdminError(
                400,
                "invalid_tags",
                f"Tag '{tag[:TAG_MAX_CHARS]}' is not lowercase kebab-case "
                f"(a-z, 0-9 and single hyphens, at most {TAG_MAX_CHARS} characters).",
            )
    if len(set(tags)) != len(tags):
        raise ProjectEnrichmentAdminError(400, "invalid_tags", "A tag is listed twice.")
    return tags


def _source(value: Any) -> str:
    source = MANUAL_SOURCE if value in (None, "") else value
    if not isinstance(source, str) or len(source) > 40 or _SOURCE.fullmatch(source) is None:
        raise ProjectEnrichmentAdminError(
            400, "invalid_source", "source is 'manual' or 'agent' / 'agent-<kind>'."
        )
    return source


def _validated(
    record: dict[str, Any], submissions: dict[int, ProjectSubmission] | None = None
) -> tuple[str, str, int | None, dict[str, Any]]:
    """The target and the field values one set/import record writes."""

    if not isinstance(record, dict):
        raise ProjectEnrichmentAdminError(400, "invalid_record", "A record is a JSON object.")
    unknown = sorted(set(record) - RECORD_KEYS)
    if unknown:
        raise ProjectEnrichmentAdminError(
            400, "invalid_fields", f"Unknown field(s): {', '.join(unknown)}."
        )
    repo, repo_lower, submission_id = _target(record, submissions)
    values: dict[str, Any] = {}
    if "description" in record:
        values["card_summary"] = _description(record["description"], repo.split("/")[0])
    if "tags" in record:
        values["topics"] = ",".join(_tags(record["tags"]))
    if not values:
        raise ProjectEnrichmentAdminError(400, "nothing_to_set", "Give a description or tags.")
    values["source"] = _source(record.get("source"))
    return repo, repo_lower, submission_id, values


def _editor(context: Any) -> str:
    actor = getattr(context, "actor_ref", None) or "unknown"
    return str(actor)[:150]


def _apply(
    repo: str,
    repo_lower: str,
    values: dict[str, Any],
    *,
    editor: str,
    apply: bool,
    existing: ProjectRepoEnrichment | None,
) -> str:
    """Write one record; return ``created``, ``updated`` or ``unchanged``."""

    if existing is None:
        if apply:
            ProjectRepoEnrichment.objects.create(
                repo=repo,
                repo_lower=repo_lower,
                edited_by=editor,
                edited_at=timezone.now(),
                **values,
            )
        return "created"
    changed = {field: value for field, value in values.items() if getattr(existing, field) != value}
    if not changed:
        return "unchanged"
    if apply:
        for field, value in changed.items():
            setattr(existing, field, value)
        existing.edited_by = editor
        existing.edited_at = timezone.now()
        existing.save(update_fields=[*changed, "edited_by", "edited_at", "updated_at"])
    return "updated"


# --- capabilities --------------------------------------------------------


def read_project_enrichment(payload: dict[str, Any], *, context: Any = None) -> dict[str, Any]:
    """The enrichment row of a submission's (or a named) repository."""

    del context
    repo, repo_lower, submission_id = _target(payload)
    row = ProjectRepoEnrichment.objects.filter(repo_lower=repo_lower).first()
    return {
        "repo": row.repo if row is not None else repo,
        "submission": submission_id,
        "enrichment": _row_state(row),
        "submissions": _submissions_for(repo_lower),
    }


def set_project_enrichment(payload: dict[str, Any], *, context: Any = None) -> dict[str, Any]:
    """Upsert the description and/or tags of one repository.

    Fields not given keep their value.  ``dry_run`` validates and reports
    what would change without writing.  An equal value writes nothing, so a
    replay is safe.
    """

    body = dict(payload)
    dry_run = bool(body.pop("dry_run", False))
    repo, repo_lower, submission_id, values = _validated(body)
    with transaction.atomic():
        row = ProjectRepoEnrichment.objects.filter(repo_lower=repo_lower).first()
        result = _apply(
            repo,
            repo_lower,
            values,
            editor=_editor(context),
            apply=not dry_run,
            existing=row,
        )
    row = ProjectRepoEnrichment.objects.filter(repo_lower=repo_lower).first()
    return {
        "repo": row.repo if row is not None else repo,
        "submission": submission_id,
        "result": result,
        "dry_run": dry_run,
        "enrichment": _row_state(row),
    }


def note_bulk_writes(*models: Any) -> None:
    """Tell the caches about bulk writes to ``models``: bulk operations send no signal.

    The page cache records each model's family (one bump per family per
    commit, or per ``coalesced_invalidations`` block), and every shared TTL
    cache that reads a model is replaced once when the transaction commits,
    as one ``post_save`` would have done (intake 5dc7f3e2).
    """

    from core.page_cache import note_model_write
    from core.ttl_cache import invalidate_ttl_caches_for_model

    for model in models:
        note_model_write(model)

    def after_commit() -> None:
        for model in models:
            invalidate_ttl_caches_for_model(model)

    transaction.on_commit(after_commit)


def _bulk_submissions(records: list[Any]) -> dict[int, ProjectSubmission]:
    """The submissions the records name by id, read in one statement."""

    ids: set[int] = set()
    for record in records:
        if isinstance(record, dict) and record.get("submission") not in (None, ""):
            try:
                ids.add(int(record["submission"]))
            except (TypeError, ValueError):
                continue
    if not ids:
        return {}
    return {
        submission.pk: submission
        for submission in ProjectSubmission.objects.filter(pk__in=ids).only("pk", "github_link")
    }


def import_project_enrichment(payload: dict[str, Any], *, context: Any = None) -> dict[str, Any]:
    """Validate every record, then upsert them all in one transaction.

    One bad record refuses the whole batch (nothing is written) and the
    report names each failing line.  ``dry_run`` reports the same counts and
    writes nothing.  The statements do not grow with the records (intake
    5dc7f3e2): one read of the named submissions, one of the rows, then one
    insert and one update for all of them, and one project-gallery bump.
    """

    from core.page_cache import coalesced_invalidations

    records = payload.get("records")
    dry_run = payload.get("dry_run", False)
    if set(payload) - {"records", "dry_run"}:
        raise ProjectEnrichmentAdminError(400, "invalid_fields", "Send records and dry_run only.")
    if not isinstance(dry_run, bool):
        raise ProjectEnrichmentAdminError(400, "invalid_dry_run", "dry_run is a boolean.")
    if not isinstance(records, list) or not records:
        raise ProjectEnrichmentAdminError(400, "invalid_records", "records is a non-empty list.")
    if len(records) > IMPORT_MAX_RECORDS:
        raise ProjectEnrichmentAdminError(
            400, "too_many_records", f"Send at most {IMPORT_MAX_RECORDS} records per request."
        )
    submissions = _bulk_submissions(records)
    accepted: dict[str, tuple[str, dict[str, Any]]] = {}
    errors: list[dict[str, Any]] = []
    for index, record in enumerate(records, start=1):
        try:
            repo, repo_lower, _submission_id, values = _validated(record, submissions)
        except ProjectEnrichmentAdminError as error:
            errors.append({"line": index, "code": error.code, "message": str(error)})
            continue
        if repo_lower in accepted:
            errors.append(
                {"line": index, "code": "duplicate_repo", "message": f"{repo} is listed twice."}
            )
            continue
        accepted[repo_lower] = (repo, values)
    counts = {"created": 0, "updated": 0, "unchanged": 0}
    results: list[dict[str, str]] = []
    if not errors:
        editor = _editor(context)
        with coalesced_invalidations(), transaction.atomic():
            existing = {
                row.repo_lower: row
                for row in ProjectRepoEnrichment.objects.filter(repo_lower__in=list(accepted))
            }
            now = timezone.now()
            created: list[ProjectRepoEnrichment] = []
            updated: list[ProjectRepoEnrichment] = []
            fields: set[str] = set()
            for repo_lower, (repo, values) in accepted.items():
                row = existing.get(repo_lower)
                outcome, changed = _stage(values, row, editor, now)
                if outcome == "created":
                    created.append(
                        ProjectRepoEnrichment(
                            repo=repo,
                            repo_lower=repo_lower,
                            edited_by=editor,
                            edited_at=now,
                            updated_at=now,
                            **values,
                        )
                    )
                elif outcome == "updated" and row is not None:
                    fields.update(changed)
                    updated.append(row)
                counts[outcome] += 1
                results.append({"repo": repo, "result": outcome})
            if not dry_run and (created or updated):
                if created:
                    ProjectRepoEnrichment.objects.bulk_create(created)
                if updated:
                    ProjectRepoEnrichment.objects.bulk_update(
                        updated, sorted(fields | {"edited_by", "edited_at", "updated_at"})
                    )
                note_bulk_writes(ProjectRepoEnrichment)
    return {
        "dry_run": dry_run,
        "applied": not dry_run and not errors,
        "total": len(records),
        **counts,
        "errors": errors,
        "results": results,
    }


def _stage(
    values: dict[str, Any], existing: ProjectRepoEnrichment | None, editor: str, now: Any
) -> tuple[str, set[str]]:
    """``_apply``'s outcome for one record and the fields it changes, staged on ``existing``."""

    if existing is None:
        return "created", set(values)
    changed = {field: value for field, value in values.items() if getattr(existing, field) != value}
    if not changed:
        return "unchanged", set()
    for field, value in changed.items():
        setattr(existing, field, value)
    existing.edited_by = editor
    existing.edited_at = now
    existing.updated_at = now
    return "updated", set(changed)


def list_missing_enrichment(payload: dict[str, Any], *, context: Any = None) -> dict[str, Any]:
    """Submissions whose repository has no enrichment row or no description.

    One item per distinct repository (its newest submission), newest first,
    filtered by ``course`` (family slug), ``cohort`` (slug or identifier) and
    ``project`` slug.  A row with a description counts as enriched.
    """

    del context
    try:
        limit = int(payload.get("limit") or 100)
        offset = int(payload.get("offset") or 0)
    except (TypeError, ValueError) as error:
        raise ProjectEnrichmentAdminError(
            400, "invalid_page", "limit and offset are integers."
        ) from error
    if not 1 <= limit <= MISSING_MAX_LIMIT or offset < 0:
        raise ProjectEnrichmentAdminError(
            400, "invalid_page", f"limit is 1-{MISSING_MAX_LIMIT}; offset is 0 or more."
        )
    queryset = ProjectSubmission.objects.select_related("project__course__course")
    if payload.get("course"):
        queryset = queryset.filter(project__course__course__slug=payload["course"])
    if payload.get("cohort"):
        queryset = queryset.filter(
            Q(project__course__slug=payload["cohort"])
            | Q(project__course__identifier=payload["cohort"])
        )
    if payload.get("project"):
        queryset = queryset.filter(project__slug=payload["project"])
    queryset = queryset.only(
        "pk",
        "github_link",
        "submitted_at",
        "project__slug",
        "project__course__slug",
        "project__course__identifier",
        "project__course__course__slug",
    ).order_by("-submitted_at", "-pk")
    newest: dict[str, tuple[str, ProjectSubmission]] = {}
    for submission in queryset.iterator(chunk_size=2000):
        identity = repo_slug(submission.github_link)
        if identity is None or identity[1] in newest:
            continue
        newest[identity[1]] = (identity[0], submission)
    described = {
        repo_lower: summary
        for repo_lower, summary in ProjectRepoEnrichment.objects.filter(
            repo_lower__in=list(newest)
        ).values_list("repo_lower", "card_summary")
    }
    missing = []
    for repo_lower, (repo, submission) in newest.items():
        if repo_lower in described and described[repo_lower]:
            continue
        missing.append(
            {
                "repo": repo,
                "missing": "description" if repo_lower in described else "row",
                "submission": _submission_state(submission),
            }
        )
    return {
        "total": len(missing),
        "limit": limit,
        "offset": offset,
        "items": missing[offset : offset + limit],
    }
