"""Device-login credential minting for the shared device flow.

The package calls ``mint_device_credential(*, user, label, request)`` after
an admin approves a grant in the browser. It issues a management
``APICredential`` on the approver's human principal with the entitled
course-launch scopes, so the CLI works exactly like a Studio-issued scoped
token. Least privilege is enforced throughout: only scopes the approver
explicitly holds are minted, and an approver without explicit launch
permissions fails closed instead of minting.

``is_device_login_admin`` is the site admin definition for this surface
(``DEVICE_LOGIN_ADMIN_CHECK``): an active, eligible user with explicit
course-launch management permission. The site_admin role carries it;
``is_staff``/superuser alone never bypass the registry.
"""

from __future__ import annotations

from community_base.kernel.redaction import is_sensitive_text
from django.db import IntegrityError, transaction
from django.utils import timezone

from accounts.identity_resolution import identity_state_eligible
from accounts.navigation import can_access_course_studio
from accounts.studio_authorization import has_explicit_permission
from accounts.studio_roles import STUDIO_ACCESS
from content.resource_capabilities import RESOURCE_SCOPES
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


def is_device_login_admin(user) -> bool:
    return bool(
        getattr(user, "is_active", False)
        and identity_state_eligible(user)
        and (
            has_explicit_permission(user, _LAUNCH_MANAGE_PERMISSION)
            or has_explicit_permission(user, _EVENT_MANAGE_PERMISSION)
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


def mint_device_credential(*, user, label: str, request) -> dict:
    from django.contrib.auth.models import Permission

    from management_auth.models import APICredential
    from management_registry import CAPABILITY_REGISTRY

    principal = _principal_for(user)
    # The fresh principal carries no permissions of its own; mirror the
    # approver's explicit grants onto it (never more) so scope checks see
    # the same authority the user already holds. Human checks always
    # re-verify the live user grant, so later revocation still fails closed.
    entitled = []
    for scope in DEVICE_LOGIN_SCOPES:
        capability = CAPABILITY_REGISTRY.get(scope)
        if capability is None:
            raise ValueError(f"unknown credential scope: {scope}")
        app_label, codename = capability.django_permission.split(".", 1)
        if not has_explicit_permission(user, capability.django_permission):
            continue
        permission = Permission.objects.filter(
            content_type__app_label=app_label, codename=codename
        ).first()
        if permission is None:
            continue
        principal.permissions.add(permission)
        entitled.append(scope)
    if can_access_course_studio(user):
        studio_app, studio_codename = STUDIO_ACCESS.split(".", 1)
        studio_permission = Permission.objects.filter(
            content_type__app_label=studio_app, codename=studio_codename
        ).first()
        if studio_permission is not None:
            principal.permissions.add(studio_permission)
            entitled.append(COMPATIBILITY_COURSE_OPERATIONS_SCOPE)
    if "courses.launch.read" not in entitled and "events.manage.list" not in entitled:
        raise ValueError("approver needs course launch or event management read access")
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
        return {
            "token": generated.raw,
            "expires_at": expires_at.isoformat(),
            "user": {
                "email": getattr(user, "email", ""),
                "name": getattr(user, "get_full_name", lambda: "")() or "",
            },
        }
    raise ValueError("credential prefix allocation failed")
