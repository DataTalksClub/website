"""Authorize shared device login and mint registry-scoped management credentials."""

from __future__ import annotations

from datetime import timedelta

from allauth.account.models import EmailAddress
from community_base.kernel.redaction import is_sensitive_text
from django.contrib.auth.models import Permission
from django.db import IntegrityError, transaction
from django.utils import timezone

from accounts.course_operator_scope import is_global_course_operator
from accounts.identity_resolution import identity_state_eligible
from accounts.navigation import can_access_studio
from accounts.privacy_capabilities import (
    ERASURE_APPLY,
    ERASURE_EXPORT,
    ERASURE_INSPECT,
    ERASURE_PERMISSION,
)
from accounts.studio_authorization import has_explicit_permission
from accounts.studio_roles import STUDIO_ACCESS
from content.resource_capabilities import RESOURCE_SCOPES
from management_auth.constants import (
    DEFAULT_CREDENTIAL_LIFETIME,
    DIGEST_ALGORITHM,
    DIGEST_VERSION,
    MAX_CREDENTIAL_SCOPES,
    PREFIX_COLLISION_RETRIES,
    SLACK_STAFF_APPROVAL_PERMISSION,
    SLACK_STAFF_APPROVAL_SCOPE,
)
from management_auth.models import APIPrincipal
from management_auth.services import (
    COMPATIBILITY_COURSE_OPERATIONS_SCOPE,
    _audit_credential,
    create_principal,
    normalize_scopes,
)
from management_auth.tokens import encode_secret, generate_token

LAUNCH_SCOPES = (
    "courses.launch.read",
    "courses.launch.write",
    "courses.launch.send",
)
EVENT_SCOPES = (
    "events.manage.list",
    "events.manage.detail",
    "events.manage.create",
    "events.manage.update",
    "events.manage.publish",
    "events.manage.cancel",
    "events.manage.complete",
    "events.manage.banner",
    "events.manage.pictures",
    "events.manage.registrants.export",
    "events.manage.attendance.import",
    "events.manage.message",
    "events.manage.reminders",
    "events.manage.speakers.list",
    "events.manage.speakers.create",
    # ``dtc events series list|create|attach`` (intake 9571d53a: hidden internal
    # series). Kept minimal: a full admin's device credential must stay within the
    # 64-scope credential limit (see test_device_login_scope_budget).
    "events.series.list",
    "events.series.create",
    "events.series.attach",
    # Livestream automation status, opt-in and retry (intake 9571d53a).
    "events.livestream.read",
    "events.livestream.write",
    "events.livestream.retry",
)
# The course page's own data the CLI edits (``dtc courses instructors``).
COURSE_PAGE_SCOPES = (
    "courses.instructors.read",
    "courses.instructors.set",
    # ``dtc courses self-paced show|open`` (owner decision 2026-12-09).
    "courses.self_paced.read",
    "courses.self_paced.open",
)
#: Course family catalogue fields and cohort project links (``dtc courses catalog|show|
#: update|project-show|project-update``); each is granted only to an approver who holds
#: its Django permission (``courses.view_course`` / ``change_course`` / ``*_project``).
COURSE_CATALOG_SCOPES = (
    "courses.catalog.list",
    "courses.catalog.read",
    "courses.catalog.update",
    "courses.registrations.totals",
    "courses.project.read",
    "courses.project.update",
    "courses.peer_reviews.read",
    "courses.peer_reviews.assign",
    # ``dtc courses repos list|set``: project repository availability.
    "courses.project_repos.list",
    "courses.project_repos.update",
)
#: Certificate templates and issuance (``dtc certificates``).
CERTIFICATE_SCOPES = (
    "courses.certificate_template.read",
    "courses.certificate_template.write",
    "courses.certificate.list",
    "courses.certificate.preview",
    "courses.certificate.issue",
)
#: Sponsor directory and course-family sponsors, so ``dtc sponsors`` and
#: ``dtc courses sponsors`` work from the same device login (owner 2026-12-09:
#: course landing data is set through the CLI).
SPONSOR_SCOPES = (
    "site.sponsors.read",
    "site.sponsors.write",
    "courses.sponsors.read",
    "courses.sponsors.write",
)
#: Project gallery descriptions/tags (``dtc projects enrichment``), granted to an
#: approver holding ``courses.view_project`` / ``change_project``.
PROJECT_ENRICHMENT_SCOPES = (
    "courses.project_enrichment.read",
    "courses.project_enrichment.write",
    "courses.project_enrichment.import",
    "courses.project_enrichment.missing",
    "courses.project_facets.read",
    "courses.project_facets.write",
    "courses.project_facets.import",
    "courses.project_facets.clear",
    "courses.project_facets.vocabulary",
    "courses.project_facets.queue",
)
DEVICE_LOGIN_SCOPES = (
    *LAUNCH_SCOPES,
    *EVENT_SCOPES,
    *COURSE_PAGE_SCOPES,
    *COURSE_CATALOG_SCOPES,
    *CERTIFICATE_SCOPES,
    *SPONSOR_SCOPES,
    *PROJECT_ENRICHMENT_SCOPES,
    *RESOURCE_SCOPES,
)
_LAUNCH_MANAGE_PERMISSION = "courses.manage_course_launch"
_EVENT_MANAGE_PERMISSION = "event_registrants.manage_events"
_SLACK_REVIEW_PERMISSION = "slack_access.review_applications"
_SLACK_REVIEW_SCOPES = (
    "studio.home.read",
    "slack.applications.list",
    "slack.applications.review",
    "slack.applications.linkedin_review",
    "slack.applications.approve_batch",
    "slack.applications.linkedin_verify_batch",
)
#: Older CLI clients can still request these narrow credentials explicitly.
_SLACK_REVIEW_DEVICE_LABEL = "DTC Slack application reviewer"
_SLACK_INVITE_RECOVERY_DEVICE_LABEL = "DTC Slack invite recovery"
_SLACK_INVITE_RECOVERY_SCOPES = (
    "studio.home.read",
    "slack.invite_recovery.preview",
    "slack.invite_recovery.apply",
)
SLACK_OPERATOR_SCOPES = (
    *_SLACK_REVIEW_SCOPES,
    "slack.invite_recovery.preview",
    "slack.invite_recovery.apply",
    "slack.reconciliation.preview",
    "slack.reconciliation.apply",
)
PRIVACY_DEVICE_SCOPES = ("studio.home.read", ERASURE_INSPECT, ERASURE_EXPORT, ERASURE_APPLY)
PRIVACY_CREDENTIAL_LIFETIME = timedelta(hours=6)


def _can_manage_courses_or_events(user) -> bool:
    return has_explicit_permission(user, _LAUNCH_MANAGE_PERMISSION) or has_explicit_permission(
        user, _EVENT_MANAGE_PERMISSION
    )


def _can_review_slack(user) -> bool:
    return can_access_studio(user) and has_explicit_permission(user, _SLACK_REVIEW_PERMISSION)


def _can_manage_privacy(user) -> bool:
    return (
        can_access_studio(user)
        and has_explicit_permission(user, ERASURE_PERMISSION)
        and EmailAddress.objects.filter(user=user, verified=True).exists()
    )


def is_device_login_admin(user) -> bool:
    return bool(
        getattr(user, "is_active", False)
        and identity_state_eligible(user)
        and (
            _can_manage_courses_or_events(user)
            or _can_review_slack(user)
            or _can_manage_privacy(user)
        )
    )


def _principal_for(user) -> APIPrincipal:
    principal = (
        APIPrincipal.objects.filter(kind=APIPrincipal.Kind.HUMAN, user=user)
        .order_by("-created_at")
        .first()
    )
    if principal is not None:
        if not principal.is_active:
            raise ValueError("management principal is inactive")
        return principal
    # Names and snapshots never carry PII (core redaction policy): the user
    # row already links the principal to its owner.
    return create_principal(
        kind=APIPrincipal.Kind.HUMAN,
        name=f"Device login {user.pk}",
        identity_snapshot=f"device-login:{user.pk}",
        user=user,
        created_by=user,
    )


def _credential_name(label: str) -> str:
    candidate = f"Device login {label}".strip()[:120]
    if not candidate or is_sensitive_text(candidate):
        return "Device login"
    return candidate


def _entitled_permissions(user, candidates: tuple[str, ...]) -> dict[str, Permission]:
    from management_registry import CAPABILITY_REGISTRY

    entitled = {}
    for scope in candidates:
        if scope == SLACK_STAFF_APPROVAL_SCOPE:
            permission_key = SLACK_STAFF_APPROVAL_PERMISSION
        else:
            permission_key = CAPABILITY_REGISTRY.require(scope).django_permission
        app_label, codename = permission_key.split(".", 1)
        if not has_explicit_permission(user, permission_key):
            continue
        if (
            scope == SLACK_STAFF_APPROVAL_SCOPE
            and not EmailAddress.objects.filter(user=user, verified=True).exists()
        ):
            continue
        permission = Permission.objects.filter(
            content_type__app_label=app_label, codename=codename
        ).first()
        if permission is not None:
            entitled[scope] = permission
    return entitled


def _device_permissions(user, label: str) -> dict[str, Permission]:
    if label == _SLACK_REVIEW_DEVICE_LABEL:
        if not _can_review_slack(user):
            raise ValueError("approver needs Slack review access")
        return _entitled_permissions(user, _SLACK_REVIEW_SCOPES)
    # The separately approved recovery device stays within the 64-scope credential
    # limit without removing normal scopes or broadening its bearer permissions.
    if label == _SLACK_INVITE_RECOVERY_DEVICE_LABEL:
        if not _can_review_slack(user):
            raise ValueError("approver needs Slack review access")
        return _entitled_permissions(user, _SLACK_INVITE_RECOVERY_SCOPES)
    entitled = {}
    if _can_manage_courses_or_events(user):
        legacy = _entitled_permissions(user, DEVICE_LOGIN_SCOPES)
        if {"courses.launch.read", "events.manage.list"}.intersection(legacy):
            entitled.update(legacy)
    if entitled and is_global_course_operator(user):
        studio_app, studio_codename = STUDIO_ACCESS.split(".", 1)
        studio_permission = Permission.objects.filter(
            content_type__app_label=studio_app, codename=studio_codename
        ).first()
        if studio_permission is not None:
            entitled[COMPATIBILITY_COURSE_OPERATIONS_SCOPE] = studio_permission
    if _can_review_slack(user):
        slack = _entitled_permissions(user, (*SLACK_OPERATOR_SCOPES, SLACK_STAFF_APPROVAL_SCOPE))
        if {"studio.home.read", "slack.applications.list"} <= slack.keys():
            entitled.update(slack)
    if _can_manage_privacy(user):
        privacy = _entitled_permissions(user, PRIVACY_DEVICE_SCOPES)
        if set(PRIVACY_DEVICE_SCOPES) <= privacy.keys():
            entitled.update(privacy)
    return entitled


def _issue_device_token(*, user, principal, scopes, name, expires_at) -> str:
    from management_auth.models import APICredential

    scopes = normalize_scopes(scopes, principal=principal)
    for _ in range(PREFIX_COLLISION_RETRIES):
        generated = generate_token()
        try:
            with transaction.atomic():
                credential = APICredential.objects.create(
                    principal=principal,
                    name=name,
                    prefix=generated.prefix,
                    secret_digest=encode_secret(generated.secret),
                    digest_algorithm=DIGEST_ALGORITHM,
                    digest_version=DIGEST_VERSION,
                    scopes=list(scopes),
                    expires_at=expires_at,
                    created_by=user,
                )
                _audit_credential(
                    actor_principal=principal,
                    credential=credential,
                    action="management.credential.created",
                    operation="management.credential.create",
                    idempotency_key="",
                    changes={"created": True, "source": "device_login"},
                    using="default",
                    extra_metadata={"source": "device_login", "device_label": name},
                )
        except IntegrityError:
            continue
        return generated.raw
    raise ValueError("credential prefix allocation failed")


@transaction.atomic
def mint_device_credential(*, user, label: str, request) -> dict:
    if not getattr(user, "is_active", False) or not identity_state_eligible(user):
        raise ValueError("approver is not eligible for device login")

    entitled = _device_permissions(user, label)
    if not entitled:
        raise ValueError("approver needs course, event, Slack review, or privacy access")

    # Mirror only the grants used by these scopes. Human checks re-verify the
    # user's live permission on each request, including after revocation.
    principal = _principal_for(user)
    principal.permissions.add(*entitled.values())
    primary = set(entitled)
    privacy = primary.intersection(PRIVACY_DEVICE_SCOPES)
    has_privacy = set(PRIVACY_DEVICE_SCOPES) <= privacy
    if has_privacy:
        primary.difference_update(privacy - {"studio.home.read"})
    slack = primary.intersection((*SLACK_OPERATOR_SCOPES, SLACK_STAFF_APPROVAL_SCOPE))
    split = len(primary) > MAX_CREDENTIAL_SCOPES
    if split:
        primary.difference_update(slack - {"studio.home.read"})

    now = timezone.now()
    expires_at = now + DEFAULT_CREDENTIAL_LIFETIME
    issued: dict[str, object] = {
        "token": _issue_device_token(
            user=user,
            principal=principal,
            scopes=primary,
            name=_credential_name(label),
            expires_at=expires_at,
        ),
        "expires_at": expires_at.isoformat(),
        "user": {
            "email": getattr(user, "email", ""),
            "name": getattr(user, "get_full_name", lambda: "")() or "",
        },
    }
    if set(SLACK_OPERATOR_SCOPES) <= slack:
        issued["slack_operator"] = True
    if split:
        issued["slack_token"] = _issue_device_token(
            user=user,
            principal=principal,
            scopes=slack,
            name=_credential_name("Slack operations"),
            expires_at=expires_at,
        )
    if has_privacy:
        issued["privacy_token"] = _issue_device_token(
            user=user,
            principal=principal,
            scopes=privacy,
            name=_credential_name("Privacy operations"),
            expires_at=now + PRIVACY_CREDENTIAL_LIFETIME,
        )
    return issued
