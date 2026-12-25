import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from community_base.events.models import Event
from community_base.kernel.services import ServiceContext
from django.http import (
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseForbidden,
    HttpResponseNotAllowed,
    HttpResponseRedirect,
)
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone

from accounts.navigation import can_access_course_studio
from accounts.studio_authorization import (
    StudioAuthenticationRequired,
    StudioAuthorizationDenied,
    authorize_studio_request,
)
from accounts.studio_sessions import session_reference
from core.audit import AuditWriteContext, record_audit_event
from core.audit_queries import (
    AUDIT_DISPLAY_FIELDS,
    AUDIT_EXPORT_MAX_ROWS,
    AUDIT_FILTERS,
    AuditExportError,
    AuditListQuery,
    AuditPage,
    AuditQueryError,
    parse_audit_list_query,
    present_audit_event,
)
from core.capabilities import Capability
from core.idempotency import (
    IdempotencyConflict,
    IdempotencyInProgress,
)
from core.models import AuditEvent
from core.navigation import (
    NAVIGATION_FORM_SLOTS,
    NAVIGATION_TARGETS,
    InvalidSiteNavigation,
    SiteNavigationRevisionConflict,
)
from core.site_settings import (
    ANNOUNCEMENT_ENABLED_KEY,
    ANNOUNCEMENT_MESSAGE_KEY,
    InvalidSiteSettingsBatch,
    SiteSettingsRevisionConflict,
)
from core.sponsors import (
    SPONSOR_FILTER_FIELDS,
    SPONSOR_PLACEMENTS,
    InvalidSponsor,
    SponsorNotFound,
    SponsorRevisionConflict,
)
from event_registrants.models import EventOperatorConfig
from event_registrants.registrant_mail import DEFAULT_TIMEZONE, event_when
from events.admin_services import EventAdminError, launch_event
from events.identity import (
    EventIdentityNotFound,
    list_event_identities,
    resolve_uuid,
    serialize_event_identity,
)
from events.launch_mail import LaunchResult, launch_available
from events.picture_services import published_picture_record
from events.stream_location import youtube_stream_url
from management_api.query import PageQuery
from management_auth.idempotency import (
    SecretUnavailableOnReplay,
    credential_idempotency_operation,
    hash_management_idempotency_key,
)
from management_auth.models import APIPrincipal
from management_auth.policies import require_high_risk_policy
from management_auth.services import (
    COMPATIBILITY_SCOPE_PERMISSIONS,
    is_known_scope,
    manageable_service_principals,
    principal_can_hold_scope,
    principal_has_permission,
)
from management_registry import CAPABILITY_REGISTRY

from .auth import (
    audit_capability_denial,
    audit_site_navigation_denial,
    audit_site_settings_denial,
    capability_required,
    has_studio_capability,
    staff_required,
)

# Capabilities whose Studio route needs arguments (one record) or is not a page
# of its own: the event, speaker and series lists answer JSON, and Slack invite
# recovery is a 400 until an application is chosen on the applications page.
# Navigation reverses routes without arguments, so every other GET capability
# must reverse with no arguments; studio.tests.test_studio_navigation guards
# this for the whole registry.
_NAVIGATION_EXCLUDED_CAPABILITIES = frozenset(
    {
        "studio.home.read",
        "studio.audit.detail",
        "events.identity.detail",
        "events.manage.list",
        "events.manage.speakers.list",
        "events.manage.detail",
        "events.manage.registrants.export",
        "events.qna.read",
        "events.livestream.read",
        "events.livestream.rehearsals.create",
        "events.livestream.rehearsals.read",
        "events.livestream.rehearsals.finish",
        "events.livestream.rehearsals.cleanup",
        "events.series.list",
        "events.series.detail",
        "slack.invite_recovery.preview",
        "site.sponsors.detail",
        "courses.certificate_template.read",
        "courses.peer_reviews.read",
        "courses.instructors.read",
        "courses.self_paced.read",
        "courses.catalog.list",
        "courses.catalog.read",
        "courses.project.read",
        "courses.sponsors.read",
        "courses.project_enrichment.read",
        "courses.project_enrichment.missing",
        "courses.project_facets.read",
        "courses.project_facets.vocabulary",
        "courses.project_facets.queue",
    }
)


_COURSES_KEY = "studio.courses"

# The Studio home's groups. Each label names the page it opens;
# a capability's own description is API documentation, never a link label.
# studio.tests.test_studio_navigation fails on a navigable capability that
# has no entry here.
_NAVIGATION_GROUPS: tuple[tuple[str, dict[str, str]], ...] = (
    (
        "Courses",
        {
            _COURSES_KEY: "All courses",
            "courses.launch.read": "Course announcements",
            "courses.registrations.totals": "Course registration totals",
            "courses.certificate.list": "Certificates",
        },
    ),
    ("Events", {"events.identity.read": "Event identities"}),
    (
        "Slack",
        {
            "slack.applications.list": "Slack applications",
            "slack.joins.report": "Slack join report",
            "slack.member_joins.report": "Slack join checks",
            "slack.appeals.list": "Slack suspension appeals",
            "slack.branches.preview": "Suspend a Slack invitation branch",
            "slack.reconciliation.preview": "Existing Slack members",
            "slack.destination.status": "Slack invite link",
        },
    ),
    (
        "Site",
        {
            "site.settings.read": "Site settings",
            "site.navigation.read": "Site navigation",
            "site.sponsors.read": "Sponsors",
            "management.credentials.list": "API credentials",
            "studio.audit.browse": "Audit events",
        },
    ),
)
_NAVIGATION_LABELS: dict[str, str] = {
    key: label for _, labels in _NAVIGATION_GROUPS for key, label in labels.items()
}


def _is_navigation_capability(capability: Capability) -> bool:
    return not (
        capability.test_only
        or capability.studio.test_only
        or capability.studio.method != "GET"
        or capability.key in _NAVIGATION_EXCLUDED_CAPABILITIES
    )


def _navigation(request: HttpRequest) -> tuple[dict[str, str], ...]:
    """Sidebar sections for this request, memoized per request.

    Every Studio page renders the sidebar; building it checks every
    navigable capability. The per-capability verdicts are already memoized
    (``studio.auth.has_studio_capability``), and the assembled tuple is
    memoized here so repeated renders in one request (a POST that re-renders
    its form) do not rebuild it. Skipped once the request wrote, so a POST
    that changes grants rebuilds live.
    """

    from core.db_router import request_has_written
    from core.request_cache import current_memo

    memo = current_memo()
    user_pk = getattr(getattr(request, "user", None), "pk", None)
    if memo is not None and not request_has_written() and user_pk is not None:
        memo_key = ("studio.views.navigation", user_pk)
        cached = memo.get(memo_key)
        if isinstance(cached, tuple):
            return cached
        navigation = _build_navigation(request)
        memo[memo_key] = navigation
        return navigation
    return _build_navigation(request)


def _build_navigation(request: HttpRequest) -> tuple[dict[str, str], ...]:
    navigation: list[dict[str, str]] = []
    for key, label in _NAVIGATION_LABELS.items():
        if key == _COURSES_KEY:
            if can_access_course_studio(request.user):
                navigation.append(
                    {"key": key, "label": label, "route": "studio_courses_course_list"}
                )
            continue
        capability = CAPABILITY_REGISTRY.get(key)
        if capability is None or not _is_navigation_capability(capability):
            continue
        if has_studio_capability(request, key):
            navigation.append({"key": key, "label": label, "route": capability.studio.route})
    return tuple(navigation)


def _navigation_groups(
    navigation: tuple[dict[str, str], ...],
) -> list[tuple[str, list[dict[str, str]]]]:
    """The entries this person can open, under the home's group titles."""

    groups = []
    for title, labels in _NAVIGATION_GROUPS:
        entries = [entry for entry in navigation if entry["key"] in labels]
        if entries:
            groups.append((title, entries))
    return groups


def _service_context(request: HttpRequest) -> ServiceContext:
    principal = request.studio_principal  # type: ignore[attr-defined]
    return ServiceContext.from_current(actor_ref=f"user:{principal.user.pk}")


def _audit_identity_access(request: HttpRequest, *, event_id: uuid.UUID | None = None) -> None:
    principal = request.studio_principal  # type: ignore[attr-defined]
    record_audit_event(
        action="events.identity.viewed",
        target_type="events.event",
        target_id=event_id,
        target_label="event-identity",
        outcome=AuditEvent.Outcome.SUCCEEDED,
        context=AuditWriteContext(
            actor_id=principal.user.pk,
            actor_ref=f"user:{principal.user.pk}",
        ),
        metadata={"surface": "studio"},
    )


def _audit_fields_allowed(request: HttpRequest) -> bool:
    principal = request.studio_principal  # type: ignore[attr-defined]
    policy = principal.capability.field_policy
    if policy is None:
        return False
    try:
        return all(policy(principal.user, field) is True for field in AUDIT_DISPLAY_FIELDS)
    except Exception:
        return False


@dataclass(frozen=True, slots=True)
class CredentialBrowserActor:
    principal: APIPrincipal
    capability: Capability
    authenticated_at: datetime


def _credential_actor(
    request: HttpRequest,
    capability_key: str,
) -> CredentialBrowserActor | HttpResponse:
    capability = CAPABILITY_REGISTRY.require(capability_key)
    try:
        studio_principal = authorize_studio_request(
            request_user=request.user,
            session_reference=session_reference(request),
            capability=capability,
        )
    except StudioAuthenticationRequired:
        return HttpResponse("Studio authentication required", status=401)
    except StudioAuthorizationDenied:
        return HttpResponseForbidden("Studio access denied")
    principal = (
        APIPrincipal.objects.select_related("user")
        .filter(
            user=studio_principal.user,
            kind=APIPrincipal.Kind.HUMAN,
            is_active=True,
        )
        .first()
    )
    if principal is None:
        return HttpResponseForbidden("Studio access denied")
    return CredentialBrowserActor(
        principal=principal,
        capability=capability,
        authenticated_at=studio_principal.session.authenticated_at,
    )


def _credential_confirmation(actor: CredentialBrowserActor, value: object) -> bool:
    capability = actor.capability
    policy_key = capability.high_risk_policy
    if not isinstance(policy_key, str):
        return False
    try:
        return require_high_risk_policy(policy_key).authorize(
            confirmed=value,
            authenticated_at=actor.authenticated_at,
        )
    except Exception:
        return False


def _credential_context(actor: CredentialBrowserActor) -> ServiceContext:
    return ServiceContext.from_current(actor_ref=f"user:{actor.principal.user_id}")


def _audit_credential_denial(
    request: HttpRequest,
    actor: CredentialBrowserActor,
    *,
    reason: str,
) -> None:
    capability = actor.capability
    key_hash = ""
    try:
        key_hash = hash_management_idempotency_key(
            actor.principal.id,
            credential_idempotency_operation(capability.key),
            request.POST.get("idempotency_key", ""),
        )
    except (AttributeError, TypeError, ValueError):
        pass
    scope_snapshot = (
        ["studio.home.read"] if request.POST.getlist("scopes") == ["studio.home.read"] else []
    )
    record_audit_event(
        action=capability.audit_action,
        target_type="management.credential",
        target_label="credential-request",
        outcome=AuditEvent.Outcome.DENIED,
        context=AuditWriteContext(
            actor_id=actor.principal.user_id,
            api_principal_id=actor.principal.id,
            actor_ref=f"user:{actor.principal.user_id}",
            idempotency_key_hash=key_hash,
        ),
        changes={},
        metadata={
            "reason": reason,
            "scopes": scope_snapshot,
            "expires_at": None,
            "state": "denied",
        },
    )


def _credential_inventory(actor: CredentialBrowserActor) -> dict:
    list_capability = CAPABILITY_REGISTRY.require("management.credentials.list")
    return list_capability.service(
        PageQuery(page=1, page_size=100, sort=(), filters={}),
        context=_credential_context(actor),
        actor_principal=actor.principal,
    )


def _credential_available_scopes(targets: tuple[APIPrincipal, ...]) -> tuple[str, ...]:
    """Scope checkboxes for the credentials form without per-scope round trips.

    Every render used to call ``principal_has_permission`` once per
    (registry capability, target) pair and ``principal_can_hold_scope`` once
    per (compatibility scope, target) pair -- 100+ sequential EXISTS queries
    per page open, which is the bulk of the authenticated
    /studio/access/api-credentials/ latency. All manageable targets are
    service principals, so their grants load in one query and membership is
    tested in memory. Anything else (not expected today) falls back to the
    original per-call checks, so the visible scope set is byte-identical.
    """

    bulk_targets = [
        target
        for target in targets
        if target.kind == APIPrincipal.Kind.SERVICE and target.user_id is None
    ]
    granted: dict[object, set[str]] = {}
    if bulk_targets:
        through = APIPrincipal.permissions.through
        rows = (
            through.objects.filter(apiprincipal_id__in=[target.pk for target in bulk_targets])
            .order_by()
            .values_list(
                "apiprincipal_id",
                "permission__content_type__app_label",
                "permission__codename",
            )
        )
        for principal_id, app_label, codename in rows:
            granted.setdefault(principal_id, set()).add(f"{app_label}.{codename}")

    def _holds(target: APIPrincipal, permission: str) -> bool:
        if target.kind == APIPrincipal.Kind.SERVICE and target.user_id is None:
            return permission in granted.get(target.pk, set())
        return principal_has_permission(target, permission)

    def _can_hold(target: APIPrincipal, scope: str) -> bool:
        if target.kind == APIPrincipal.Kind.SERVICE and target.user_id is None:
            compatibility_permission = COMPATIBILITY_SCOPE_PERMISSIONS.get(scope)
            if compatibility_permission is None:
                return False
            return compatibility_permission in granted.get(target.pk, set())
        return principal_can_hold_scope(target, scope)

    registry_scopes = tuple(
        capability.key
        for capability in CAPABILITY_REGISTRY
        if not capability.test_only
        and not capability.admin_api.test_only
        and any(_holds(target, capability.django_permission) for target in targets)
    )
    compatibility_scopes = tuple(
        scope
        for scope in COMPATIBILITY_SCOPE_PERMISSIONS
        if any(_can_hold(target, scope) for target in targets)
    )
    return (*registry_scopes, *compatibility_scopes)


def _render_credentials(
    request: HttpRequest,
    actor: CredentialBrowserActor,
    *,
    raw_token: str = "",
    notice: str = "",
    error_message: str = "",
    status: int = 200,
) -> HttpResponse:
    inventory = _credential_inventory(actor)
    targets = tuple(
        manageable_service_principals(actor.principal).select_related("user").order_by("name", "id")
    )
    available_scopes = _credential_available_scopes(targets)
    now = timezone.now()
    expiry_options = tuple(
        ((now + timedelta(days=days)).isoformat(), f"{days} days") for days in (30, 60, 90)
    )
    return render(
        request,
        "studio/credentials.html",
        {
            "credentials": inventory["items"],
            "targets": targets,
            "available_scopes": available_scopes,
            "raw_token": raw_token,
            "notice": notice,
            "error_message": error_message,
            "idempotency_key": uuid.uuid4(),
            "expiry_options": expiry_options,
            "studio_navigation": _navigation(request),
        },
        status=status,
    )


@staff_required
def home(request: HttpRequest) -> HttpResponse:
    principal = request.studio_principal  # type: ignore[attr-defined]
    principal.capability.service(None, context=_service_context(request))
    navigation = _navigation(request)
    return render(
        request,
        "studio/home.html",
        {
            "studio_navigation": navigation,
            "studio_navigation_groups": _navigation_groups(navigation),
        },
    )


def _audit_site_settings_denial(request: HttpRequest, *, reason: str) -> None:
    audit_site_settings_denial(
        request,
        reason=reason,
        idempotency_key=request.POST.get("idempotency_key", ""),
    )


def _site_settings_page_context(
    request: HttpRequest,
    *,
    submitted_enabled: object | None = None,
    submitted_message: object | None = None,
    idempotency_key: object | None = None,
    error_message: str = "",
    field_errors: dict[str, str] | None = None,
) -> dict[str, object]:
    read_capability = CAPABILITY_REGISTRY.require("site.settings.read")
    result = read_capability.service(context=_service_context(request))
    items = {
        item["key"]: item
        for item in result["settings"]
        if isinstance(item, dict) and isinstance(item.get("key"), str)
    }
    enabled = items[ANNOUNCEMENT_ENABLED_KEY]
    message = items[ANNOUNCEMENT_MESSAGE_KEY]
    return {
        "enabled_setting": enabled,
        "message_setting": message,
        "enabled_value": (enabled["value"] if submitted_enabled is None else submitted_enabled),
        "message_value": (message["value"] if submitted_message is None else submitted_message),
        "can_write": has_studio_capability(request, "site.settings.write"),
        "idempotency_key": idempotency_key or uuid.uuid4(),
        "error_message": error_message,
        "field_errors": field_errors or {},
        "saved": request.GET.get("saved") == "1",
        "studio_navigation": _navigation(request),
    }


@capability_required("site.settings.read")
def site_settings_read(request: HttpRequest) -> HttpResponse:
    try:
        context = _site_settings_page_context(request)
    except Exception:
        return HttpResponse("Site settings are unavailable", status=500)
    return render(request, "studio/settings.html", context)


@capability_required("site.settings.write")
def site_settings_write(request: HttpRequest) -> HttpResponse:
    if not has_studio_capability(request, "site.settings.read"):
        _audit_site_settings_denial(request, reason="permission_denied")
        return HttpResponseForbidden("Studio access denied")

    raw_enabled = request.POST.get("announcement_enabled")
    enabled = raw_enabled == "true"
    message = request.POST.get("announcement_message", "")
    raw_idempotency = request.POST.get("idempotency_key", "")
    safe_idempotency: object = uuid.uuid4()
    form_state_valid = (
        raw_enabled in {None, "true"}
        and len(request.POST.getlist("announcement_enabled")) <= 1
        and len(request.POST.getlist("announcement_message")) == 1
        and len(request.POST.getlist("idempotency_key")) == 1
        and len(request.POST.getlist("enabled_expected_revision")) == 1
        and len(request.POST.getlist("message_expected_revision")) == 1
    )
    try:
        parsed_idempotency = uuid.UUID(raw_idempotency)
        if str(parsed_idempotency) != raw_idempotency:
            raise ValueError("non-canonical idempotency key")
        safe_idempotency = raw_idempotency
    except (AttributeError, TypeError, ValueError):
        form_state_valid = False
    try:
        enabled_revision = int(request.POST.get("enabled_expected_revision", ""))
        message_revision = int(request.POST.get("message_expected_revision", ""))
        if enabled_revision < 0 or message_revision < 0:
            raise ValueError("negative revision")
    except (TypeError, ValueError):
        form_state_valid = False
        enabled_revision = -1
        message_revision = -1
    if not form_state_valid:
        _audit_site_settings_denial(request, reason="invalid_request")
        context = _site_settings_page_context(
            request,
            submitted_enabled=enabled,
            submitted_message=message,
            idempotency_key=safe_idempotency,
            error_message="Correct the highlighted settings and try again.",
            field_errors={"form": "The settings form state is invalid."},
        )
        return render(request, "studio/settings.html", context, status=400)

    capability = request.studio_principal.capability  # type: ignore[attr-defined]
    try:
        capability.service(
            updates=[
                {
                    "key": ANNOUNCEMENT_ENABLED_KEY,
                    "value": enabled,
                    "expected_revision": enabled_revision,
                },
                {
                    "key": ANNOUNCEMENT_MESSAGE_KEY,
                    "value": message,
                    "expected_revision": message_revision,
                },
            ],
            source="studio",
            idempotency_key=raw_idempotency,
            actor_ref=f"user:{request.user.pk}",
            actor_id=request.user.pk,
            context=_service_context(request),
        )
    except SiteSettingsRevisionConflict:
        _audit_site_settings_denial(request, reason="revision_conflict")
        context = _site_settings_page_context(
            request,
            submitted_enabled=enabled,
            submitted_message=message,
            idempotency_key=raw_idempotency,
            error_message="The settings changed in another session. Review and save again.",
            field_errors={"form": "A submitted revision is stale."},
        )
        return render(request, "studio/settings.html", context, status=409)
    except (IdempotencyConflict, IdempotencyInProgress):
        _audit_site_settings_denial(request, reason="idempotency_conflict")
        context = _site_settings_page_context(
            request,
            submitted_enabled=enabled,
            submitted_message=message,
            idempotency_key=raw_idempotency,
            error_message="This save request conflicts with an earlier submission.",
            field_errors={"form": "Reload the page before trying again."},
        )
        return render(request, "studio/settings.html", context, status=409)
    except (InvalidSiteSettingsBatch, TypeError, ValueError):
        _audit_site_settings_denial(request, reason="invalid_request")
        context = _site_settings_page_context(
            request,
            submitted_enabled=enabled,
            submitted_message=message,
            idempotency_key=raw_idempotency,
            error_message="Correct the highlighted settings and try again.",
            field_errors={
                "announcement_message": ("Enter one plain-text line of 500 characters or fewer.")
            },
        )
        return render(request, "studio/settings.html", context, status=400)
    except Exception:
        _audit_site_settings_denial(request, reason="internal_error")
        return HttpResponse("Site settings could not be saved", status=500)
    return HttpResponseRedirect(f"{reverse('studio:settings')}?saved=1")


def site_settings(request: HttpRequest) -> HttpResponse:
    if request.method in {"GET", "HEAD"}:
        return site_settings_read(request)
    return site_settings_write(request)


site_settings.management_capability_keys = (  # type: ignore[attr-defined]
    "site.settings.read",
    "site.settings.write",
)
site_settings.management_capability_views = {  # type: ignore[attr-defined]
    "GET": site_settings_read,
    "POST": site_settings_write,
}


def _audit_site_navigation_denial(request: HttpRequest, *, reason: str) -> None:
    audit_site_navigation_denial(
        request,
        reason=reason,
        idempotency_key=request.POST.get("idempotency_key", ""),
    )


def _navigation_source_label(source: object) -> str:
    if source == "admin_api":
        return "Admin API"
    if source == "studio":
        return "Studio"
    return "Code default"


def _empty_navigation_slot(index: int) -> dict[str, object]:
    return {
        "index": index,
        "number": index + 1,
        "key": "",
        "label": "",
        "target": "",
        "position": "",
        "visible": False,
    }


def _navigation_slots(entries: object) -> list[dict[str, object]]:
    slots: list[dict[str, object]] = []
    if isinstance(entries, list):
        for index, item in enumerate(entries[:NAVIGATION_FORM_SLOTS]):
            if not isinstance(item, dict):
                continue
            slots.append(
                {
                    "index": index,
                    "number": index + 1,
                    "key": item.get("key", ""),
                    "label": item.get("label", ""),
                    "target": item.get("target", ""),
                    "position": item.get("position", ""),
                    "visible": item.get("visible") is True,
                }
            )
    while len(slots) < NAVIGATION_FORM_SLOTS:
        slots.append(_empty_navigation_slot(len(slots)))
    return slots


def _parse_navigation_form(request: HttpRequest) -> tuple[list[dict[str, object]], bool]:
    entries: list[dict[str, object]] = []
    form_state_valid = (
        len(request.POST.getlist("idempotency_key")) == 1
        and len(request.POST.getlist("expected_revision")) == 1
    )
    for index in range(NAVIGATION_FORM_SLOTS):
        keys = request.POST.getlist(f"entry-{index}-key")
        labels = request.POST.getlist(f"entry-{index}-label")
        targets = request.POST.getlist(f"entry-{index}-target")
        positions = request.POST.getlist(f"entry-{index}-position")
        visibles = request.POST.getlist(f"entry-{index}-visible")
        if any(len(values) > 1 for values in (keys, labels, targets, positions, visibles)):
            form_state_valid = False
        key = keys[0] if keys else ""
        label = labels[0] if labels else ""
        target = targets[0] if targets else ""
        position = positions[0] if positions else ""
        visible = visibles[0] == "true" if visibles else False
        if not key and not label and not target and not position and not visibles:
            continue
        parsed_position: object = position
        if position == "":
            parsed_position = None
        else:
            try:
                parsed_position = int(position)
            except (TypeError, ValueError):
                form_state_valid = False
        entries.append(
            {
                "key": key,
                "label": label,
                "target": target,
                "position": parsed_position,
                "visible": visible,
            }
        )
    return entries, form_state_valid


def _navigation_error_links(field_errors: dict[str, str]) -> list[dict[str, str]]:
    links: list[dict[str, str]] = []
    for field, message in field_errors.items():
        href = "#site-navigation-fields"
        if field.startswith("entries."):
            parts = field.split(".")
            if len(parts) >= 2 and parts[1].isdigit():
                href = f"#navigation-entry-{parts[1]}"
        links.append({"href": href, "message": message})
    return links


def _site_navigation_page_context(
    request: HttpRequest,
    *,
    submitted_entries: object | None = None,
    idempotency_key: object | None = None,
    error_message: str = "",
    field_errors: dict[str, str] | None = None,
) -> dict[str, object]:
    read_capability = CAPABILITY_REGISTRY.require("site.navigation.read")
    result = read_capability.service(context=_service_context(request))
    current_entries = result["entries"] if isinstance(result.get("entries"), list) else []
    display_entries = submitted_entries if submitted_entries is not None else current_entries
    return {
        "menu": result,
        "source_label": _navigation_source_label(result.get("source")),
        "entry_slots": _navigation_slots(display_entries),
        "target_choices": NAVIGATION_TARGETS,
        "can_write": has_studio_capability(request, "site.navigation.write"),
        "idempotency_key": idempotency_key or uuid.uuid4(),
        "error_message": error_message,
        "field_errors": field_errors or {},
        "error_links": _navigation_error_links(field_errors or {}),
        "saved": request.GET.get("saved") == "1",
        "studio_navigation": _navigation(request),
    }


@capability_required("site.navigation.read")
def site_navigation_read(request: HttpRequest) -> HttpResponse:
    try:
        context = _site_navigation_page_context(request)
    except Exception:
        return HttpResponse("Site navigation is unavailable", status=500)
    return render(request, "studio/navigation.html", context)


@capability_required("site.navigation.write")
def site_navigation_write(request: HttpRequest) -> HttpResponse:
    if not has_studio_capability(request, "site.navigation.read"):
        _audit_site_navigation_denial(request, reason="permission_denied")
        return HttpResponseForbidden("Studio access denied")

    raw_idempotency = request.POST.get("idempotency_key", "")
    safe_idempotency: object = uuid.uuid4()
    entries, form_state_valid = _parse_navigation_form(request)
    try:
        parsed_idempotency = uuid.UUID(raw_idempotency)
        if str(parsed_idempotency) != raw_idempotency:
            raise ValueError("non-canonical idempotency key")
        safe_idempotency = raw_idempotency
    except (AttributeError, TypeError, ValueError):
        form_state_valid = False
    try:
        expected_revision = int(request.POST.get("expected_revision", ""))
        if expected_revision < 0:
            raise ValueError("negative revision")
    except (TypeError, ValueError):
        form_state_valid = False
        expected_revision = -1
    if not form_state_valid:
        _audit_site_navigation_denial(request, reason="invalid_request")
        context = _site_navigation_page_context(
            request,
            submitted_entries=entries,
            idempotency_key=safe_idempotency,
            error_message="Correct the highlighted navigation entries and try again.",
            field_errors={"form": "The navigation form state is invalid."},
        )
        return render(request, "studio/navigation.html", context, status=400)

    capability = request.studio_principal.capability  # type: ignore[attr-defined]
    try:
        capability.service(
            entries=entries,
            expected_revision=expected_revision,
            source="studio",
            idempotency_key=raw_idempotency,
            actor_ref=f"user:{request.user.pk}",
            actor_id=request.user.pk,
            context=_service_context(request),
        )
    except SiteNavigationRevisionConflict:
        _audit_site_navigation_denial(request, reason="revision_conflict")
        context = _site_navigation_page_context(
            request,
            submitted_entries=entries,
            idempotency_key=raw_idempotency,
            error_message="The navigation changed in another session. Review and save again.",
            field_errors={"form": "The submitted revision is stale."},
        )
        return render(request, "studio/navigation.html", context, status=409)
    except (IdempotencyConflict, IdempotencyInProgress):
        _audit_site_navigation_denial(request, reason="idempotency_conflict")
        context = _site_navigation_page_context(
            request,
            submitted_entries=entries,
            idempotency_key=raw_idempotency,
            error_message="This save request conflicts with an earlier submission.",
            field_errors={"form": "Reload the page before trying again."},
        )
        return render(request, "studio/navigation.html", context, status=409)
    except InvalidSiteNavigation as error:
        _audit_site_navigation_denial(request, reason="invalid_request")
        context = _site_navigation_page_context(
            request,
            submitted_entries=entries,
            idempotency_key=raw_idempotency,
            error_message="Correct the highlighted navigation entries and try again.",
            field_errors=error.fields
            or {"entries": "Enter a complete valid menu of 1 to 12 entries."},
        )
        return render(request, "studio/navigation.html", context, status=400)
    except Exception:
        _audit_site_navigation_denial(request, reason="internal_error")
        return HttpResponse("Site navigation could not be saved", status=500)
    return HttpResponseRedirect(f"{reverse('studio:navigation')}?saved=1")


def site_navigation(request: HttpRequest) -> HttpResponse:
    if request.method in {"GET", "HEAD"}:
        return site_navigation_read(request)
    return site_navigation_write(request)


site_navigation.management_capability_keys = (  # type: ignore[attr-defined]
    "site.navigation.read",
    "site.navigation.write",
)
site_navigation.management_capability_views = {  # type: ignore[attr-defined]
    "GET": site_navigation_read,
    "POST": site_navigation_write,
}


def _audit_page_context(
    request: HttpRequest,
    *,
    page: AuditPage,
    filters: dict[str, str],
    export_idempotency_key: object | None = None,
    error_message: str = "",
    field_errors: dict[str, str] | None = None,
    submitted_reason: str = "",
) -> dict[str, object]:
    return {
        "audit_page": page,
        "events": tuple((event.id, present_audit_event(event)) for event in page.events),
        "filters": filters,
        "audit_export_max_rows": AUDIT_EXPORT_MAX_ROWS,
        "export_idempotency_key": export_idempotency_key or uuid.uuid4(),
        "error_message": error_message,
        "field_errors": field_errors or {},
        "submitted_reason": submitted_reason,
        "can_export": has_studio_capability(request, "studio.audit.export"),
        "studio_navigation": _navigation(request),
    }


def _sponsor_query(request: HttpRequest):
    from types import SimpleNamespace

    filters = {
        name: value
        for name in SPONSOR_FILTER_FIELDS
        if (value := request.GET.get(name, "").strip())
    }
    raw_sort = request.GET.get("sort", "").strip()
    sort = tuple(part for part in raw_sort.split(",") if part) if raw_sort else ()
    try:
        page = int(request.GET.get("page", "1"))
        page_size = int(request.GET.get("page_size", "20"))
    except ValueError as error:
        raise InvalidSponsor("page is invalid") from error
    return SimpleNamespace(page=page, page_size=page_size, sort=sort, filters=filters)


def _sponsor_form_payload(post) -> dict[str, object]:
    payload: dict[str, object] = {
        "name": post.get("name", ""),
        "url": post.get("url", ""),
        "tagline": post.get("tagline", ""),
        "description": post.get("description", ""),
        "logo_asset_key": post.get("logo_asset_key", ""),
        "featured_on_home": post.get("featured_on_home") == "true",
        "lifecycle": post.get("lifecycle", "draft"),
    }
    if "key" in post:
        payload["key"] = post.get("key", "")
    placement = (post.get("placement") or "").strip()
    if placement:
        raw_position = post.get("position", "1")
        try:
            position = int(raw_position)
        except (TypeError, ValueError):
            position = 0
        payload["assignments"] = [
            {
                "placement": placement,
                "position": position,
                "enabled": post.get("assignment_enabled") == "true",
            }
        ]
    else:
        payload["assignments"] = []
    return payload


def _sponsor_submitted(post) -> dict[str, object]:
    return {
        "key": post.get("key", ""),
        "name": post.get("name", ""),
        "url": post.get("url", ""),
        "tagline": post.get("tagline", ""),
        "description": post.get("description", ""),
        "logo_asset_key": post.get("logo_asset_key", ""),
        "featured_on_home": post.get("featured_on_home") == "true",
        "lifecycle": post.get("lifecycle", "draft"),
        "placement": post.get("placement", ""),
        "position": post.get("position", "1"),
        "assignment_enabled": post.get("assignment_enabled") == "true",
    }


def _sponsor_list_context(
    request: HttpRequest,
    *,
    submitted: dict[str, object] | None = None,
    idempotency_key: object | None = None,
    export_idempotency_key: object | None = None,
    error_message: str = "",
    field_errors: dict[str, str] | None = None,
) -> dict[str, object]:
    result = CAPABILITY_REGISTRY.require("site.sponsors.read").service(
        _sponsor_query(request),
        context=_service_context(request),
    )
    return {
        "sponsors": result["items"],
        "page": result["page"],
        "page_size": result["page_size"],
        "total_count": result["total_count"],
        "filters": request.GET,
        "placements": SPONSOR_PLACEMENTS,
        "submitted": submitted or {},
        "can_write": has_studio_capability(request, "site.sponsors.write"),
        "can_export": has_studio_capability(request, "site.sponsors.export"),
        "idempotency_key": idempotency_key or uuid.uuid4(),
        "export_idempotency_key": export_idempotency_key or uuid.uuid4(),
        "error_message": error_message,
        "field_errors": field_errors or {},
        "saved": request.GET.get("saved") == "1",
        "studio_navigation": _navigation(request),
    }


def _sponsor_detail_context(
    request: HttpRequest,
    sponsor: dict[str, object],
    *,
    submitted: dict[str, object] | None = None,
    idempotency_key: object | None = None,
    error_message: str = "",
    field_errors: dict[str, str] | None = None,
) -> dict[str, object]:
    assignments = sponsor.get("assignments")
    current = assignments[0] if isinstance(assignments, list) and assignments else {}
    defaults = {
        "name": sponsor.get("name", ""),
        "url": sponsor.get("url", ""),
        "tagline": sponsor.get("tagline", ""),
        "description": sponsor.get("description", ""),
        "logo_asset_key": sponsor.get("logo_asset_key", ""),
        "featured_on_home": bool(sponsor.get("featured_on_home", False)),
        "lifecycle": sponsor.get("lifecycle", "draft"),
        "placement": current.get("placement", "") if isinstance(current, dict) else "",
        "position": current.get("position", 1) if isinstance(current, dict) else 1,
        "assignment_enabled": (
            current.get("enabled", False) if isinstance(current, dict) else False
        ),
    }
    return {
        "sponsor": sponsor,
        "submitted": submitted or defaults,
        "placements": SPONSOR_PLACEMENTS,
        "can_write": has_studio_capability(request, "site.sponsors.update"),
        "idempotency_key": idempotency_key or uuid.uuid4(),
        "error_message": error_message,
        "field_errors": field_errors or {},
        "saved": request.GET.get("saved") == "1",
        "studio_navigation": _navigation(request),
    }


def _sponsor_error_message(error: Exception) -> tuple[str, dict[str, str], int]:
    if isinstance(error, SponsorRevisionConflict):
        return (
            "This sponsor changed in another session. Review and save again.",
            {"form": "A submitted revision is stale."},
            409,
        )
    if isinstance(error, (IdempotencyConflict, IdempotencyInProgress)):
        return (
            "This save request conflicts with an earlier submission.",
            {"form": "Reload the page before trying again."},
            409,
        )
    if isinstance(error, InvalidSponsor):
        return (
            "Correct the highlighted fields and try again.",
            error.fields or {"form": "The sponsor form is invalid."},
            400,
        )
    if isinstance(error, (TypeError, ValueError)):
        return (
            "Correct the highlighted fields and try again.",
            {"form": "The sponsor form is invalid."},
            400,
        )
    raise error


@capability_required("site.sponsors.read")
def sponsor_list_read(request: HttpRequest) -> HttpResponse:
    try:
        context = _sponsor_list_context(request)
    except Exception:
        return HttpResponse("Sponsors are unavailable", status=500)
    return render(request, "studio/sponsors.html", context)


@capability_required("site.sponsors.write")
def sponsor_list_write(request: HttpRequest) -> HttpResponse:
    if not has_studio_capability(request, "site.sponsors.read"):
        return HttpResponseForbidden("Studio access denied")
    raw_idempotency = request.POST.get("idempotency_key", "")
    try:
        parsed = uuid.UUID(raw_idempotency)
        if str(parsed) != raw_idempotency:
            raise ValueError("non-canonical idempotency key")
    except (AttributeError, TypeError, ValueError):
        context = _sponsor_list_context(
            request,
            submitted=_sponsor_submitted(request.POST),
            idempotency_key=uuid.uuid4(),
            error_message="Correct the highlighted fields and try again.",
            field_errors={"form": "The sponsor form state is invalid."},
        )
        return render(request, "studio/sponsors.html", context, status=400)
    capability = request.studio_principal.capability  # type: ignore[attr-defined]
    try:
        result = capability.service(
            payload=_sponsor_form_payload(request.POST),
            source="studio",
            idempotency_key=raw_idempotency,
            actor_ref=f"user:{request.user.pk}",
            actor_id=request.user.pk,
            context=_service_context(request),
        )
    except (
        InvalidSponsor,
        IdempotencyConflict,
        IdempotencyInProgress,
        TypeError,
        ValueError,
    ) as error:
        message, fields, status = _sponsor_error_message(error)
        context = _sponsor_list_context(
            request,
            submitted=_sponsor_submitted(request.POST),
            idempotency_key=raw_idempotency,
            error_message=message,
            field_errors=fields,
        )
        return render(request, "studio/sponsors.html", context, status=status)
    except Exception:
        return HttpResponse("Sponsors could not be saved", status=500)
    return HttpResponseRedirect(
        f"{reverse('studio:sponsor-detail', args=[result.sponsor['id']])}?saved=1"
    )


def sponsors(request: HttpRequest) -> HttpResponse:
    if request.method in {"GET", "HEAD"}:
        return sponsor_list_read(request)
    return sponsor_list_write(request)


sponsors.management_capability_keys = (  # type: ignore[attr-defined]
    "site.sponsors.read",
    "site.sponsors.write",
)
sponsors.management_capability_views = {  # type: ignore[attr-defined]
    "GET": sponsor_list_read,
    "POST": sponsor_list_write,
}


@capability_required("site.sponsors.detail")
def sponsor_detail_read(request: HttpRequest, sponsor_id: uuid.UUID) -> HttpResponse:
    capability = request.studio_principal.capability  # type: ignore[attr-defined]
    try:
        sponsor = capability.service(sponsor_id, context=_service_context(request))
    except Exception:
        return HttpResponse("Sponsor is unavailable", status=500)
    if sponsor is None:
        return HttpResponse("Sponsor unavailable", status=404)
    return render(request, "studio/sponsor_detail.html", _sponsor_detail_context(request, sponsor))


@capability_required("site.sponsors.update")
def sponsor_detail_write(request: HttpRequest, sponsor_id: uuid.UUID) -> HttpResponse:
    if not has_studio_capability(request, "site.sponsors.detail"):
        return HttpResponseForbidden("Studio access denied")
    raw_idempotency = request.POST.get("idempotency_key", "")
    try:
        parsed = uuid.UUID(raw_idempotency)
        if str(parsed) != raw_idempotency:
            raise ValueError("non-canonical idempotency key")
        expected_revision = int(request.POST.get("expected_revision", ""))
        if expected_revision < 1:
            raise ValueError("invalid revision")
    except (AttributeError, TypeError, ValueError):
        current = CAPABILITY_REGISTRY.require("site.sponsors.detail").service(
            sponsor_id,
            context=_service_context(request),
        )
        if current is None:
            return HttpResponse("Sponsor unavailable", status=404)
        context = _sponsor_detail_context(
            request,
            current,
            submitted=_sponsor_submitted(request.POST),
            idempotency_key=uuid.uuid4(),
            error_message="Correct the highlighted fields and try again.",
            field_errors={"form": "The sponsor form state is invalid."},
        )
        return render(request, "studio/sponsor_detail.html", context, status=400)
    capability = request.studio_principal.capability  # type: ignore[attr-defined]
    try:
        capability.service(
            sponsor_id=sponsor_id,
            payload=_sponsor_form_payload(request.POST),
            expected_revision=expected_revision,
            source="studio",
            idempotency_key=raw_idempotency,
            actor_ref=f"user:{request.user.pk}",
            actor_id=request.user.pk,
            context=_service_context(request),
        )
    except SponsorNotFound:
        return HttpResponse("Sponsor unavailable", status=404)
    except (
        InvalidSponsor,
        SponsorRevisionConflict,
        IdempotencyConflict,
        IdempotencyInProgress,
        TypeError,
        ValueError,
    ) as error:
        current = CAPABILITY_REGISTRY.require("site.sponsors.detail").service(
            sponsor_id,
            context=_service_context(request),
        )
        if current is None:
            return HttpResponse("Sponsor unavailable", status=404)
        message, fields, status = _sponsor_error_message(error)
        context = _sponsor_detail_context(
            request,
            current,
            submitted=_sponsor_submitted(request.POST),
            idempotency_key=raw_idempotency,
            error_message=message,
            field_errors=fields,
        )
        return render(request, "studio/sponsor_detail.html", context, status=status)
    except Exception:
        return HttpResponse("Sponsors could not be saved", status=500)
    return HttpResponseRedirect(f"{reverse('studio:sponsor-detail', args=[sponsor_id])}?saved=1")


def sponsor_detail(request: HttpRequest, sponsor_id: uuid.UUID) -> HttpResponse:
    if request.method in {"GET", "HEAD"}:
        return sponsor_detail_read(request, sponsor_id)
    return sponsor_detail_write(request, sponsor_id)


sponsor_detail.management_capability_keys = (  # type: ignore[attr-defined]
    "site.sponsors.detail",
    "site.sponsors.update",
)
sponsor_detail.management_capability_views = {  # type: ignore[attr-defined]
    "GET": sponsor_detail_read,
    "POST": sponsor_detail_write,
}


def _sponsor_lifecycle_action(
    request: HttpRequest,
    sponsor_id: uuid.UUID,
    *,
    capability_key: str,
) -> HttpResponse:
    raw_idempotency = request.POST.get("idempotency_key", "")
    try:
        parsed = uuid.UUID(raw_idempotency)
        if str(parsed) != raw_idempotency:
            raise ValueError("non-canonical idempotency key")
        expected_revision = int(request.POST.get("expected_revision", ""))
        if expected_revision < 1:
            raise ValueError("invalid revision")
    except (AttributeError, TypeError, ValueError):
        current = CAPABILITY_REGISTRY.require("site.sponsors.detail").service(
            sponsor_id,
            context=_service_context(request),
        )
        if current is None:
            return HttpResponse("Sponsor unavailable", status=404)
        context = _sponsor_detail_context(
            request,
            current,
            idempotency_key=uuid.uuid4(),
            error_message="Confirm the lifecycle change before continuing.",
            field_errors={"confirmed": "Confirm this action before continuing."},
        )
        return render(request, "studio/sponsor_detail.html", context, status=400)
    capability = request.studio_principal.capability  # type: ignore[attr-defined]
    try:
        capability.service(
            sponsor_id=sponsor_id,
            confirmed=request.POST.get("confirmed") == "true",
            expected_revision=expected_revision,
            source="studio",
            idempotency_key=raw_idempotency,
            actor_ref=f"user:{request.user.pk}",
            actor_id=request.user.pk,
            context=_service_context(request),
        )
    except SponsorNotFound:
        return HttpResponse("Sponsor unavailable", status=404)
    except (
        InvalidSponsor,
        SponsorRevisionConflict,
        IdempotencyConflict,
        IdempotencyInProgress,
        TypeError,
        ValueError,
    ) as error:
        current = CAPABILITY_REGISTRY.require("site.sponsors.detail").service(
            sponsor_id,
            context=_service_context(request),
        )
        if current is None:
            return HttpResponse("Sponsor unavailable", status=404)
        message, fields, status = _sponsor_error_message(error)
        context = _sponsor_detail_context(
            request,
            current,
            idempotency_key=raw_idempotency,
            error_message=message,
            field_errors=fields,
        )
        return render(request, "studio/sponsor_detail.html", context, status=status)
    except Exception:
        return HttpResponse("Sponsors could not be saved", status=500)
    return HttpResponseRedirect(f"{reverse('studio:sponsor-detail', args=[sponsor_id])}?saved=1")


@capability_required("site.sponsors.archive")
def sponsor_archive(request: HttpRequest, sponsor_id: uuid.UUID) -> HttpResponse:
    return _sponsor_lifecycle_action(
        request,
        sponsor_id,
        capability_key="site.sponsors.archive",
    )


@capability_required("site.sponsors.reactivate")
def sponsor_reactivate(request: HttpRequest, sponsor_id: uuid.UUID) -> HttpResponse:
    return _sponsor_lifecycle_action(
        request,
        sponsor_id,
        capability_key="site.sponsors.reactivate",
    )


@capability_required("site.sponsors.export")
def sponsor_export(request: HttpRequest) -> HttpResponse:
    raw_idempotency = request.POST.get("idempotency_key", "")
    try:
        parsed = uuid.UUID(raw_idempotency)
        if str(parsed) != raw_idempotency:
            raise ValueError("non-canonical idempotency key")
    except (AttributeError, TypeError, ValueError):
        context = _sponsor_list_context(
            request,
            export_idempotency_key=uuid.uuid4(),
            error_message="Confirm the export before continuing.",
            field_errors={"form": "The export form state is invalid."},
        )
        return render(request, "studio/sponsors.html", context, status=400)
    filters = {
        name: value
        for name in ("lifecycle", "placement")
        if (value := request.POST.get(name, "").strip())
    }
    capability = request.studio_principal.capability  # type: ignore[attr-defined]
    try:
        result = capability.service(
            confirmed=request.POST.get("confirmed") == "true",
            reason=request.POST.get("reason", ""),
            filters=filters,
            idempotency_key=raw_idempotency,
            actor_ref=f"user:{request.user.pk}",
            actor_id=request.user.pk,
            context=_service_context(request),
        )
    except (
        InvalidSponsor,
        IdempotencyConflict,
        IdempotencyInProgress,
        TypeError,
        ValueError,
    ) as error:
        message, fields, status = _sponsor_error_message(error)
        context = _sponsor_list_context(
            request,
            export_idempotency_key=raw_idempotency,
            error_message=message,
            field_errors=fields,
        )
        return render(request, "studio/sponsors.html", context, status=status)
    except Exception:
        return HttpResponse("Sponsors could not be exported", status=500)
    response = HttpResponse(result.csv, content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{result.filename}"'
    return response


@capability_required("studio.audit.browse")
def audit_list(request: HttpRequest) -> HttpResponse:
    if not _audit_fields_allowed(request):
        return HttpResponseForbidden("Studio access denied")
    principal = request.studio_principal  # type: ignore[attr-defined]
    try:
        query = parse_audit_list_query(request.GET)
        page = principal.capability.service(
            query,
            context=_service_context(request),
            actor=principal.user,
        )
    except AuditQueryError:
        return HttpResponseBadRequest("Invalid audit filter")
    return render(
        request,
        "studio/audit_list.html",
        _audit_page_context(request, page=page, filters=query.filters),
    )


@capability_required("studio.audit.export")
def audit_export(request: HttpRequest) -> HttpResponse:
    if not _audit_fields_allowed(request):
        return HttpResponseForbidden("Studio access denied")
    if not has_studio_capability(request, "studio.audit.browse"):
        return HttpResponseForbidden("Studio access denied")
    principal = request.studio_principal  # type: ignore[attr-defined]

    expected_fields = AUDIT_FILTERS | {"confirmed", "idempotency_key", "reason"}
    if set(request.POST).difference(expected_fields | {"csrfmiddlewaretoken"}) or any(
        len(request.POST.getlist(name)) != 1 for name in request.POST
    ):
        audit_capability_denial(
            request,
            capability_key="studio.audit.export",
            reason="invalid_request",
        )
        return HttpResponseBadRequest("Invalid audit export request")

    try:
        parsed_idempotency = uuid.UUID(request.POST.get("idempotency_key", ""))
        raw_idempotency = str(parsed_idempotency)
        if parsed_idempotency != uuid.UUID(raw_idempotency):
            raise ValueError("non-canonical idempotency key")
    except (AttributeError, TypeError, ValueError):
        audit_capability_denial(
            request,
            capability_key="studio.audit.export",
            reason="invalid_request",
        )
        return HttpResponseBadRequest("Invalid audit export request")

    filters = {
        name: value for name in AUDIT_FILTERS if (value := request.POST.get(name, "").strip())
    }
    browse_capability = CAPABILITY_REGISTRY.require("studio.audit.browse")
    try:
        query = AuditListQuery(filters=filters)
        page = browse_capability.service(
            query,
            context=_service_context(request),
            actor=principal.user,
        )
    except AuditQueryError:
        audit_capability_denial(
            request,
            capability_key="studio.audit.export",
            reason="invalid_filter",
            idempotency_key=raw_idempotency,
        )
        return HttpResponseBadRequest("Invalid audit filter")

    policy_key = principal.capability.high_risk_policy
    try:
        allowed = isinstance(policy_key, str) and require_high_risk_policy(policy_key).authorize(
            confirmed=request.POST.get("confirmed") == "true",
            authenticated_at=principal.session.authenticated_at,
        )
    except Exception:
        allowed = False
    if not allowed:
        audit_capability_denial(
            request,
            capability_key="studio.audit.export",
            reason="fresh_authentication_or_confirmation_denied",
            idempotency_key=raw_idempotency,
        )
        return render(
            request,
            "studio/audit_list.html",
            {
                **_audit_page_context(
                    request,
                    page=page,
                    filters=query.filters,
                    error_message="Confirm the export before continuing.",
                    field_errors={"confirmed": "Recent authentication is required."},
                    export_idempotency_key=raw_idempotency,
                    submitted_reason=request.POST.get("reason", ""),
                ),
            },
            status=403,
        )

    if page.total_count > AUDIT_EXPORT_MAX_ROWS:
        audit_capability_denial(
            request,
            capability_key="studio.audit.export",
            reason="row_bound_exceeded",
            idempotency_key=raw_idempotency,
        )
        return render(
            request,
            "studio/audit_list.html",
            _audit_page_context(
                request,
                page=page,
                filters=query.filters,
                error_message=(
                    f"Narrow the filters so the export contains at most "
                    f"{AUDIT_EXPORT_MAX_ROWS} events."
                ),
                field_errors={"form": "The selected audit snapshot exceeds its row bound."},
                export_idempotency_key=raw_idempotency,
                submitted_reason=request.POST.get("reason", ""),
            ),
            status=400,
        )

    capability = principal.capability
    try:
        result = capability.service(
            confirmed=True,
            reason=request.POST.get("reason", ""),
            filters=filters,
            idempotency_key=raw_idempotency,
            actor_ref=f"user:{principal.user.pk}",
            actor_id=principal.user.pk,
            context=_service_context(request),
        )
    except AuditExportError:
        audit_capability_denial(
            request,
            capability_key="studio.audit.export",
            reason="invalid_request",
            idempotency_key=raw_idempotency,
        )
        return render(
            request,
            "studio/audit_list.html",
            _audit_page_context(
                request,
                page=page,
                filters=query.filters,
                error_message=("The export could not be completed. Review the form and try again."),
                field_errors={"form": "The audit export request is invalid."},
                export_idempotency_key=uuid.uuid4(),
                submitted_reason=request.POST.get("reason", ""),
            ),
            status=400,
        )
    except (IdempotencyConflict, IdempotencyInProgress):
        audit_capability_denial(
            request,
            capability_key="studio.audit.export",
            reason="idempotency_conflict",
            idempotency_key=raw_idempotency,
        )
        return render(
            request,
            "studio/audit_list.html",
            {
                **_audit_page_context(
                    request,
                    page=page,
                    filters=query.filters,
                    error_message="This export conflicts with an earlier submission.",
                    field_errors={"form": "Use the new export key shown below."},
                    export_idempotency_key=uuid.uuid4(),
                    submitted_reason=request.POST.get("reason", ""),
                ),
            },
            status=409,
        )
    except (TypeError, ValueError):
        audit_capability_denial(
            request,
            capability_key="studio.audit.export",
            reason="invalid_request",
            idempotency_key=raw_idempotency,
        )
        return render(
            request,
            "studio/audit_list.html",
            {
                **_audit_page_context(
                    request,
                    page=page,
                    filters=query.filters,
                    error_message=(
                        "The export could not be completed. Review the form and try again."
                    ),
                    field_errors={"form": "The audit export request is invalid."},
                    export_idempotency_key=uuid.uuid4(),
                    submitted_reason=request.POST.get("reason", ""),
                ),
            },
            status=400,
        )
    except Exception:
        audit_capability_denial(
            request,
            capability_key="studio.audit.export",
            reason="internal_error",
            idempotency_key=raw_idempotency,
        )
        return HttpResponse("Audit events could not be exported", status=500)

    response = HttpResponse(result.csv, content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{result.filename}"'
    return response


@capability_required("studio.audit.detail")
def audit_detail(request: HttpRequest, event_id: uuid.UUID) -> HttpResponse:
    if not _audit_fields_allowed(request):
        return HttpResponseForbidden("Studio access denied")
    principal = request.studio_principal  # type: ignore[attr-defined]
    event = principal.capability.service(
        event_id,
        context=_service_context(request),
        actor=principal.user,
    )
    if event is None:
        return HttpResponse("Audit event unavailable", status=404, content_type="text/plain")
    policy = principal.capability.object_policy
    try:
        allowed = policy is not None and policy(principal.user, event) is True
    except Exception:
        allowed = False
    if not allowed:
        return HttpResponse("Audit event unavailable", status=404, content_type="text/plain")
    return render(
        request,
        "studio/audit_detail.html",
        {
            "event_id": event.id,
            "event": present_audit_event(event),
            "studio_navigation": _navigation(request),
        },
    )


@capability_required("events.identity.read")
def event_identity_list(request: HttpRequest) -> HttpResponse:
    if request.method not in {"GET", "HEAD"}:
        return HttpResponseNotAllowed(("GET", "HEAD"))
    try:
        result = list_event_identities(page=1, page_size=100)
        _audit_identity_access(request)
    except (TypeError, ValueError):
        return HttpResponse("Event identities unavailable", status=500)
    return render(
        request,
        "studio/event_identities.html",
        {"identities": result["items"], "studio_navigation": _navigation(request)},
    )


@capability_required("events.identity.detail")
def event_identity_detail(request: HttpRequest, event_id: uuid.UUID) -> HttpResponse:
    if request.method not in {"GET", "HEAD"}:
        return HttpResponseNotAllowed(("GET", "HEAD"))
    try:
        event = resolve_uuid(event_id)
        _audit_identity_access(request, event_id=event_id)
    except EventIdentityNotFound:
        return HttpResponse("Event identity unavailable", status=404)
    return _render_event_identity(request, event)


@capability_required("events.launch.send")
def event_launch(request: HttpRequest, event_id: uuid.UUID) -> HttpResponse:
    if not has_studio_capability(request, "events.identity.detail"):
        return HttpResponse("Studio access denied", status=403)
    try:
        event = resolve_uuid(event_id)
    except EventIdentityNotFound:
        return HttpResponse("Event identity unavailable", status=404)
    stream_url = request.POST.get("stream_url", "")
    try:
        expected_sequence = int(request.POST.get("sequence", ""))
    except ValueError:
        return _render_event_identity(
            request,
            event,
            stream_url=stream_url,
            error="Reload the event and try again.",
            status=400,
        )
    try:
        result = launch_event(
            event_id,
            stream_url,
            expected_sequence=expected_sequence,
            context=ServiceContext.from_current(actor_ref=f"staff:{request.user.pk}"),
        )
    except EventAdminError as exc:
        event.refresh_from_db()
        return _render_event_identity(
            request, event, stream_url=stream_url, error=str(exc), status=exc.status
        )
    event.refresh_from_db()
    return _render_event_identity(request, event, launch_result=result)


@capability_required("events.livestream.read")
def event_livestream_read(request: HttpRequest, event_id: uuid.UUID) -> HttpResponse:
    location = reverse("studio:event-identity-detail", kwargs={"event_id": event_id})
    return HttpResponseRedirect(f"{location}#event-livestream-heading")


@capability_required("events.livestream.write")
def event_livestream(request: HttpRequest, event_id: uuid.UUID) -> HttpResponse:
    """Switch an event's automation to manual, or resume it (the Card owns the opt-in)."""
    return _livestream_command(request, event_id, "events.livestream.write")


@capability_required("events.livestream.retry")
def event_livestream_retry(request: HttpRequest, event_id: uuid.UUID) -> HttpResponse:
    return _livestream_command(request, event_id, "events.livestream.retry")


def _livestream_command(request: HttpRequest, event_id: uuid.UUID, key: str) -> HttpResponse:
    from event_livestream.services import LivestreamError

    if not has_studio_capability(request, "events.identity.detail"):
        return HttpResponse("Studio access denied", status=403)
    try:
        event = resolve_uuid(event_id)
    except EventIdentityNotFound:
        return HttpResponse("Event identity unavailable", status=404)
    payload: dict[str, Any] = {}
    if key == "events.livestream.write":
        mode = request.POST.get("mode", "")
        if mode not in {"auto", "manual"}:
            return _render_event_identity(
                request, event, livestream_error="Choose manual or automatic.", status=400
            )
        payload = {"mode": mode}
    try:
        CAPABILITY_REGISTRY.require(key).service(
            payload,
            event_id=event_id,
            context=ServiceContext.from_current(actor_ref=f"staff:{request.user.pk}"),
        )
    except LivestreamError as exc:
        return _render_event_identity(request, event, livestream_error=str(exc), status=exc.status)
    location = reverse("studio:event-identity-detail", kwargs={"event_id": event_id})
    return HttpResponseRedirect(f"{location}#event-livestream-heading")


def _livestream_panel(request: HttpRequest, event: Event) -> dict[str, Any] | None:
    from event_livestream.models import EventLivestream
    from event_livestream.services import serialize

    if not has_studio_capability(request, "events.livestream.read"):
        return None
    row = EventLivestream.objects.select_related("event").filter(event=event).first()
    if row is None or (
        row.mode == EventLivestream.Mode.OFF and row.state == EventLivestream.State.OFF
    ):
        # Nothing opted in from the DataOps Card: keep the page free of an empty panel.
        return None
    data = serialize(row)
    can_write = has_studio_capability(request, "events.livestream.write")
    data["tone"] = {
        "live": "live",
        "sent": "live",
        "prepared": "open",
        "starting": "open",
        "waiting": "open",
    }.get(data["state"], "wait")
    data["state_label"] = {
        "waiting": "Scheduled",
        "sent": "Went live, attendees emailed",
        "manual": "Manual",
    }.get(data["state"], data["state_label"])
    if data["notice_sent"] and data["state"] in {"prepared", "starting"}:
        data["state_label"] = "Link emailed"
    data["tone"] = "mint" if data["state"] == "manual" else data["tone"]
    data["can_retry"] = data["state"] == "failed" and has_studio_capability(
        request, "events.livestream.retry"
    )
    data["can_manual"] = can_write and data["mode"] == "auto" and data["state"] != "sent"
    data["can_resume"] = (
        can_write
        and data["mode"] == "manual"
        and bool(data["zoom_meeting_id"])
        and data["state"] != "sent"
    )
    try:
        zone = ZoneInfo(event.timezone)
    except (ValueError, ZoneInfoNotFoundError):
        zone = ZoneInfo(DEFAULT_TIMEZONE)
    prepare = (event.start_datetime - timedelta(minutes=60)).astimezone(zone)
    data["prepare_when"] = prepare
    data["prepare_label"] = f"{prepare:%a %-d %b, %H:%M} {prepare.tzname()}"
    return data


def _render_event_identity(
    request: HttpRequest,
    event: Event,
    *,
    stream_url: str | None = None,
    launch_result: LaunchResult | None = None,
    error: str = "",
    livestream_error: str = "",
    status: int = 200,
) -> HttpResponse:
    identity = serialize_event_identity(event)
    try:
        zone = ZoneInfo(event.timezone)
    except (ValueError, ZoneInfoNotFoundError):
        zone = ZoneInfo(DEFAULT_TIMEZONE)
    can_launch = launch_available(event) and has_studio_capability(request, "events.launch.send")
    return render(
        request,
        "studio/event_identity_detail.html",
        {
            "identity": identity,
            "studio_navigation": _navigation(request),
            "picture": _event_picture_panel(request, event.content_id, identity),
            "event": event,
            "event_when": event_when(event, zone),
            "can_launch": can_launch,
            "can_manage_qna": has_studio_capability(request, "events.qna.read"),
            "stream_url": youtube_stream_url(event.location) if stream_url is None else stream_url,
            "launch_result": launch_result,
            "launch_error": error,
            "livestream": _livestream_panel(request, event),
            "livestream_error": livestream_error,
        },
        status=status,
    )


def _event_picture_panel(
    request: HttpRequest, event_id: uuid.UUID, identity: dict[str, Any]
) -> dict[str, Any]:
    """The stored link preview and the actions available to this staff member."""

    public_id = identity.get("public_id")
    can_manage = has_studio_capability(request, "events.manage.pictures")
    can_generate = public_id is not None and can_manage
    can_download_access = has_studio_capability(request, "events.identity.detail")
    can_download = (
        public_id is not None
        and can_download_access
        and published_picture_record(event_id) is not None
    )
    status = request.GET.get("picture", "")
    has_preview = public_id is not None and (
        EventOperatorConfig.objects.filter(event__content_id=event_id)
        .exclude(banner_object_key="")
        .exists()
    )
    return {
        "can_manage": can_manage,
        "can_generate": can_generate,
        "can_download_access": can_download_access,
        "can_download": can_download,
        "image_path": f"/events/{public_id}/banner" if has_preview else "",
        "status": status,
    }


def credential_list(request: HttpRequest) -> HttpResponse:
    capability_key = (
        "management.credentials.create"
        if request.method == "POST"
        else "management.credentials.list"
    )
    if request.method not in {"GET", "HEAD", "POST"}:
        return HttpResponseNotAllowed(("GET", "HEAD", "POST"))
    selected = _credential_actor(request, capability_key)
    if isinstance(selected, HttpResponse):
        return selected
    actor = selected
    if request.method != "POST":
        return _render_credentials(request, actor)
    capability = actor.capability
    if not _credential_confirmation(actor, request.POST.get("confirmed") == "true"):
        _audit_credential_denial(request, actor, reason="confirmation_missing")
        return _render_credentials(
            request,
            actor,
            error_message="Confirm credential creation before continuing.",
            status=400,
        )
    scopes = request.POST.getlist("scopes")
    if not scopes or len(scopes) > 64 or any(not is_known_scope(scope) for scope in scopes):
        _audit_credential_denial(request, actor, reason="scope_invalid")
        return _render_credentials(
            request,
            actor,
            error_message="Choose one or more available scopes.",
            status=400,
        )
    try:
        target_id = uuid.UUID(request.POST.get("target_principal_id", ""))
        expires_at = datetime.fromisoformat(request.POST.get("expires_at", ""))
        if not timezone.is_aware(expires_at):
            raise ValueError
        result = capability.service(
            actor_principal=actor.principal,
            target_principal_id=target_id,
            name=request.POST.get("name", ""),
            scopes=scopes,
            expires_at=expires_at,
            idempotency_key=request.POST.get("idempotency_key", ""),
            actor_permission=capability.django_permission,
            created_by=actor.principal.user,
        )
    except SecretUnavailableOnReplay:
        _audit_credential_denial(request, actor, reason="secret_unavailable_on_replay")
        return _render_credentials(
            request,
            actor,
            error_message=(
                "This request was already completed. The one-time credential is no longer "
                "available; rotate it to issue a new secret."
            ),
            status=409,
        )
    except Exception:
        _audit_credential_denial(request, actor, reason="invalid_request")
        return _render_credentials(
            request,
            actor,
            error_message="The credential could not be created.",
            status=400,
        )
    return _render_credentials(
        request,
        actor,
        raw_token=str(result.response["token"]),
        notice="Credential created. Copy it now; it will not be shown again.",
        status=201,
    )


def credential_rotate(request: HttpRequest, credential_id: uuid.UUID) -> HttpResponse:
    if request.method != "POST":
        return HttpResponseNotAllowed(("POST",))
    selected = _credential_actor(request, "management.credentials.rotate")
    if isinstance(selected, HttpResponse):
        return selected
    actor = selected
    capability = actor.capability
    if not _credential_confirmation(actor, request.POST.get("confirmed") == "true"):
        _audit_credential_denial(request, actor, reason="confirmation_missing")
        return _render_credentials(
            request,
            actor,
            error_message="Confirm credential rotation before continuing.",
            status=400,
        )
    try:
        expected_revision = int(request.POST.get("expected_revision", "0"))
        overlap_seconds = int(request.POST.get("overlap_seconds", "0"))
        if overlap_seconds not in {0, 300, 3600}:
            raise ValueError
        result = capability.service(
            actor_principal=actor.principal,
            credential_id=credential_id,
            expected_revision=expected_revision,
            idempotency_key=request.POST.get("idempotency_key", ""),
            actor_permission=capability.django_permission,
            overlap=timedelta(seconds=overlap_seconds),
            created_by=actor.principal.user,
        )
    except SecretUnavailableOnReplay:
        _audit_credential_denial(request, actor, reason="secret_unavailable_on_replay")
        return _render_credentials(
            request,
            actor,
            error_message=(
                "This rotation was already completed. The one-time credential is no longer "
                "available; rotate the active successor with a new request."
            ),
            status=409,
        )
    except Exception:
        _audit_credential_denial(request, actor, reason="state_conflict")
        return _render_credentials(
            request,
            actor,
            error_message="The credential could not be rotated. Refresh and try again.",
            status=409,
        )
    return _render_credentials(
        request,
        actor,
        raw_token=str(result.response["token"]),
        notice="Credential rotated. Copy the successor now; it will not be shown again.",
        status=201,
    )


def credential_revoke(request: HttpRequest, credential_id: uuid.UUID) -> HttpResponse:
    if request.method != "POST":
        return HttpResponseNotAllowed(("POST",))
    selected = _credential_actor(request, "management.credentials.revoke")
    if isinstance(selected, HttpResponse):
        return selected
    actor = selected
    capability = actor.capability
    if not _credential_confirmation(actor, request.POST.get("confirmed") == "true"):
        _audit_credential_denial(request, actor, reason="confirmation_missing")
        return _render_credentials(
            request,
            actor,
            error_message="Confirm credential revocation before continuing.",
            status=400,
        )
    try:
        capability.service(
            actor_principal=actor.principal,
            credential_id=credential_id,
            expected_revision=int(request.POST.get("expected_revision", "0")),
            idempotency_key=request.POST.get("idempotency_key", ""),
            actor_permission=capability.django_permission,
        )
    except Exception:
        _audit_credential_denial(request, actor, reason="state_conflict")
        return _render_credentials(
            request,
            actor,
            error_message="The credential could not be revoked. Refresh and try again.",
            status=409,
        )
    return _render_credentials(
        request,
        actor,
        notice="Credential revoked. It can no longer authenticate.",
    )
