"""Staff read/override of project repository availability (``dtc courses repos``)."""

from __future__ import annotations

from collections import Counter
from typing import Any

from django.utils import timezone

from courses.models.project import ProjectSubmission, RepoStatus
from courses.services.repo_availability import repo_slug

WRITABLE_FIELDS = ("repo_status",)
STATUSES = tuple(str(status) for status in RepoStatus)


class ProjectRepoStatusError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def _serialize(row: ProjectSubmission) -> dict[str, Any]:
    cohort = row.project.course
    return {
        "id": row.pk,
        "course": cohort.course.slug,
        "cohort": cohort.identifier,
        "project": row.project.slug,
        "repo": repo_slug(row.github_link),
        "github_link": row.github_link,
        "repo_status": row.repo_status,
        "repo_status_checked_at": _iso(row.repo_status_checked_at),
        "repo_status_failed_at": _iso(row.repo_status_failed_at),
    }


def _rows():
    return ProjectSubmission.objects.select_related("project__course__course").only(
        "id",
        "github_link",
        "repo_status",
        "repo_status_checked_at",
        "repo_status_failed_at",
        "project__slug",
        "project__course__identifier",
        "project__course__course__slug",
    )


def list_project_repos(
    payload: dict[str, Any], *, status: str = "", course: str = "", context=None
) -> dict[str, Any]:
    """Every submission's repository status, optionally filtered."""

    del payload, context
    rows = _rows()
    if status:
        if status not in STATUSES:
            raise ProjectRepoStatusError(
                400, "invalid_status", f"status must be one of {', '.join(STATUSES)}."
            )
        rows = rows.filter(repo_status=status)
    if course:
        rows = rows.filter(project__course__course__slug=course)
    counts = Counter(ProjectSubmission.objects.values_list("repo_status", flat=True))
    return {
        "counts": {name: counts.get(name, 0) for name in STATUSES},
        "submissions": [
            _serialize(row)
            for row in rows.order_by(
                "project__course__course__slug", "project__course__identifier", "id"
            )
        ],
    }


def update_project_repo(
    payload: dict[str, Any], *, submission_id: int, context=None
) -> dict[str, Any]:
    """Set a repository's status by hand, on every submission of that repository."""

    del context
    unknown = sorted(set(payload) - set(WRITABLE_FIELDS))
    if unknown:
        raise ProjectRepoStatusError(400, "unknown_field", f"Unknown fields: {unknown}.")
    status = payload.get("repo_status")
    if status not in STATUSES:
        raise ProjectRepoStatusError(
            400, "invalid_status", f"repo_status must be one of {', '.join(STATUSES)}."
        )
    row = _rows().filter(pk=submission_id).first()
    if row is None:
        raise ProjectRepoStatusError(404, "not_found", "No such project submission.")
    slug = repo_slug(row.github_link).lower()
    same_repo = [
        other.pk
        for other in ProjectSubmission.objects.filter(
            github_link__icontains=f"github.com/{slug}"
        ).only("id", "github_link")
        if slug and repo_slug(other.github_link).lower() == slug
    ] or [row.pk]
    now = timezone.now()
    ProjectSubmission.objects.filter(pk__in=same_repo).update(
        repo_status=status, repo_status_checked_at=now, repo_status_failed_at=None
    )
    row.refresh_from_db()
    result = _serialize(row)
    result["updated_submission_ids"] = sorted(same_repo)
    return result
