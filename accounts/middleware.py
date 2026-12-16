from __future__ import annotations

from collections.abc import Callable
from functools import lru_cache

from django.contrib.auth import HASH_SESSION_KEY, SESSION_KEY
from django.contrib.auth.models import AnonymousUser
from django.http import HttpRequest, HttpResponse
from django.urls import NoReverseMatch, Resolver404, resolve, reverse

from accounts.identity_resolution import (
    identity_state_eligible,
    resolve_durable_user,
)
from accounts_ext.models import IdentityState, identity_state_of
from course_management.observability import record_event


class DurableAccountSessionMiddleware:
    """Resolve a reviewed absorbed ID without flushing unrelated sessions.

    Identity-state eligibility is rechecked on every request (audit BE-08):
    quarantine is an immediate containment control, so a session whose owner
    becomes quarantined is flushed here, not merely blocked at the next login.
    A disabled account keeps Django's own separate inactive-session denial.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        user = getattr(request, "user", None)
        if user is None or not _session_user_authenticated(request):
            return self.get_response(request)
        if identity_state_of(user) == IdentityState.States.ABSORBED:
            source_user_id = user.pk
            survivor = resolve_durable_user(user)
            if survivor is None or not survivor.is_active:
                request.session.flush()
                request.user = AnonymousUser()
                record_event(
                    "auth.session_failure",
                    request=request,
                    properties={"reason": "absorbed_identity_unresolved"},
                )
            else:
                request.session[SESSION_KEY] = str(survivor.pk)
                request.session[HASH_SESSION_KEY] = survivor.get_session_auth_hash()
                request.user = survivor
                request._cached_user = survivor  # type: ignore[attr-defined]
                _record_session_rebound(
                    source_user_id=source_user_id,
                    survivor_user_id=survivor.pk,
                )
                record_event(
                    "auth.session_rebound",
                    request=request,
                    user=survivor,
                    properties={"account_created": False},
                )
        elif not identity_state_eligible(user):
            source_user_id = user.pk
            request.session.flush()
            request.user = AnonymousUser()
            if hasattr(request, "_cached_user"):
                del request._cached_user  # type: ignore[attr-defined]
            record_event(
                "auth.session_failure",
                request=request,
                properties={
                    "reason": "identity_quarantined",
                    "source_user_id": source_user_id,
                },
            )
        return self.get_response(request)


def _session_user_authenticated(request: HttpRequest) -> bool:
    """Resolve the lazy user with the member fields the requested view will read."""

    if hasattr(request, "_cached_user"):
        return bool(request.user.is_authenticated)
    homework = (
        request.method == "GET"
        and request.path_info.startswith("/courses/")
        and request.path_info.endswith("/homework")
    )
    if not homework and (
        request.method != "POST"
        or not request.path_info.startswith(
            ("/onboarding/", "/courses/register/", "/api/homework-drafts/")
        )
    ):
        return bool(request.user.is_authenticated)
    try:
        match = resolve(request.path_info, getattr(request, "urlconf", None))
    except Resolver404:
        return bool(request.user.is_authenticated)
    if match.view_name in {
        "embedded_homework_answer",
        "onboarding:confirm",
        "shared_module_homework",
    }:
        from accounts.backends import session_member_candidate
        from accounts.session_store import SessionStore

        session = request.session
        if isinstance(session, SessionStore):
            token = session_member_candidate.set(
                # Confirmation reads the intent owner's profile with the token.
                # The browser principal may be a different person.
                session.load_session_member(
                    lean=match.view_name in {"embedded_homework_answer", "onboarding:confirm"}
                )
            )
            try:
                return bool(request.user.is_authenticated)
            finally:
                session_member_candidate.reset(token)
        return bool(request.user.is_authenticated)
    if match.view_name == "registration_campaign":
        # The course POST also reads member_state before taking a seat or
        # carrying the answers to onboarding. Include the newsletter history
        # because the user's preference isn't known until this lookup.
        return _resolve_member(request, match.kwargs["campaign_slug"], True)
    if match.view_name != "onboarding:start":
        return bool(request.user.is_authenticated)

    from onboarding.entry import carried
    from onboarding.registry import get_handler

    action = match.kwargs["action"]
    handler = get_handler(action)
    if handler is None:
        return bool(request.user.is_authenticated)
    carry = carried(request, action)
    if handler.requires_context and carry is None:
        return bool(request.user.is_authenticated)
    campaign = ((carry or {}).get("context") or {}).get("campaign") if action == "course" else None
    newsletter_offer = not handler.newsletter_is_action and (carry or {}).get("newsletter") is None
    return _resolve_member(
        request, campaign if isinstance(campaign, str) else "", newsletter_offer, verify_mail=True
    )


def _resolve_member(
    request: HttpRequest, campaign: str, newsletter_offer: bool, *, verify_mail: bool = False
) -> bool:
    from accounts.backends import action_post_member_scope

    token = action_post_member_scope.set((campaign, newsletter_offer, verify_mail))
    try:
        return bool(request.user.is_authenticated)
    finally:
        action_post_member_scope.reset(token)


def _record_session_rebound(*, source_user_id: int, survivor_user_id: int) -> None:
    from core.audit import AuditWriteContext, record_audit_event
    from core.models import AuditEvent

    record_audit_event(
        action="accounts.identity.session_rebound",
        target_type="accounts.identity",
        outcome=AuditEvent.Outcome.SUCCEEDED,
        context=AuditWriteContext(
            actor_id=survivor_user_id,
            actor_ref=f"user:{survivor_user_id}",
        ),
        changes={"session_owner": "resolved_survivor"},
        metadata={
            "source_user_id": source_user_id,
            "survivor_user_id": survivor_user_id,
        },
    )


class PassiveTimezoneRejectionMiddleware:
    """Answer a passive save of a rejected browser zone before any database work.

    Sits before ``ReadReplicaMiddleware`` and the session middleware: the
    signed-in page script posts the detected zone on its own, and resolving
    the session and user for a zone the server will not store anyway cost
    primary statements whenever the visitor carried a read-your-own-writes
    pin (intake 3503a4c2).  Every other request passes through untouched
    after one path comparison.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if request.method == "POST" and request.path_info == _timezone_preference_path(request):
            from accounts.views.timezone import passive_rejection_response

            ignored = passive_rejection_response(request)
            if ignored is not None:
                return ignored
        return self.get_response(request)


@lru_cache(maxsize=8)
def _cached_timezone_preference_path(urlconf: str | None) -> str | None:
    try:
        return reverse("update_timezone_preference", urlconf=urlconf)
    except NoReverseMatch:
        # A URL configuration without the route (some test fixtures).
        return None


def _timezone_preference_path(request: HttpRequest) -> str | None:
    urlconf = getattr(request, "urlconf", None)
    if urlconf is None or isinstance(urlconf, str):
        return _cached_timezone_preference_path(urlconf)
    try:
        return reverse("update_timezone_preference", urlconf=urlconf)
    except NoReverseMatch:
        return None
