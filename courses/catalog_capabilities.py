"""Management capabilities for a course family's catalogue fields."""

from __future__ import annotations

from core.capabilities import (
    AdapterMetadata,
    Capability,
    ConcurrencyPolicy,
    IdempotencyPolicy,
    ServiceKind,
)
from courses.services.course_catalog_admin import (
    PROJECT_WRITABLE_FIELDS,
    WRITABLE_FIELDS,
    list_course_catalog,
    read_cohort_project,
    read_course_catalog,
    update_cohort_project,
    update_course_catalog,
)
from courses.services.project_repo_status_admin import (
    WRITABLE_FIELDS as REPO_STATUS_WRITABLE_FIELDS,
)
from courses.services.project_repo_status_admin import list_project_repos, update_project_repo

_EMPTY_ENTRY = {
    "course": "",
    "title": "",
    "visible": False,
    "outcome": "",
    "description": "",
    "topic": "",
    "level": "",
    "duration_weeks": None,
    "duration_from_cohort_dates": False,
    "hours_per_week": "",
    "tools": [],
    "project": "",
    "fits": [],
}

COURSE_CATALOG_LIST = Capability(
    key="courses.catalog.list",
    description="List every course family's catalogue fields",
    service_kind=ServiceKind.QUERY,
    service=list_course_catalog,
    django_permission="courses.view_course",
    studio=AdapterMetadata(
        route="studio:course-catalog-list",
        method="GET",
        operation_id="courses.catalog.list.html",
    ),
    admin_api=AdapterMetadata(
        route="/api/v1/admin/course-catalog",
        method="GET",
        operation_id="admin.courses.catalog.list",
        scopes=("courses.catalog.list",),
        result_schema="CourseCatalogListResponse",
        rate_class="read",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.NONE,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="courses.catalog.list",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: {"courses": []},
)

COURSE_CATALOG_READ = Capability(
    key="courses.catalog.read",
    description="Read a course family's catalogue fields",
    service_kind=ServiceKind.QUERY,
    service=read_course_catalog,
    django_permission="courses.view_course",
    studio=AdapterMetadata(
        route="studio:course-catalog",
        method="GET",
        operation_id="courses.catalog.read.html",
    ),
    admin_api=AdapterMetadata(
        route="/api/v1/admin/courses/{slug}/catalog",
        method="GET",
        operation_id="admin.courses.catalog.read",
        scopes=("courses.catalog.read",),
        result_schema="CourseCatalogResponse",
        rate_class="read",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.NONE,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="courses.catalog.read",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: dict(_EMPTY_ENTRY),
)

COURSE_CATALOG_UPDATE = Capability(
    key="courses.catalog.update",
    description="Update a course family's catalogue fields (description, outcome, facts)",
    service_kind=ServiceKind.COMMAND,
    service=update_course_catalog,
    django_permission="courses.change_course",
    studio=AdapterMetadata(
        route="studio:course-catalog-update",
        method="POST",
        operation_id="courses.catalog.update.html",
        writable_fields=WRITABLE_FIELDS,
    ),
    admin_api=AdapterMetadata(
        route="/api/v1/admin/courses/{slug}/catalog",
        method="PATCH",
        operation_id="admin.courses.catalog.update",
        scopes=("courses.catalog.update",),
        request_schema="CourseCatalogUpdateRequest",
        result_schema="CourseCatalogResponse",
        writable_fields=WRITABLE_FIELDS,
        rate_class="write",
        rate_cost=2,
    ),
    idempotency=IdempotencyPolicy.OPTIONAL,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="courses.catalog.updated",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: {**_EMPTY_ENTRY, "changed": []},
)

_EMPTY_PROJECT = {
    "course": "",
    "cohort": "",
    "project": "",
    "title": "",
    "instructions_url": "",
    "description": "",
}
_PROJECT_ROUTE = "/api/v1/admin/courses/{slug}/cohorts/{cohort}/projects/{project}"

COHORT_PROJECT_READ = Capability(
    key="courses.project.read",
    description="Read a cohort project's instructions link and summary",
    service_kind=ServiceKind.QUERY,
    service=read_cohort_project,
    django_permission="courses.view_project",
    studio=AdapterMetadata(
        route="studio:cohort-project",
        method="GET",
        operation_id="courses.project.read.html",
    ),
    admin_api=AdapterMetadata(
        route=_PROJECT_ROUTE,
        method="GET",
        operation_id="admin.courses.project.read",
        scopes=("courses.project.read",),
        result_schema="CohortProjectResponse",
        rate_class="read",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.NONE,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="courses.project.read",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: dict(_EMPTY_PROJECT),
)

COHORT_PROJECT_UPDATE = Capability(
    key="courses.project.update",
    description="Update a cohort project's instructions link and summary",
    service_kind=ServiceKind.COMMAND,
    service=update_cohort_project,
    django_permission="courses.change_project",
    studio=AdapterMetadata(
        route="studio:cohort-project-update",
        method="POST",
        operation_id="courses.project.update.html",
        writable_fields=PROJECT_WRITABLE_FIELDS,
    ),
    admin_api=AdapterMetadata(
        route=_PROJECT_ROUTE,
        method="PATCH",
        operation_id="admin.courses.project.update",
        scopes=("courses.project.update",),
        request_schema="CohortProjectUpdateRequest",
        result_schema="CohortProjectResponse",
        writable_fields=PROJECT_WRITABLE_FIELDS,
        rate_class="write",
        rate_cost=2,
    ),
    idempotency=IdempotencyPolicy.OPTIONAL,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="courses.project.updated",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: {**_EMPTY_PROJECT, "changed": []},
)

COURSE_CATALOG_CAPABILITIES = (
    COURSE_CATALOG_LIST,
    COURSE_CATALOG_READ,
    COURSE_CATALOG_UPDATE,
    COHORT_PROJECT_READ,
    COHORT_PROJECT_UPDATE,
)


_REPO_STATUS_COLLECTION = "/api/v1/admin/project-repos"
_REPO_STATUS_DETAIL = f"{_REPO_STATUS_COLLECTION}/{{submission_id}}"
PROJECT_REPO_SCOPES = ("courses.project_repos.list", "courses.project_repos.update")

PROJECT_REPOS_LIST = Capability(
    key="courses.project_repos.list",
    description="List project submissions' repository availability (available, not_found, ...)",
    service_kind=ServiceKind.QUERY,
    service=list_project_repos,
    django_permission="courses.view_projectsubmission",
    studio=AdapterMetadata(
        route="studio:project-repos-list",
        method="GET",
        operation_id="courses.project_repos.list.html",
        test_only=True,
    ),
    admin_api=AdapterMetadata(
        route=_REPO_STATUS_COLLECTION,
        method="GET",
        operation_id="admin.courses.project_repos.list",
        scopes=("courses.project_repos.list",),
        result_schema="ProjectRepoListResponse",
        rate_class="read",
        rate_cost=1,
    ),
    idempotency=IdempotencyPolicy.NONE,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="courses.project_repos.list",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: {"counts": {}, "submissions": []},
)

PROJECT_REPOS_UPDATE = Capability(
    key="courses.project_repos.update",
    description="Set a project repository's availability by hand (all its submissions)",
    service_kind=ServiceKind.COMMAND,
    service=update_project_repo,
    django_permission="courses.change_projectsubmission",
    studio=AdapterMetadata(
        route="studio:project-repos-update",
        method="PATCH",
        operation_id="courses.project_repos.update.html",
        writable_fields=REPO_STATUS_WRITABLE_FIELDS,
        test_only=True,
    ),
    admin_api=AdapterMetadata(
        route=_REPO_STATUS_DETAIL,
        method="PATCH",
        operation_id="admin.courses.project_repos.update",
        scopes=("courses.project_repos.update",),
        request_schema="ProjectRepoUpdateRequest",
        result_schema="ProjectRepoResponse",
        writable_fields=REPO_STATUS_WRITABLE_FIELDS,
        rate_class="write",
        rate_cost=2,
    ),
    idempotency=IdempotencyPolicy.OPTIONAL,
    concurrency=ConcurrencyPolicy.NONE,
    audit_action="courses.project_repos.updated",
    redacted_fields=("authorization", "cookie"),
    test_factory=lambda: {
        "id": 0,
        "course": "",
        "cohort": "",
        "project": "",
        "repo": "",
        "github_link": "",
        "repo_status": "unknown",
        "repo_status_checked_at": None,
        "repo_status_failed_at": None,
        "updated_submission_ids": [],
    },
)

PROJECT_REPO_CAPABILITIES = (PROJECT_REPOS_LIST, PROJECT_REPOS_UPDATE)
