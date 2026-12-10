from course_management.package_mail_preview import (
    OPERATOR_TEST_RECIPIENTS,
    SUPPORTED_COHORT_MAIL_PURPOSES,
)

from .primitives import (
    OperationData,
    operation,
    ref,
    request_body,
    response,
)

ERROR_REF = ref("Error")
PREVIEW_REQUEST_REF = ref("CoursePackageMailPreviewRequest")
PREVIEW_RESPONSE_REF = ref("CoursePackageMailPreviewResponse")
TEST_SEND_REQUEST_REF = ref("CoursePackageMailTestSendRequest")
TEST_SEND_RESPONSE_REF = ref("CoursePackageMailTestSendResponse")

PACKAGE_MAIL_SCHEMAS = {
    "CoursePackageMailPreviewRequest": {
        "type": "object",
        "properties": {
            "purpose": {
                "type": "string",
                "enum": list(SUPPORTED_COHORT_MAIL_PURPOSES),
            },
            "recipient_name": {"type": "string"},
        },
    },
    "CoursePackageMailPreviewResponse": {
        "type": "object",
        "required": [
            "cohort_slug",
            "campaign_slug",
            "purpose",
            "template_key",
            "subject",
            "plain_text",
            "html",
            "context",
        ],
        "properties": {
            "cohort_slug": {"type": "string"},
            "campaign_slug": {"type": ["string", "null"]},
            "purpose": {"type": "string"},
            "template_key": {"type": "string"},
            "subject": {"type": "string"},
            "plain_text": {"type": "string"},
            "html": {"type": "string"},
            "context": {"type": "object"},
        },
    },
    "CoursePackageMailTestSendRequest": {
        "type": "object",
        "required": ["recipient", "confirm"],
        "properties": {
            "purpose": {
                "type": "string",
                "enum": list(SUPPORTED_COHORT_MAIL_PURPOSES),
            },
            "recipient": {
                "type": "string",
                "format": "email",
                "enum": list(OPERATOR_TEST_RECIPIENTS),
            },
            "confirm": {"type": "boolean"},
            "recipient_name": {"type": "string"},
        },
    },
    "CoursePackageMailTestSendResponse": {
        "type": "object",
        "required": [
            "cohort_slug",
            "campaign_slug",
            "purpose",
            "template_key",
            "recipient",
            "delivery_id",
            "state",
            "idempotency_key",
            "subject",
            "plain_text",
            "context",
        ],
        "properties": {
            "cohort_slug": {"type": "string"},
            "campaign_slug": {"type": ["string", "null"]},
            "purpose": {"type": "string"},
            "template_key": {"type": "string"},
            "recipient": {"type": "string"},
            "delivery_id": {"type": "string"},
            "state": {"type": "string"},
            "idempotency_key": {"type": "string"},
            "subject": {"type": "string"},
            "plain_text": {"type": "string"},
            "context": {"type": "object"},
        },
    },
}

PREVIEW_OPERATION = operation(
    OperationData(
        "api_course_package_mail_preview",
        ["Courses"],
        "Preview a cohort package-mail template without sending",
        {
            "200": response("Rendered email preview", PREVIEW_RESPONSE_REF),
            "400": response("Invalid request", ERROR_REF),
            "404": response("Course not found", ERROR_REF),
        },
        body=request_body(PREVIEW_REQUEST_REF),
    )
)

TEST_SEND_OPERATION = operation(
    OperationData(
        "api_course_package_mail_test_send",
        ["Courses"],
        "Send one audited operator test email for a cohort",
        {
            "202": response("Test email queued", TEST_SEND_RESPONSE_REF),
            "400": response("Invalid request", ERROR_REF),
            "404": response("Course not found", ERROR_REF),
            "409": response("Idempotency conflict", ERROR_REF),
        },
        body=request_body(TEST_SEND_REQUEST_REF),
    )
)

PACKAGE_MAIL_PATHS_BY_URL_NAME = {
    "api_course_package_mail_preview": {
        "post": PREVIEW_OPERATION,
    },
    "api_course_package_mail_test_send": {
        "post": TEST_SEND_OPERATION,
    },
}
