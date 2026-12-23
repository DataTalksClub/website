from __future__ import annotations

import re
import unicodedata
from functools import wraps
from urllib.parse import quote, unquote, urlencode, urlsplit, urlunsplit

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.http import HttpResponseForbidden
from django.urls import reverse
from django.urls.exceptions import NoReverseMatch

from accounts.course_operator_scope import (
    GLOBAL_COURSE_STUDIO_GROUPS,
    has_any_course_operator_scope,
    is_global_course_operator,
)
from accounts.identity_resolution import identity_state_eligible
from accounts.studio_authorization import has_explicit_permission
from accounts.studio_roles import STUDIO_ACCESS

SAFE_ACCOUNT_DESTINATION = "/"
MAX_NEXT_LENGTH = 4096
MAX_PERCENT_DECODE_ROUNDS = 3
_ACCOUNT_TRANSITION_PATHS = frozenset(
    {
        "/accounts/continue/",
        "/accounts/login/",
        "/accounts/logout/",
        "/auth/logout/",
    }
)
_RECIPIENT_PRIVATE_ROUTE_NAMES = frozenset(
    {
        "relay-public-unsubscribe",
        "relay-tracking-click",
        "relay-tracking-open",
    }
)
_PERCENT_ESCAPE = re.compile(r"%[0-9a-fA-F]{2}")
_MALFORMED_PERCENT = re.compile(r"%(?![0-9a-fA-F]{2})")
_URI_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_PATH_SAFE = "/:@-._~!$&'()*+,;="
_QUERY_SAFE = "!$&'()*+,-./:;=?@_%~"
_FRAGMENT_SAFE = "!$&'()*+,-./:;=?@_%~"


class _UnsafeNext(ValueError):
    pass


def _contains_control(value: str) -> bool:
    return any(unicodedata.category(character) == "Cc" for character in value)


def _bounded_percent_decode(value: str) -> str:
    if _MALFORMED_PERCENT.search(value):
        raise _UnsafeNext("malformed percent escape")
    decoded = value
    for _round in range(MAX_PERCENT_DECODE_ROUNDS):
        if _PERCENT_ESCAPE.search(decoded) is None:
            return decoded
        try:
            updated = unquote(decoded, errors="strict")
        except UnicodeDecodeError as error:
            raise _UnsafeNext("invalid percent encoding") from error
        if _contains_control(updated):
            raise _UnsafeNext("encoded control character")
        if updated == decoded:
            return decoded
        decoded = updated
    if _PERCENT_ESCAPE.search(decoded) is not None:
        raise _UnsafeNext("percent encoding exceeds decode bound")
    return decoded


def _normalize_absolute_path(path: str) -> str:
    path = path.replace("\\", "/")
    if not path.startswith("/") or path.startswith("//"):
        raise _UnsafeNext("path is not a local absolute path")
    trailing_slash = path.endswith(("/", "/.", "/.."))
    segments: list[str] = []
    for segment in path.split("/"):
        if not segment or segment == ".":
            continue
        if segment == "..":
            if segments:
                segments.pop()
            continue
        segments.append(segment)
    normalized = f"/{'/'.join(segments)}"
    if trailing_slash and normalized != "/":
        normalized = f"{normalized}/"
    return normalized


def _resolve_path(*, request_path: str, candidate_path: str) -> str:
    decoded_candidate = _bounded_percent_decode(candidate_path).replace("\\", "/")
    if decoded_candidate.startswith("//"):
        raise _UnsafeNext("protocol-relative target")
    if not decoded_candidate.startswith("/") and _URI_SCHEME.match(decoded_candidate):
        raise _UnsafeNext("scheme-like relative target")
    normalized_request = _normalize_absolute_path(_bounded_percent_decode(request_path))
    if decoded_candidate.startswith("/"):
        combined = decoded_candidate
    else:
        if normalized_request.endswith("/"):
            base_directory = normalized_request
        else:
            base_directory = normalized_request.rpartition("/")[0] or "/"
            if not base_directory.endswith("/"):
                base_directory = f"{base_directory}/"
        combined = f"{base_directory}{decoded_candidate}"
    return _normalize_absolute_path(combined)


def _canonical_local_target(request, candidate: str) -> str:
    if not isinstance(candidate, str) or not candidate:
        raise _UnsafeNext("empty target")
    if len(candidate.encode("utf-8")) > MAX_NEXT_LENGTH:
        raise _UnsafeNext("target is too long")
    if candidate != candidate.strip() or _contains_control(candidate):
        raise _UnsafeNext("target contains unsafe whitespace")

    reference = candidate.replace("\\", "/")
    if reference.startswith("//"):
        raise _UnsafeNext("protocol-relative target")
    try:
        parsed = urlsplit(reference)
    except ValueError as error:
        raise _UnsafeNext("malformed target") from error
    if parsed.scheme or parsed.netloc:
        raise _UnsafeNext("absolute target")

    normalized_path = _resolve_path(
        request_path=request.path,
        candidate_path=parsed.path,
    )
    _bounded_percent_decode(parsed.query)
    _bounded_percent_decode(parsed.fragment)
    return urlunsplit(
        (
            "",
            "",
            quote(normalized_path, safe=_PATH_SAFE),
            quote(parsed.query, safe=_QUERY_SAFE),
            quote(parsed.fragment, safe=_FRAGMENT_SAFE),
        )
    )


def _is_account_transition_path(path: str) -> bool:
    normalized = path if path.endswith("/") else f"{path}/"
    if normalized in _ACCOUNT_TRANSITION_PATHS:
        return True
    return bool(
        normalized.startswith("/accounts/")
        and (normalized.endswith("/login/") or normalized.endswith("/callback/"))
    )


def safe_next_path(request) -> str:
    # A response marked recipient-private is scoped to one person and its URL may
    # carry the opaque token that identifies them (Relay's unsubscribe and
    # tracking links do).  Echoing that URL back as a sign-in return target would
    # put the token into the page, the referrer, and the login flow.
    resolver_match = getattr(request, "resolver_match", None)
    route_name = getattr(resolver_match, "url_name", None)
    if (
        getattr(request, "private_response_required", False)
        or route_name in _RECIPIENT_PRIVATE_ROUTE_NAMES
    ):
        return SAFE_ACCOUNT_DESTINATION
    candidate = request.GET.get("next", "")
    if not candidate:
        if request.path == "/":
            return SAFE_ACCOUNT_DESTINATION
        candidate = request.path
    try:
        canonical_target = _canonical_local_target(request, candidate)
    except (TypeError, UnicodeError, _UnsafeNext):
        return SAFE_ACCOUNT_DESTINATION
    candidate_path = urlsplit(canonical_target).path
    request_path = _normalize_absolute_path(request.path)
    if _is_account_transition_path(candidate_path):
        return SAFE_ACCOUNT_DESTINATION
    if candidate_path == request_path and _is_account_transition_path(request_path):
        return SAFE_ACCOUNT_DESTINATION
    return canonical_target


def request_uses_canonical_account_host(request) -> bool:
    canonical_host = urlsplit(settings.ACCOUNT_CANONICAL_ORIGIN).netloc
    return bool(canonical_host and canonical_host.casefold() == request.get_host().casefold())


def login_url_for_path(path: str) -> str:
    try:
        login_path = reverse("login")
    except NoReverseMatch:
        login_path = str(settings.LOGIN_URL)
    return f"{login_path}?{urlencode({'next': path})}"


_COURSE_STUDIO_GROUP_NAMES = GLOBAL_COURSE_STUDIO_GROUPS
_STUDIO_NAV_MEMO_PREFIX = "accounts.navigation.studio_flags:"


def _studio_navigation_flags(user) -> tuple[bool, bool]:
    authenticated = bool(
        user is not None
        and getattr(user, "is_authenticated", False)
        and getattr(user, "is_active", False)
    )
    if not (authenticated and getattr(user, "is_staff", False)):
        return (False, False)

    from django.contrib.auth import get_user_model

    user_model = get_user_model()
    user_pk = getattr(user, "pk", None)
    if not isinstance(user, user_model) or user_pk is None:
        can_studio = bool(has_explicit_permission(user, STUDIO_ACCESS))
        if not can_studio:
            return (False, False)
        group_names = set(user.groups.values_list("name", flat=True))
        return (True, bool(group_names.intersection(_COURSE_STUDIO_GROUP_NAMES)))

    from core.db_router import request_has_written
    from core.request_cache import current_memo

    memo = current_memo()
    memo_key = f"{_STUDIO_NAV_MEMO_PREFIX}{user_pk}"
    if memo is not None and not request_has_written():
        cached = memo.get(memo_key)
        if isinstance(cached, tuple) and len(cached) == 2:
            return cached
        # Residual tail t4449u: the authorize path already loaded the full
        # explicit permission set (one OR query) for this request. Reusing it
        # for the STUDIO_ACCESS half of these flags avoids repeating its
        # direct/group EXISTS JOINs here; only the course-group / scope half
        # still needs a row. When the set is not memoized (public pages that
        # never authorize), fall through to the single annotated query below
        # so non-Studio traffic pays no extra round trip.
        permission_set = memo.get(("accounts.studio_authorization", "permissions", user_pk))
        if isinstance(permission_set, frozenset):
            if STUDIO_ACCESS not in permission_set:
                has_scope = has_any_course_operator_scope(user)
                flags = (has_scope, has_scope)
                memo[memo_key] = flags
                return flags
            from django.contrib.auth.models import Group as _Group
            from django.db.models import Exists as _Exists
            from django.db.models import OuterRef as _OuterRef

            from courses.models import CourseOperatorScope as _Scope

            course_row = (
                user_model._default_manager.filter(pk=user_pk)
                .order_by()
                .annotate(
                    _course_group=_Exists(
                        _Group.objects.filter(
                            user=_OuterRef("pk"), name__in=_COURSE_STUDIO_GROUP_NAMES
                        )
                    ),
                    _course_scope=_Exists(_Scope.objects.filter(user=_OuterRef("pk"))),
                )
                .values_list("_course_group", "_course_scope")
                .first()
            )
            has_course = bool(
                course_row and (course_row[0] or (course_row[1] and identity_state_eligible(user)))
            )
            if course_row and not course_row[1]:
                memo[("accounts.course_operator_scope", "course_ids", user_pk)] = frozenset()
            flags = (True, has_course)
            memo[memo_key] = flags
            return flags

    from django.contrib.auth.models import Group, Permission
    from django.db.models import Exists, OuterRef

    from courses.models import CourseOperatorScope

    app_label, codename = STUDIO_ACCESS.split(".", 1)
    direct_perm = Permission.objects.filter(
        user=OuterRef("pk"),
        content_type__app_label=app_label,
        codename=codename,
    )
    group_perm = Group.objects.filter(
        user=OuterRef("pk"),
        permissions__content_type__app_label=app_label,
        permissions__codename=codename,
    )
    course_group = Group.objects.filter(
        user=OuterRef("pk"),
        name__in=_COURSE_STUDIO_GROUP_NAMES,
    )
    course_scope = CourseOperatorScope.objects.filter(user=OuterRef("pk"))
    row = (
        user_model._default_manager.filter(pk=user_pk)
        .order_by()
        .annotate(
            _direct_studio=Exists(direct_perm),
            _group_studio=Exists(group_perm),
            _course_group=Exists(course_group),
            _course_scope=Exists(course_scope),
        )
        .values_list("_direct_studio", "_group_studio", "_course_group", "_course_scope")
        .first()
    )
    if row is None:
        flags = (False, False)
    else:
        if memo is not None and not row[3]:
            memo[("accounts.course_operator_scope", "course_ids", user_pk)] = frozenset()
        has_scope = bool(row[3]) and bool(identity_state_eligible(user))
        can_studio = bool(row[0] or row[1] or has_scope)
        can_course_studio = bool(((row[0] or row[1]) and row[2]) or has_scope)
        flags = (can_studio, can_course_studio)
    if memo is not None and not request_has_written():
        memo[memo_key] = flags
    return flags


def can_access_studio(user) -> bool:
    return _studio_navigation_flags(user)[0]


def can_access_course_studio(user) -> bool:
    return _studio_navigation_flags(user)[1]


COURSE_STUDIO_DENIED_MESSAGE = (
    "Studio access denied: this account does not have the site admin or course operator role."
)


def course_studio_required(view):
    """Gate a view on the course Studio roles without a sign-in loop.

    Only an anonymous visitor is sent to sign in.  A signed-in account that
    lacks the role gets a 403: sending it to the login page would bounce it
    straight back here (the login view forwards an authenticated user to
    ``next``) and the browser would stop with "too many redirects".
    """

    @wraps(view)
    def wrapped(request, *args, **kwargs):
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            return redirect_to_login(request.get_full_path(), settings.LOGIN_URL)
        if not can_access_course_studio(user):
            return HttpResponseForbidden(COURSE_STUDIO_DENIED_MESSAGE)
        return view(request, *args, **kwargs)

    return wrapped


def global_course_studio_required(view):
    """Gate a platform-wide Studio view on global site_admin/course_operator roles."""

    @wraps(view)
    def wrapped(request, *args, **kwargs):
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            return redirect_to_login(request.get_full_path(), settings.LOGIN_URL)
        if not is_global_course_operator(user):
            return HttpResponseForbidden(COURSE_STUDIO_DENIED_MESSAGE)
        return view(request, *args, **kwargs)

    return wrapped


def account_navigation(request):
    user = getattr(request, "user", None)
    can_studio, can_course_studio = _studio_navigation_flags(user)
    return {
        "account_login_url": login_url_for_path(safe_next_path(request)),
        "can_access_studio": can_studio,
        "can_access_course_studio": can_course_studio,
    }
