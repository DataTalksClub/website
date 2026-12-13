"""Authorize shared device login and mint registry-scoped management credentials."""

from __future__ import annotations

from community_base.kernel.redaction import is_sensitive_text
from django.contrib.auth.models import Permission
from django.db import IntegrityError, transaction
from django.utils import timezone

from accounts.identity_resolution import identity_state_eligible
from accounts.navigation import can_access_course_studio, can_access_studio
from accounts.studio_authorization import has_explicit_permission
from accounts.studio_roles import STUDIO_ACCESS
from content.resource_capabilities import RESOURCE_SCOPES
from management_auth import rate_counters
from management_auth.constants import (
    DEFAULT_CREDENTIAL_LIFETIME,
    DIGEST_ALGORITHM,
    DIGEST_VERSION,
    PREFIX_COLLISION_RETRIES,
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
)
#: ``dtc slack login`` reports this device label; the credential then carries
#: the Slack review scopes alone. A reviewer who also manages courses or events
#: would otherwise receive the merged device scopes, all 64 allowed ones.
_SLACK_REVIEW_DEVICE_LABEL = "DTC Slack application reviewer"
_SLACK_INVITE_RECOVERY_DEVICE_LABEL = "DTC Slack invite recovery"
_SLACK_INVITE_RECOVERY_SCOPES = (
    "studio.home.read",
    "slack.invite_recovery.preview",
    "slack.invite_recovery.apply",
)


def _can_manage_courses_or_events(user) -> bool:
    return has_explicit_permission(user, _LAUNCH_MANAGE_PERMISSION) or has_explicit_permission(
        user, _EVENT_MANAGE_PERMISSION
    )


def _can_review_slack(user) -> bool:
    return can_access_studio(user) and has_explicit_permission(user, _SLACK_REVIEW_PERMISSION)


def is_device_login_admin(user) -> bool:
    return bool(
        getattr(user, "is_active", False)
        and identity_state_eligible(user)
        and (_can_manage_courses_or_events(user) or _can_review_slack(user))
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
        capability = CAPABILITY_REGISTRY.get(scope)
        if capability is None:
            raise ValueError(f"unknown credential scope: {scope}")
        app_label, codename = capability.django_permission.split(".", 1)
        if not has_explicit_permission(user, capability.django_permission):
            continue
        permission = Permission.objects.filter(
            content_type__app_label=app_label, codename=codename
        ).first()
        if permission is not None:
            entitled[scope] = permission
    return entitled


def _device_permissions(user, label: str) -> dict[str, Permission]:
    if label == _SLACK_REVIEW_DEVICE_LABEL:
        # A label only ever narrows: these scopes are the ones the ordinary
        # device already merges for a reviewer.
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
    if entitled and can_access_course_studio(user):
        studio_app, studio_codename = STUDIO_ACCESS.split(".", 1)
        studio_permission = Permission.objects.filter(
            content_type__app_label=studio_app, codename=studio_codename
        ).first()
        if studio_permission is not None:
            entitled[COMPATIBILITY_COURSE_OPERATIONS_SCOPE] = studio_permission
    if _can_review_slack(user):
        slack_review = _entitled_permissions(user, _SLACK_REVIEW_SCOPES)
        if {"studio.home.read", "slack.applications.list"} <= slack_review.keys():
            entitled.update(slack_review)
    return entitled


def mint_device_credential(*, user, label: str, request) -> dict:
    from management_auth.models import APICredential

    if not getattr(user, "is_active", False) or not identity_state_eligible(user):
        raise ValueError("approver is not eligible for device login")

    entitled = _device_permissions(user, label)
    if not entitled:
        raise ValueError("approver needs course launch, event management, or Slack review access")

    # Mirror only the grants used by these scopes. Human checks re-verify the
    # user's live permission on each request, including after revocation.
    principal = _principal_for(user)
    principal.permissions.add(*entitled.values())
    scopes = normalize_scopes(entitled, principal=principal)
    name = _credential_name(label)
    expires_at = timezone.now() + DEFAULT_CREDENTIAL_LIFETIME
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
        rate_counters.note_credential_created(prefix=generated.prefix)
        rate_counters.fence_principal(principal_id=principal.id)
        return {
            "token": generated.raw,
            "expires_at": expires_at.isoformat(),
            "user": {
                "email": getattr(user, "email", ""),
                "name": getattr(user, "get_full_name", lambda: "")() or "",
            },
        }
    raise ValueError("credential prefix allocation failed")
