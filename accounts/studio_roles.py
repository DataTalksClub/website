"""Deterministic code-owned Studio groups and foundation permissions."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from django.contrib.auth.models import Group, Permission
from django.db import transaction

STUDIO_ACCESS = "core.access_studio"
AUDIT_BROWSE = "core.browse_audit"
AUDIT_EXPORT = "core.export_audit"
HIGH_RISK_FIXTURE = "core.execute_high_risk_fixture"
MANAGE_API_CREDENTIALS = "management_auth.manage_api_credentials"
SITE_SETTINGS_READ = "core.read_operational_settings"
SITE_SETTINGS_WRITE = "core.change_operational_settings"
SITE_NAVIGATION_READ = "core.read_site_navigation"
SITE_NAVIGATION_WRITE = "core.change_site_navigation"
SPONSORS_READ = "core.read_sponsors"
SPONSORS_WRITE = "core.change_sponsors"
SPONSORS_EXPORT = "core.export_sponsors"
EVENT_QNA_VIEW = "event_qna.view_event_qna"
EVENT_QNA_MANAGE = "event_qna.manage_event_qna"
EVENT_ADMIN_VIEW = "event_registrants.view_event_admin"
EVENT_MANAGE = "event_registrants.manage_events"
EVENT_REGISTRANTS_EXPORT = "event_registrants.export_event_registrants"
EVENT_REGISTRANTS_MESSAGE = "event_registrants.message_event_registrants"
PARTNER_CODES_MANAGE = "partners.manage_partner_codes"

_ROLE_PERMISSIONS: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "site_admin": frozenset(
            {
                STUDIO_ACCESS,
                AUDIT_BROWSE,
                AUDIT_EXPORT,
                MANAGE_API_CREDENTIALS,
                "slack_access.review_applications",
                "slack_access.ban_members",
                "slack_access.manage_invite_destination",
                "slack_access.manage_join_enforcement",
                "courses.read_course_launch",
                "courses.manage_course_launch",
                "courses.send_course_launch",
                "courses.view_course",
                "courses.change_course",
                "courses.view_project",
                "courses.change_project",
                "courses.view_projectsubmission",
                "courses.change_projectsubmission",
                "courses.view_certificatetemplate",
                "courses.change_certificatetemplate",
                EVENT_QNA_VIEW,
                EVENT_QNA_MANAGE,
                EVENT_ADMIN_VIEW,
                EVENT_MANAGE,
                EVENT_REGISTRANTS_EXPORT,
                EVENT_REGISTRANTS_MESSAGE,
                SITE_SETTINGS_READ,
                SITE_SETTINGS_WRITE,
                SITE_NAVIGATION_READ,
                SITE_NAVIGATION_WRITE,
                SPONSORS_READ,
                SPONSORS_WRITE,
                SPONSORS_EXPORT,
                PARTNER_CODES_MANAGE,
                "content.view_resourcepagesettings",
                "content.change_resourcepagesettings",
            }
        ),
        "content_operator": frozenset(
            {
                STUDIO_ACCESS,
                PARTNER_CODES_MANAGE,
                SITE_SETTINGS_READ,
                SITE_SETTINGS_WRITE,
                SITE_NAVIGATION_READ,
                SITE_NAVIGATION_WRITE,
                SPONSORS_READ,
                SPONSORS_WRITE,
                SPONSORS_EXPORT,
            }
        ),
        "course_operator": frozenset(
            {
                STUDIO_ACCESS,
                "courses.read_course_launch",
                "courses.manage_course_launch",
                "courses.view_course",
                "courses.change_course",
                "courses.view_project",
                "courses.change_project",
                "courses.view_projectsubmission",
                "courses.change_projectsubmission",
            }
        ),
        "event_operator": frozenset(
            {
                STUDIO_ACCESS,
                EVENT_QNA_VIEW,
                EVENT_QNA_MANAGE,
                EVENT_ADMIN_VIEW,
                EVENT_MANAGE,
                EVENT_REGISTRANTS_EXPORT,
                EVENT_REGISTRANTS_MESSAGE,
            }
        ),
        "email_operator": frozenset(
            {STUDIO_ACCESS, "courses.read_course_launch", "courses.send_course_launch"}
        ),
        "support_operator": frozenset({STUDIO_ACCESS}),
        "auditor": frozenset(
            {
                STUDIO_ACCESS,
                AUDIT_BROWSE,
                AUDIT_EXPORT,
                EVENT_ADMIN_VIEW,
                SITE_SETTINGS_READ,
                SITE_NAVIGATION_READ,
                SPONSORS_READ,
            }
        ),
    }
)
ROLE_PERMISSIONS = _ROLE_PERMISSIONS


def _validate_role_dependencies() -> None:
    invalid = sorted(
        role
        for role, permissions in ROLE_PERMISSIONS.items()
        if SITE_SETTINGS_WRITE in permissions and SITE_SETTINGS_READ not in permissions
    )
    if invalid:
        raise RuntimeError("site settings writers must also have read authority")
    invalid_sponsors = sorted(
        role
        for role, permissions in ROLE_PERMISSIONS.items()
        if (
            (SPONSORS_WRITE in permissions or SPONSORS_EXPORT in permissions)
            and SPONSORS_READ not in permissions
        )
    )
    if invalid_sponsors:
        raise RuntimeError("sponsor writers and exporters must also have read authority")
    invalid_navigation = sorted(
        role
        for role, permissions in ROLE_PERMISSIONS.items()
        if SITE_NAVIGATION_WRITE in permissions and SITE_NAVIGATION_READ not in permissions
    )
    if invalid_navigation:
        raise RuntimeError("site navigation writers must also have read authority")
    invalid_audit_exporters = sorted(
        role
        for role, permissions in ROLE_PERMISSIONS.items()
        if AUDIT_EXPORT in permissions and AUDIT_BROWSE not in permissions
    )
    if invalid_audit_exporters:
        raise RuntimeError("audit exporters must also have browse authority")


_validate_role_dependencies()


def _permission_objects(permission_names: frozenset[str]) -> list[Permission]:
    permissions: list[Permission] = []
    for name in sorted(permission_names):
        app_label, codename = name.split(".", 1)
        permission = Permission.objects.filter(
            content_type__app_label=app_label,
            codename=codename,
        ).first()
        if permission is None:
            raise RuntimeError(f"required Studio permission is unavailable: {name}")
        permissions.append(permission)
    return permissions


@transaction.atomic
def synchronize_studio_roles() -> tuple[Group, ...]:
    """Create/update only the seven named groups with their exact declared permissions."""

    groups: list[Group] = []
    for name, permission_names in ROLE_PERMISSIONS.items():
        group, _created = Group.objects.get_or_create(name=name)
        group.permissions.set(_permission_objects(permission_names))
        groups.append(group)
    return tuple(groups)


@transaction.atomic
def set_single_studio_role(user: Any, role: str) -> Group:
    """Assign one exact code-owned role without materializing unrelated roles."""

    permission_names = ROLE_PERMISSIONS.get(role)
    if permission_names is None:
        raise ValueError("unknown Studio role")
    group, _created = Group.objects.get_or_create(name=role)
    group.permissions.set(_permission_objects(permission_names))
    user.groups.set([group])
    return group
