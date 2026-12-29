"""One management contract for staff HTML and scoped bearer API adapters."""

from core.capabilities import (
    AdapterMetadata,
    Capability,
    ConcurrencyPolicy,
    IdempotencyPolicy,
    ServiceKind,
    staff_or_active_principal,
)

from . import branch_management
from . import management_services as services


def _factory():
    return {"contract": "slack.v1"}


def _capability(
    key,
    description,
    service,
    studio,
    api,
    schema,
    *,
    command=False,
    request_schema=None,
    fields=(),
    ban=False,
    permission=None,
):
    method = "POST" if command else "GET"
    filters = (
        ("state",)
        if key == "slack.applications.list"
        else ("classification",)
        if key == "slack.joins.report"
        else ()
    )
    return Capability(
        key=key,
        description=description,
        service_kind=ServiceKind.COMMAND if command else ServiceKind.QUERY,
        service=service,
        django_permission=permission
        or f"slack_access.{'ban_members' if ban else 'review_applications'}",
        studio=AdapterMetadata(
            route=studio or f"/studio/_fixtures/{key}",
            method=method,
            operation_id=f"{key}.html",
            writable_fields=fields,
            test_only=studio is None,
        ),
        admin_api=AdapterMetadata(
            route=f"/api/v1/admin/slack/{api}",
            method=method,
            operation_id=key,
            scopes=(key,),
            request_schema=request_schema,
            result_schema=schema,
            writable_fields=fields,
            filter_fields=filters,
            paginated=bool(filters),
            rate_class="write" if command else "read",
            rate_cost=5 if command else 1,
        ),
        idempotency=IdempotencyPolicy.REQUIRED if command else IdempotencyPolicy.NONE,
        # Commands compare expected domain state/count under the graph lock. There is
        # no independent mutable resource revision or If-Match projection to declare.
        concurrency=ConcurrencyPolicy.NONE,
        audit_action=key,
        redacted_fields=(
            "authorization",
            "cookie",
            "email",
            "bio",
            "token",
            "redirect_digest",
            "vouch_key",
            "scope_token",
            "invite_url",
            "dtc_display_name",
            "profile_url",
            "post_url",
        ),
        test_factory=_factory,
        function_policy=staff_or_active_principal,
        field_policy=(lambda actor, field: field in fields) if command else None,
    )


APPLICATION_LIST = _capability(
    "slack.applications.list",
    "Review bounded Slack applications and their questionnaire",
    services.list_applications,
    "studio:slack-review",
    "applications",
    "SlackApplications",
)
APPLICATION_REVIEW = _capability(
    "slack.applications.review",
    "Approve or decline one pending Slack application",
    services.review_application,
    "studio:slack-review-action",
    "applications/{application_id}/review",
    "SlackReviewResult",
    command=True,
    request_schema="SlackReviewRequest",
    fields=("action", "expected_state"),
)
LINKEDIN_REVIEW = _capability(
    "slack.applications.linkedin_review",
    "Verify or mark mismatched one application's LinkedIn ownership evidence",
    services.review_linkedin_evidence,
    "studio:slack-linkedin-review",
    "applications/{application_id}/linkedin-review",
    "SlackLinkedInReviewResult",
    command=True,
    request_schema="SlackLinkedInReviewRequest",
    fields=("outcome", "issue", "checklist", "expected_status"),
)
APPLICATION_APPROVE_BATCH = _capability(
    "slack.applications.approve_batch",
    "Approve up to 100 pending Slack applications",
    services.approve_batch,
    None,
    "applications/approve-batch",
    "SlackApproveBatchResult",
    command=True,
    request_schema="SlackApproveBatchRequest",
    fields=("application_ids",),
)
LINKEDIN_VERIFY_BATCH = _capability(
    "slack.applications.linkedin_verify_batch",
    "Verify LinkedIn ownership evidence for up to 100 Slack applications",
    services.linkedin_verify_batch,
    None,
    "applications/linkedin-verify-batch",
    "SlackLinkedInVerifyBatchResult",
    command=True,
    request_schema="SlackLinkedInVerifyBatchRequest",
    fields=("application_ids", "checklist"),
)
BRANCH_PREVIEW = _capability(
    "slack.branches.preview",
    "Preview the invitation branch of a confirmed Slack incident",
    branch_management.branch_preview,
    "studio:slack-moderation",
    "branches/{slack_user_id}/",
    "SlackBranchPreview",
    ban=True,
)
BRANCH_SUSPEND = _capability(
    "slack.branches.suspend",
    "Confirm website suspension of exactly the previewed invitation branch",
    branch_management.branch_suspend,
    "studio:slack-moderation-action",
    "branches/{slack_user_id}/suspend",
    "SlackBranchSuspendResult",
    command=True,
    request_schema="SlackBranchSuspendRequest",
    fields=("confirmed", "expected_count", "scope_token", "moderator_ref"),
    ban=True,
)
SLACK_STATUS = _capability(
    "slack.members.slack_status",
    "Record the confirmed Slack account outcome for one member",
    branch_management.record_slack_status,
    "studio:slack-member-status",
    "members/{slack_user_id}/slack-status",
    "SlackStatusResult",
    command=True,
    request_schema="SlackStatusRequest",
    fields=("slack_state", "moderator_ref"),
    ban=True,
)
JOIN_REPORT = _capability(
    "slack.joins.report",
    "Inspect Slack joins outside or unresolved by website approval",
    services.join_report,
    "studio:slack-report",
    "joins",
    "SlackJoinReport",
)
DESTINATION_STATUS = _capability(
    "slack.destination.status",
    "See whether the protected upstream Slack invite is configured, never its value",
    services.destination_status,
    "studio:slack-destination",
    "destination",
    "SlackDestinationStatus",
    permission="slack_access.manage_invite_destination",
)
DESTINATION_ROTATE = _capability(
    "slack.destination.rotate",
    "Set or rotate the protected upstream Slack invite (write-only, encrypted)",
    services.rotate_destination,
    "studio:slack-destination-rotate",
    "destination",
    "SlackDestinationRotateResult",
    command=True,
    request_schema="SlackDestinationRequest",
    fields=("invite_url",),
    permission="slack_access.manage_invite_destination",
)
SLACK_CAPABILITIES = (
    APPLICATION_LIST,
    APPLICATION_REVIEW,
    LINKEDIN_REVIEW,
    APPLICATION_APPROVE_BATCH,
    LINKEDIN_VERIFY_BATCH,
    BRANCH_PREVIEW,
    BRANCH_SUSPEND,
    SLACK_STATUS,
    JOIN_REPORT,
    DESTINATION_STATUS,
    DESTINATION_ROTATE,
)
