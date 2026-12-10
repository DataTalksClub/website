"""Staff API for correcting what the project gallery shows for a submission.

* ``PATCH /api/courses/<cohort>/projects/by-slug/<project>/submissions/<id>/``
  replaces one submission's ``github_link`` with the URL the learner
  actually submitted (for example the project folder inside a notes
  repository).
* ``POST /api/project-gallery/titles/`` creates or updates the enrichment
  rows that name projects, keyed ``owner/name`` or ``owner/name/<path>``.

Both need a course-operations staff token (``compatibility.course_operations``)
and back ``dtc courses submission-link`` / ``dtc courses gallery-titles``.
"""

from __future__ import annotations

from django.http import HttpRequest, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from accounts.auth import token_required
from api.safety import error_response, require_staff_token
from api.utils import parse_json_body, require_methods
from courses.services.project_gallery_links import (
    ProjectLinkError,
    audit_empty_passed_submissions,
    set_submission_link,
    set_submission_status,
    upsert_project_titles,
)


def _object_body(request: HttpRequest) -> tuple[dict[str, object] | None, JsonResponse | None]:
    data, error = parse_json_body(request)
    if error is not None:
        return None, error
    if not isinstance(data, dict):
        return None, error_response("Expected a JSON object", "invalid_request")
    return data, None


def _refusal(error: ProjectLinkError) -> JsonResponse:
    return error_response(str(error), error.code, status=error.status)


@csrf_exempt
@token_required
@require_methods("PATCH")
def project_submission_link_view(
    request: HttpRequest, course_slug: str, project_slug: str, submission_id: int
) -> JsonResponse:
    """Set one project submission's ``github_link``."""

    staff_error = require_staff_token(request)
    if staff_error is not None:
        return staff_error
    data, error = _object_body(request)
    if error is not None or data is None:
        return error or error_response("Expected a JSON object", "invalid_request")
    if set(data) != {"github_link"}:
        return error_response('Body must be {"github_link": ...}', "invalid_request")
    try:
        result = set_submission_link(
            cohort_slug=course_slug,
            project_slug=project_slug,
            submission_id=submission_id,
            github_link=data["github_link"],
        )
    except ProjectLinkError as refused:
        return _refusal(refused)
    return JsonResponse(result, status=200)


@csrf_exempt
@token_required
@require_methods("POST")
def project_gallery_titles_view(request: HttpRequest) -> JsonResponse:
    """Create or update project title rows; ``dry_run`` reports without writing."""

    staff_error = require_staff_token(request)
    if staff_error is not None:
        return staff_error
    data, error = _object_body(request)
    if error is not None or data is None:
        return error or error_response("Expected a JSON object", "invalid_request")
    dry_run = data.get("dry_run", False)
    if not isinstance(dry_run, bool) or set(data) - {"rows", "dry_run"}:
        return error_response('Body must be {"rows": [...], "dry_run": bool}', "invalid_request")
    try:
        result = upsert_project_titles(data.get("rows"), dry_run=dry_run)
    except ProjectLinkError as refused:
        return _refusal(refused)
    return JsonResponse(result, status=200)


@csrf_exempt
@token_required
@require_methods("PATCH")
def project_submission_status_view(
    request: HttpRequest, course_slug: str, project_slug: str, submission_id: int
) -> JsonResponse:
    """Set one project submission's pass/fail status and optional scores."""

    staff_error = require_staff_token(request)
    if staff_error is not None:
        return staff_error
    data, error = _object_body(request)
    if error is not None or data is None:
        return error or error_response("Expected a JSON object", "invalid_request")
    allowed = {"passed", "project_score", "total_score"}
    if "passed" not in data or set(data) - allowed:
        return error_response(
            'Body must contain "passed" and optional "project_score", "total_score"',
            "invalid_request",
        )
    try:
        result = set_submission_status(
            cohort_slug=course_slug,
            project_slug=project_slug,
            submission_id=submission_id,
            passed=data["passed"],
            project_score=data.get("project_score"),
            total_score=data.get("total_score"),
        )
    except ProjectLinkError as refused:
        return _refusal(refused)
    return JsonResponse(result, status=200)


@csrf_exempt
@token_required
@require_methods("GET")
def project_gallery_empty_audit_view(request: HttpRequest) -> JsonResponse:
    """List passed submissions whose enrichment is missing, low-confidence, or looks empty."""

    staff_error = require_staff_token(request)
    if staff_error is not None:
        return staff_error
    raw_flag = (request.GET.get("include_unavailable") or "").strip().lower()
    include_unavailable = raw_flag in {"1", "true", "yes"}
    result = audit_empty_passed_submissions(include_unavailable=include_unavailable)
    return JsonResponse(result, status=200)
