from .primitives import (
    JSON,
    OperationData,
    content_response,
    operation,
    request_body,
    response,
    schema_request_body,
    schema_response,
)

API_HEALTH_SUCCESS_RESPONSE = schema_response("Service status", "Health")
COURSE_NOT_FOUND_RESPONSE = schema_response("Course not found", "Error")
COURSE_OR_HOMEWORK_NOT_FOUND_RESPONSE = schema_response(
    "Course or homework not found",
    "Error",
)
COURSE_OR_PROJECT_NOT_FOUND_RESPONSE = schema_response(
    "Course or project not found",
    "Error",
)
INVALID_REQUEST_RESPONSE = schema_response("Invalid request", "Error")
INVALID_EVENT_PAYLOAD_RESPONSE = schema_response(
    "Invalid event payload",
    "Error",
)
INVALID_WEBHOOK_TOKEN_RESPONSE = schema_response(
    "Invalid webhook token",
    "Error",
)
WEBHOOK_NOT_CONFIGURED_RESPONSE = schema_response(
    "Webhook not configured",
    "Error",
)

API_HEALTH_RESPONSES = {"200": API_HEALTH_SUCCESS_RESPONSE}
API_HEALTH_DATA = OperationData(
    "api_health",
    ["System"],
    "Health check",
    API_HEALTH_RESPONSES,
    requires_auth=False,
)
API_HEALTH_OPERATION = operation(API_HEALTH_DATA)

COURSE_CRITERIA_CONTENT = {"text/yaml": {"schema": {"type": "string"}}}
COURSE_CRITERIA_SUCCESS_RESPONSE = content_response(
    "Course criteria YAML",
    COURSE_CRITERIA_CONTENT,
)
COURSE_CRITERIA_RESPONSES = {
    "200": COURSE_CRITERIA_SUCCESS_RESPONSE,
    "404": COURSE_NOT_FOUND_RESPONSE,
}
COURSE_CRITERIA_DATA = OperationData(
    "api_course_criteria_yaml",
    ["Course Data"],
    "Get course criteria YAML",
    COURSE_CRITERIA_RESPONSES,
    requires_auth=False,
)
COURSE_CRITERIA_OPERATION = operation(COURSE_CRITERIA_DATA)

COURSE_LEADERBOARD_CONTENT = {"text/plain": {"schema": {"type": "string"}}}
COURSE_LEADERBOARD_SUCCESS_RESPONSE = content_response(
    "Leaderboard YAML",
    COURSE_LEADERBOARD_CONTENT,
)
COURSE_LEADERBOARD_RESPONSES = {
    "200": COURSE_LEADERBOARD_SUCCESS_RESPONSE,
    "404": COURSE_NOT_FOUND_RESPONSE,
}
COURSE_LEADERBOARD_DATA = OperationData(
    "api_course_leaderboard",
    ["Course Data"],
    "Get leaderboard YAML",
    COURSE_LEADERBOARD_RESPONSES,
    requires_auth=False,
)
COURSE_LEADERBOARD_OPERATION = operation(COURSE_LEADERBOARD_DATA)

HOMEWORK_SUBMISSIONS_EXPORT_SUCCESS_RESPONSE = response(
    "Homework submissions export",
    JSON,
)
HOMEWORK_SUBMISSIONS_EXPORT_RESPONSES = {
    "200": HOMEWORK_SUBMISSIONS_EXPORT_SUCCESS_RESPONSE,
    "404": COURSE_OR_HOMEWORK_NOT_FOUND_RESPONSE,
}
HOMEWORK_SUBMISSIONS_EXPORT_DATA = OperationData(
    "api_homework_submissions_export",
    ["Course Data"],
    "Export homework submissions",
    HOMEWORK_SUBMISSIONS_EXPORT_RESPONSES,
    description=(
        "Requires a course-operations staff credential. Pass `?view=summary` "
        "to return homework_state and submissions containing only student_id, "
        "submitted_at and the stored score fields. Pass `view=consent-split&campaign=<slug>` "
        "for distinct submitters grouped by recorded consent, with counts and student IDs. "
        "Add `counts_only=true` to omit the IDs."
    ),
)
HOMEWORK_SUBMISSIONS_EXPORT_OPERATION = operation(HOMEWORK_SUBMISSIONS_EXPORT_DATA)

PROJECT_SUBMISSIONS_EXPORT_SUCCESS_RESPONSE = response(
    "Project submissions export",
    JSON,
)
PROJECT_SUBMISSIONS_EXPORT_RESPONSES = {
    "200": PROJECT_SUBMISSIONS_EXPORT_SUCCESS_RESPONSE,
    "404": COURSE_OR_PROJECT_NOT_FOUND_RESPONSE,
}
PROJECT_SUBMISSIONS_EXPORT_DATA = OperationData(
    "api_project_submissions_export",
    ["Course Data"],
    "Export project submissions",
    PROJECT_SUBMISSIONS_EXPORT_RESPONSES,
)
PROJECT_SUBMISSIONS_EXPORT_OPERATION = operation(PROJECT_SUBMISSIONS_EXPORT_DATA)

COURSE_GRADUATES_SUCCESS_RESPONSE = schema_response(
    "Course graduates",
    "Graduates",
)
COURSE_GRADUATES_RESPONSES = {
    "200": COURSE_GRADUATES_SUCCESS_RESPONSE,
    "404": COURSE_NOT_FOUND_RESPONSE,
}
COURSE_GRADUATES_DATA = OperationData(
    "api_course_graduates",
    ["Course Data"],
    "Get course graduates",
    COURSE_GRADUATES_RESPONSES,
)
COURSE_GRADUATES_OPERATION = operation(COURSE_GRADUATES_DATA)

COURSE_CERTIFICATES_SUCCESS_RESPONSE = schema_response(
    "Certificate update result",
    "CertificateUpdateResponse",
)
COURSE_CERTIFICATES_RESPONSES = {
    "200": COURSE_CERTIFICATES_SUCCESS_RESPONSE,
    "400": INVALID_REQUEST_RESPONSE,
    "404": COURSE_NOT_FOUND_RESPONSE,
}
COURSE_CERTIFICATES_BODY = schema_request_body("CertificateUpdateRequest")
COURSE_CERTIFICATES_DESCRIPTION = (
    "Updates many enrollment certificate URLs in one request. "
    "The response includes per-entry errors for missing users, "
    "unenrolled users, and invalid entries."
)
COURSE_CERTIFICATES_DATA = OperationData(
    "api_course_certificates",
    ["Course Data"],
    "Bulk update enrollment certificate URLs",
    COURSE_CERTIFICATES_RESPONSES,
    body=COURSE_CERTIFICATES_BODY,
    description=COURSE_CERTIFICATES_DESCRIPTION,
)
COURSE_CERTIFICATES_OPERATION = operation(COURSE_CERTIFICATES_DATA)

GITHUB_COURSE_REPOSITORY_WEBHOOK_RESPONSES = {
    "202": response("Course repository push accepted", JSON),
    "400": INVALID_EVENT_PAYLOAD_RESPONSE,
    "401": INVALID_WEBHOOK_TOKEN_RESPONSE,
    "404": COURSE_NOT_FOUND_RESPONSE,
    "409": response("Webhook delivery conflicts with an existing delivery", JSON),
    "503": WEBHOOK_NOT_CONFIGURED_RESPONSE,
}
GITHUB_COURSE_REPOSITORY_WEBHOOK_DATA = OperationData(
    "api_github_course_repository_webhook",
    ["Course Repository"],
    "Receive a GitHub course repository push",
    GITHUB_COURSE_REPOSITORY_WEBHOOK_RESPONSES,
    body=request_body(JSON),
    requires_auth=False,
    description=(
        "Accepts a signed GitHub push event for a registered course repository "
        "and schedules the corresponding content synchronization job."
    ),
)
GITHUB_COURSE_REPOSITORY_WEBHOOK_OPERATION = operation(GITHUB_COURSE_REPOSITORY_WEBHOOK_DATA)

ACCOUNTS_RESET_TEST_USER_RESPONSES = {
    "200": response("Reset summary: deleted records per model, or not_found", JSON),
    "400": INVALID_REQUEST_RESPONSE,
    "403": schema_response(
        "Staff token required, or the account is not allowlisted or is protected",
        "Error",
    ),
}
ACCOUNTS_RESET_TEST_USER_DATA = OperationData(
    "api_accounts_reset_test_user",
    ["Accounts"],
    "Reset an allowlisted test account",
    ACCOUNTS_RESET_TEST_USER_RESPONSES,
    body=request_body(JSON),
    description=(
        "Staff only (`dtc accounts reset-test-user`). Deletes one allowlisted "
        "test account and its related auth and test records so the same address "
        'can sign up again. Body: {"email": "..."}. Refuses an address outside '
        "the reset allowlist, staff and superuser accounts, and accounts linked "
        "to an API principal. Idempotent: a second call reports not_found."
    ),
)
ACCOUNTS_RESET_TEST_USER_OPERATION = operation(ACCOUNTS_RESET_TEST_USER_DATA)

PROJECT_SUBMISSION_LINK_RESPONSES = {
    "200": response("Submission link before and after", JSON),
    "400": INVALID_REQUEST_RESPONSE,
    "404": schema_response("Submission not found", "Error"),
}
PROJECT_SUBMISSION_LINK_DATA = OperationData(
    "api_project_submission_link",
    ["Course Data"],
    "Set a project submission's repository link",
    PROJECT_SUBMISSION_LINK_RESPONSES,
    body=request_body(JSON),
    description=(
        "Staff only. Replaces one submission's github_link with the URL the "
        "learner actually submitted, e.g. the project folder inside a notes "
        'repository. Body: {"github_link": "https://github.com/..."}.'
    ),
)
PROJECT_SUBMISSION_LINK_OPERATION = operation(PROJECT_SUBMISSION_LINK_DATA)

PROJECT_GALLERY_TITLES_RESPONSES = {
    "200": response("Created, updated and unchanged rows", JSON),
    "400": INVALID_REQUEST_RESPONSE,
}
PROJECT_GALLERY_TITLES_DATA = OperationData(
    "api_project_gallery_titles",
    ["Course Data"],
    "Create or update project gallery title rows",
    PROJECT_GALLERY_TITLES_RESPONSES,
    body=request_body(JSON),
    description=(
        "Staff only. Rows keyed owner/name or owner/name/<path> (a project "
        "folder inside a repository) with title, title_source, is_coursework "
        'and confidence. Body: {"rows": [...], "dry_run": false}.'
    ),
)
PROJECT_GALLERY_TITLES_OPERATION = operation(PROJECT_GALLERY_TITLES_DATA)

PROJECT_SUBMISSION_STATUS_RESPONSES = {
    "200": response("Submission pass/fail status and scores before and after", JSON),
    "400": INVALID_REQUEST_RESPONSE,
    "404": schema_response("Submission not found", "Error"),
}
PROJECT_SUBMISSION_STATUS_DATA = OperationData(
    "api_project_submission_status",
    ["Course Data"],
    "Set a project submission's pass/fail status and optional scores",
    PROJECT_SUBMISSION_STATUS_RESPONSES,
    body=request_body(JSON),
    description=(
        "Staff only. Updates passed and optional project_score/total_score on "
        "one submission without modifying any enrollment certificate. "
        'Body: {"passed": false, "project_score": 0, "total_score": 0}.'
    ),
)
PROJECT_SUBMISSION_STATUS_OPERATION = operation(PROJECT_SUBMISSION_STATUS_DATA)

PROJECT_GALLERY_EMPTY_AUDIT_RESPONSES = {
    "200": response("Passed submissions whose enrichment looks empty or low-confidence", JSON),
}
PROJECT_GALLERY_EMPTY_AUDIT_DATA = OperationData(
    "api_project_gallery_empty_audit",
    ["Course Data"],
    "List passed project submissions whose enrichment looks empty or low-confidence",
    PROJECT_GALLERY_EMPTY_AUDIT_RESPONSES,
    description=(
        "Staff only. Lists passed submissions whose repository enrichment is "
        "missing, low/baseline confidence, blank, or describes an empty repo."
    ),
)
PROJECT_GALLERY_EMPTY_AUDIT_OPERATION = operation(PROJECT_GALLERY_EMPTY_AUDIT_DATA)

DATA_PATHS_BY_URL_NAME = {
    "api_health": {
        "get": API_HEALTH_OPERATION,
    },
    "api_course_criteria_yaml": {
        "get": COURSE_CRITERIA_OPERATION,
    },
    "api_course_leaderboard": {
        "get": COURSE_LEADERBOARD_OPERATION,
    },
    "api_homework_submissions_export": {
        "get": HOMEWORK_SUBMISSIONS_EXPORT_OPERATION,
    },
    "api_project_submissions_export": {
        "get": PROJECT_SUBMISSIONS_EXPORT_OPERATION,
    },
    "api_project_submission_link": {
        "patch": PROJECT_SUBMISSION_LINK_OPERATION,
    },
    "api_project_submission_status": {
        "patch": PROJECT_SUBMISSION_STATUS_OPERATION,
    },
    "api_project_gallery_titles": {
        "post": PROJECT_GALLERY_TITLES_OPERATION,
    },
    "api_project_gallery_empty_audit": {
        "get": PROJECT_GALLERY_EMPTY_AUDIT_OPERATION,
    },
    "api_course_graduates": {
        "get": COURSE_GRADUATES_OPERATION,
    },
    "api_course_certificates": {
        "post": COURSE_CERTIFICATES_OPERATION,
    },
    "api_github_course_repository_webhook": {
        "post": GITHUB_COURSE_REPOSITORY_WEBHOOK_OPERATION,
    },
    "api_accounts_reset_test_user": {
        "post": ACCOUNTS_RESET_TEST_USER_OPERATION,
    },
}
