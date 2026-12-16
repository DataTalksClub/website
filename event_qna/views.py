"""Public Event-linked Q&A adapters."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from hashlib import sha256
from time import time
from typing import Any

from community_base.kernel.access import LEVEL_LABELS, can_access
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import RequestDataTooBig
from django.db import DEFAULT_DB_ALIAS, connection, router
from django.db.models import Exists, OuterRef
from django.http import (
    HttpRequest,
    HttpResponse,
    HttpResponseRedirect,
    JsonResponse,
    UnreadablePostError,
)
from django.shortcuts import render
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_safe

from accounts.studio_authorization import (
    StudioAuthenticationRequired,
    StudioAuthorizationDenied,
    authorize_studio_request,
)
from accounts.studio_recovery import staff_session_renewal
from accounts.studio_sessions import session_reference
from core.audit import AuditWriteContext
from core.cache_policy import PUBLIC_SHORT_CACHE_CONTROL
from core.db_router import READ_YOUR_OWN_WRITES_COOKIE
from core.models import RevisionConflict
from event_registrants.models import EventCohort
from events.cohorts import (
    can_attend_qna,
    cohort_entry,
    cohort_link,
    resolve_qna_room,
    shared_room_redirect,
)
from events.lifecycle import PUBLISHED_STATUSES
from management_registry import CAPABILITY_REGISTRY
from studio.auth import audit_capability_denial

from . import qr, realtime, security, services
from .errors import QnaError, QnaRateLimited

_PUBLIC_RATE_LIMIT = 2000
_PUBLIC_RATE_WINDOW = 300
# Query validator fallback for conditional polls. The public edge (CloudFront)
# strips If-None-Match/If-Modified-Since whenever it forwards cookies, so the
# header conditional never reaches the origin through datatalks.club while the
# participant cookie (which the per-reader ETag varies on) must keep flowing.
# Query strings do reach the origin, so the room script sends its held ETag
# both as If-None-Match and as ?known_etag=: direct/edge-function traffic keeps
# using the header, edge traffic falls back to the query value. The value is a
# validator only: it never joins the ETag computation and is never reflected.
_KNOWN_ETAG_PARAM = "known_etag"
_POLL_QUERY_PARAMS = frozenset({"sort", "status", _KNOWN_ETAG_PARAM})
# API requests need identity and access policy, not the event page. Load
# the whole room for moderation and state changes without a deferred read.
_API_EVENT_FIELDS = (
    "public_id",
    "slug",
    "status",
    "required_level",
    "event_series__required_level",
    "cohort_link",
    "qna_session",
)


def _private(response: HttpResponse) -> HttpResponse:
    response["Cache-Control"] = "private, no-store"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


def _json_error(error: QnaError | RevisionConflict) -> HttpResponse:
    if isinstance(error, RevisionConflict):
        # EVT-08: a concurrent session write lost the optimistic CAS.  The
        # client's copy is stale, not forbidden: a bounded safe 409 with a
        # retry cue replaces what used to be an unhandled exception.  The
        # envelope carries no revision numbers or session detail.
        response = JsonResponse(
            {
                "error": {
                    "code": "revision_conflict",
                    "message": "The session just changed; refresh and try again.",
                }
            },
            status=409,
        )
        response["Retry-After"] = "1"
        return _private(response)
    response = JsonResponse(
        {"error": {"code": error.code, "message": error.message}},
        status=error.status,
    )
    if error.status == 429:
        response["Retry-After"] = getattr(error, "retry_after", "60")
    return _private(response)


def _body(request: HttpRequest) -> dict[str, Any]:
    if not request.body:
        return {}
    try:
        payload = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise QnaError(400, "invalid_json", "The request body must be a JSON object.") from exc
    if not isinstance(payload, dict):
        raise QnaError(400, "invalid_json", "The request body must be a JSON object.")
    return payload


def _event(
    event_id: str,
    slug: str,
    *,
    redirect_for: HttpRequest | None = None,
    using: str | None = None,
    include_cohort: bool = True,
    defer_content: bool = False,
    conditional_poll: bool = False,
) -> tuple[Any, HttpResponse | None]:
    # The own Q&A session rides the event row so standalone rooms resolve in
    # memory via ``_preloaded_standalone_room`` with no extra session query
    # (event-qna-vote-post-get-speed: GET poll 3 SQL -> 2 SQL, 304 -> 1 SQL).
    related = (
        ("event_series", "cohort_link__cohort", "qna_session")
        if include_cohort
        else ("event_series", "cohort_link", "qna_session")
    )
    queryset = services.Event.objects.using(using).select_related(*related)
    if conditional_poll:
        # A series room is authoritative only when no occurrence supplies a
        # curated host. Check the entire series in the same statement.
        queryset = (
            queryset.select_related("event_series__qna_session")
            .only(*_API_EVENT_FIELDS, "event_series__qna_session")
            .annotate(
                _qna_has_series_host=Exists(
                    EventCohort.objects.filter(
                        event__event_series_id=OuterRef("event_series_id"), hosts_cohort_qna=True
                    )
                )
            )
        )
    elif defer_content:
        queryset = queryset.only(*_API_EVENT_FIELDS)
    try:
        event = queryset.get(public_id=int(event_id))
    except (ValueError, services.Event.DoesNotExist) as exc:
        raise services.QnaNotFound() from exc
    if event.public_id is None or str(event.public_id) != str(event_id):
        raise services.QnaNotFound()
    if slug != event.slug:
        if redirect_for is not None and can_attend_qna(event, redirect_for.user):
            return event, _private(HttpResponseRedirect(f"{services.event_qna_path(event)}/"))
        raise QnaError(404, "not_found", "The Q&A resource was not found.")
    return event, None


@dataclass(frozen=True, slots=True)
class ModerationActor:
    """A resolved privileged actor for one public Q&A request.

    Exactly one identity kind is set: staff actors carry their user id and
    co-host actors the opaque invite reference of their redeemed grant.
    Neither carries credentials, cookies, names, or question text.
    """

    user_id: Any | None = None
    cohost_invite_id: str | None = None

    @property
    def audit_context(self) -> AuditWriteContext:
        if self.user_id is not None:
            return AuditWriteContext(
                actor_id=self.user_id,
                actor_ref=f"user:{self.user_id}",
            )
        return AuditWriteContext(actor_ref=f"cohost:{self.cohost_invite_id}")


def _staff_principal(request: HttpRequest, *, capability_key: str) -> Any | None:
    """Resolve staff authority through the canonical Studio boundary.

    Returns the Studio principal only when the refreshed account holds the
    explicit permission and a live StaffSession; a revoked, idle-expired, or
    absolute-expired staff session never escalates the ordinary
    authenticated cookie. Anonymous and non-staff visitors resolve to None
    without database work.
    """

    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return None
    reference = session_reference(request)
    if reference is None:
        return None
    try:
        return authorize_studio_request(
            request_user=user,
            session_reference=reference,
            capability=CAPABILITY_REGISTRY.require(capability_key),
        )
    except (StudioAuthenticationRequired, StudioAuthorizationDenied):
        return None


def _may_be_moderator(request: HttpRequest) -> bool:
    """Whether ``request`` carries a Studio staff session reference or signed co-host claim."""

    user = getattr(request, "user", None)
    if (
        user is not None
        and getattr(user, "is_authenticated", False)
        and session_reference(request) is not None
    ):
        return True
    return security.cohost_claim(request.COOKIES.get(security.COHOST_COOKIE)) is not None


def _moderation_actor(
    request: HttpRequest,
    session: Any,
    *,
    capability_key: str,
    using: str = DEFAULT_DB_ALIAS,
) -> ModerationActor | None:
    """Resolve the current privileged actor, or None.

    Staff authority and room-scoped co-host grants are distinct adapters:
    a co-host grant never implies a website staff session, and staff
    authorization is rechecked on every request.
    """

    principal = _staff_principal(request, capability_key=capability_key)
    if principal is not None:
        return ModerationActor(user_id=principal.user.pk)
    invite = services.cohost_for_request(
        session.id,
        request.COOKIES.get(security.COHOST_COOKIE),
        using=using,
    )
    if invite is not None:
        return ModerationActor(cohost_invite_id=str(invite.invite_id))
    return None


def _audit_denied_staff_moderation(request: HttpRequest) -> None:
    """Record one denial audit for a plausible staff actor whose elevation
    failed. Ordinary participant traffic — anonymous cookies or accounts
    without a staff-session reference — is never audited here."""

    user = getattr(request, "user", None)
    if not (
        getattr(user, "is_authenticated", False)
        and getattr(user, "is_staff", False)
        and session_reference(request) is not None
    ):
        return
    audit_capability_denial(
        request,
        capability_key="events.qna.moderate",
        reason="moderation_denied",
        actor=user,
    )


def _participant(request: HttpRequest) -> tuple[str, str | None]:
    participant = security.participant_from_token(request.COOKIES.get(security.PARTICIPANT_COOKIE))
    if participant:
        return participant, None
    participant, token = security.new_participant()
    return participant, token


def _with_participant(response: HttpResponse, token: str | None) -> HttpResponse:
    if token:
        response.set_cookie(
            security.PARTICIPANT_COOKIE,
            token,
            max_age=security.PARTICIPANT_TTL,
            secure=True,
            httponly=True,
            samesite="Lax",
            path="/",
        )
    return response


def _route_session(
    event: Any,
    request: HttpRequest,
    *,
    actor_capability: str = "events.qna.read",
    session: services.EventQnaSession | None = None,
    using: str = DEFAULT_DB_ALIAS,
) -> tuple[Any, ModerationActor | None]:
    if session is None:
        session = services.qna_session_for(event, using=using)
    actor = _moderation_actor(request, session, capability_key=actor_capability, using=using)
    if actor is not None and actor.user_id is not None:
        return session, actor
    if not can_attend_qna(event, request.user):
        raise services.QnaNotFound()
    if actor is not None:
        return session, actor
    if session.state == services.EventQnaSession.State.ARCHIVED:
        raise services.QnaArchived()
    if session.state == services.EventQnaSession.State.DRAFT:
        raise services.QnaNotFound()
    return session, None


def _config(session: Any, event: Any, *, moderator: bool) -> dict[str, Any]:
    # EVT-09: the public page embeds the allowlisted participant config, never
    # the management serializer with its internal identifiers.
    config = services.serialize_public_config(session, event=event, moderator=moderator)
    path = realtime.socket_path(session.pk)
    if path:
        config["ws_path"] = path
    return config


def _hosted_cohort(event: Any) -> dict[str, Any] | None:
    link = cohort_link(event)
    return cohort_entry(event) if link is not None and link.hosts_cohort_qna else None


def _render_public_qna(
    request: HttpRequest,
    event: Any,
    session: Any,
    actor: ModerationActor | None,
    *,
    status: int = 200,
    form_error: str = "",
    form_text: str = "",
    form_name: str = "",
) -> HttpResponse:
    return _private(
        render(
            request,
            "events/qna/public.html",
            {
                "event": event,
                "event_url": f"/events/{event.public_id}/{event.slug}",
                "session": session,
                # The cohort whose shared room this is, when the event hosts one.
                "qna_cohort": _hosted_cohort(event) if not session.is_event_override else None,
                "qna_config": _config(session, event, moderator=actor is not None),
                "moderator": actor is not None,
                "can_open_qna_studio": actor is not None and actor.user_id is not None,
                "form_error": form_error,
                "form_text": form_text,
                "form_name": form_name,
            },
            status=status,
        )
    )


def _submit_question_html(
    request: HttpRequest, event: Any, session: Any, actor: ModerationActor | None
) -> HttpResponse:
    """Native no-JS fallback for the ask form (UX-08).

    The browser submits the form directly when the Q&A scripts never run
    (disabled, 404, or an initialization crash). It walks the same service
    and rate limits as the JSON API — never a second authorization or
    mutation path. Success follows POST/redirect/GET; failure re-renders
    the page with a safe bounded message and the authored text preserved
    in the body, never the query string.
    """

    participant, token = _participant(request)
    text = request.POST.get("text", "")
    name = request.POST.get("author_name", "")
    try:
        services.submit_question(
            event.id,
            source_ip=_client_ip(request),
            text=text,
            author_name=name,
            participant=participant,
            expected_session=str(session.pk),
            session=session,
        )
    except QnaError as error:
        return _with_participant(
            _render_public_qna(
                request,
                event,
                session,
                actor,
                status=error.status,
                form_error=error.message,
                form_text=text,
                form_name=name,
            ),
            token,
        )
    except RevisionConflict:
        return _with_participant(
            _render_public_qna(
                request,
                event,
                session,
                actor,
                status=409,
                form_error="The session just changed; refresh and try again.",
                form_text=text,
                form_name=name,
            ),
            token,
        )
    # 303 See Other: the browser refetches the page with GET after the POST.
    response = HttpResponse(status=303)
    response["Location"] = f"{services.event_qna_path(event)}/"
    return _with_participant(_private(response), token)


def _read_public_qna(request: HttpRequest, event: services.Event, *, using: str) -> HttpResponse:
    room = resolve_qna_room(event, using=using)
    if room is None:
        raise services.QnaNotFound()
    shared_path = shared_room_redirect(event, user=request.user, room=room)
    if shared_path is not None:
        return _private(HttpResponseRedirect(shared_path))
    session, actor = _route_session(event, request, session=room.session)
    return _with_participant(
        _render_public_qna(request, event, session, actor), _participant(request)[1]
    )


@ensure_csrf_cookie
def public_qna(request: HttpRequest, event_id: str, slug: str) -> HttpResponse:
    try:
        _rate_public(request)
        safe = request.method in {"GET", "HEAD"}
        # Moderation and mutations still read the current event and room from primary.
        anonymous = (
            not request.user.is_authenticated and security.COHOST_COOKIE not in request.COOKIES
        )
        using = router.db_for_read(services.Event) if safe and anonymous else DEFAULT_DB_ALIAS
        event, redirect = _event(
            event_id, slug, redirect_for=request if safe else None, using=using
        )
        if redirect is not None:
            return redirect
        if safe:
            return _read_public_qna(request, event, using=using)
        session, actor = _route_session(event, request)
        if request.method == "POST":
            return _submit_question_html(request, event, session, actor)
        return _private(HttpResponse("Method not allowed", status=405))
    except (QnaError, RevisionConflict) as error:
        return _json_error(error)


@require_safe
def public_series_qna(request: HttpRequest, room_id: uuid.UUID) -> HttpResponse:
    """Resolve the stable, opaque series link through an accessible occurrence."""
    room = (
        services.EventQnaSession.objects.select_related("series")
        .filter(pk=room_id, series__isnull=False)
        .first()
    )
    if room is None or not can_access(request.user, room.series):
        return _json_error(services.QnaNotFound())
    allowed_levels = [level for level in LEVEL_LABELS if can_access(request.user, level)]
    event = (
        services.Event.objects.select_related("event_series")
        .filter(
            event_series_id=room.series_id,
            public_id__isnull=False,
            status__in=PUBLISHED_STATUSES,
            required_level__in=allowed_levels,
        )
        .exclude(qna_session__is_event_override=True)
        .order_by("series_position", "pk")
        .first()
    )
    if event is None:
        return _json_error(services.QnaNotFound())
    resolved = resolve_qna_room(event)
    if resolved is None:
        return _json_error(services.QnaNotFound())
    if resolved.cohort_host is not None:
        event = resolved.cohort_host.event
    return _private(HttpResponseRedirect(f"{services.event_qna_path(event)}/"))


def _api_context(
    request: HttpRequest,
    event_id: str,
    slug: str,
    *,
    actor_capability: str = "events.qna.read",
    using: str | None = None,
    skip_rate: bool = False,
) -> tuple[Any, Any, ModerationActor | None]:
    if not skip_rate:
        _rate_public(request)
    # Pre-write reads ride the standby until the first primary write: the
    # middleware sets ``_use_replica`` for the Q&A API write routes in
    # ``DB_REPLICA_UNTIL_WRITE_URL_NAMES``, so ``db_for_read`` returns the
    # replica here and the primary once the request has written or opened a
    # transaction. The single-statement vote/submit CTEs re-validate session
    # state and question status on the primary, so a lagging standby read
    # costs work, never correctness.
    resolved_using = using if using is not None else router.db_for_read(services.Event)
    event, redirect = _event(
        event_id,
        slug,
        using=resolved_using,
        include_cohort=False,
        defer_content=True,
        conditional_poll=request.method in {"GET", "HEAD"} and bool(_request_validator(request)),
    )
    if redirect is not None:
        raise QnaError(404, "not_found", "The Q&A resource was not found.")
    session, actor = _route_session(
        event,
        request,
        actor_capability=actor_capability,
        using=resolved_using,
    )
    return event, session, actor


def _rate_identity(scope: str, identity: str, *, window: int, limit: int) -> None:
    """Admit one action against a named identity's budget -- no IP attached.

    The reviewed quotas (event-qna-integration.md "Rate limits and errors") scope
    questions and votes per participant/session; appending the source address to
    those keys made the same participant's quota reset on every IP change
    (audit EVT-06).  The caller composes the identity in full.
    """

    result = services.admit_rate(f"{scope}:{identity}", window_seconds=window, limit=limit)
    if result is not None:
        raise QnaRateLimited(result)


def _client_ip(request: HttpRequest) -> str:
    # REMOTE_ADDR is the only source: a client-supplied forwarding header must
    # never select the budget identity, or spoofing one header would buy a
    # fresh budget (audit EVT-06).  Proxy topology is an operations decision,
    # not something to infer per request.
    return request.META.get("REMOTE_ADDR", "")


def _rate_ip(request: HttpRequest, scope: str, *, window: int, limit: int) -> None:
    """Admit one action against a source-IP budget across sessions."""

    identity = f"{scope}:{_client_ip(request)}"
    result = services.admit_rate(identity, window_seconds=window, limit=limit)
    if result is not None:
        raise QnaRateLimited(result)


def _rate_public(request: HttpRequest, *, defer_write: bool = False) -> tuple[str, int, int] | None:
    """Share the general Q&A traffic budget without SQL on safe requests."""

    window, limit = _PUBLIC_RATE_WINDOW, _PUBLIC_RATE_LIMIT
    epoch = int(time())
    digest = sha256(f"{settings.SECRET_KEY}:public:{_client_ip(request)}".encode()).hexdigest()
    key = f"qna:public-rate:{digest}:{epoch // window}"
    remaining = window - epoch % window
    try:
        increment = getattr(cache, "incr_fixed_window", None)
        if increment is not None:
            hits = increment(key, remaining)
        else:
            hits = 1 if cache.add(key, 1, remaining) else cache.incr(key)
    except ValueError:
        hits = 0  # Cache entry missing, e.g. evicted between add and incr.
    if hits > limit:
        raise QnaRateLimited(remaining)
    # Keep the durable backstop for write requests, including during a cache outage.
    if request.method not in {"GET", "HEAD"}:
        if defer_write:
            return f"public:{_client_ip(request)}", window, limit
        _rate_ip(request, "public", window=window, limit=limit)
    return None


def _poll_access_descriptor(event: Any) -> dict[str, Any]:
    """The in-memory access fields a cached poll must vouch for.

    ``can_attend_qna`` is pure in-memory policy over the event row
    (published status plus required levels), so the snapshot carries those
    fields and warm reads re-evaluate them against the current user with no
    SQL. Entries written before this descriptor existed miss on purpose.
    """

    series = getattr(event, "event_series", None)
    return {
        "required_level": getattr(event, "required_level", 0),
        "series_required_level": (
            getattr(series, "required_level", None) if series is not None else None
        ),
        "is_published": event.status in PUBLISHED_STATUSES,
    }


def _cached_room_is_public_for(cached: dict[str, Any], user: Any) -> bool:
    """Whether a cached room snapshot may answer ``user`` without a DB read."""

    if not cached.get("is_published", False):
        return False
    required = cached.get("required_level")
    if not isinstance(required, int):
        return False
    series_required = cached.get("series_required_level")
    if series_required is not None and not isinstance(series_required, int):
        return False
    if not can_access(user, required):
        return False
    if series_required is not None and not can_access(user, series_required):
        return False
    return True


def _request_validator(request: HttpRequest) -> str | None:
    """The conditional validator the client holds, if any.

    Prefers the ``If-None-Match`` header; falls back to the ``known_etag``
    query value the room script sends alongside it for edges that strip
    conditional headers but forward query strings. Empty values mean no
    validator either way.
    """

    return request.headers.get("If-None-Match") or request.GET.get(_KNOWN_ETAG_PARAM) or None


def _poll_cached_response(request: HttpRequest, event_id: str, slug: str) -> HttpResponse | None:
    """Serve a poll from Redis with zero SQL: an ETag 304 or short-TTL 200.

    The cached room snapshot (session pk, state, revision, placement, sort)
    rebuilds the exact validator the database path would compute; a matching
    ``If-None-Match`` answers 304, otherwise a full-200 entry keyed by that
    validator answers directly. Anything unexpected — a privileged or pinned
    reader, an uncacheable filter, an expiry, a lifecycle state the database
    must arbitrate — misses on purpose so the database path below stays the
    authority. Reversible: deleting the keys (or losing Redis) only costs one
    database poll per viewer.
    """

    try:
        if READ_YOUR_OWN_WRITES_COOKIE in request.COOKIES:
            return None
        if _may_be_moderator(request):
            return None
        if set(request.GET) - _POLL_QUERY_PARAMS:
            return None
        sort = request.GET.get("sort") or None
        valid_sorts = {choice.value for choice in services.EventQnaSession.DefaultSort}
        if sort is not None and sort not in valid_sorts:
            return None
        raw_statuses = request.GET.get("status", "")
        requested = {item for item in raw_statuses.split(",") if item} or None
        selected = set(requested) if requested else set(services.PUBLIC_STATUSES)
        statuses = services.EventQnaQuestion.Status
        if statuses.DELETED in selected:
            return None
        if not selected.issubset(set(services.QUESTION_STATUSES)):
            return None
        selected &= set(services.PUBLIC_STATUSES)
        participant, token = _participant(request)
        if token is not None:
            digest = ""
        elif participant:
            digest = services.participant_digest(participant)
        else:
            digest = ""
        if_none_match = _request_validator(request)
        cached = services.get_cached_poll_state(str(event_id))
        if cached is None or cached.get("slug") != slug:
            return None
        # Warm reads keep the restricted-occurrence guarantee: only a room
        # snapshot that vouches public access may answer, and only for a
        # user who could attend it. Anything else misses to the database
        # path, which enforces the full check (and never populates the
        # cache for restricted rooms).
        if not _cached_room_is_public_for(cached, request.user):
            return None
        cached_state = cached.get("state")
        cached_revision = cached.get("revision")
        cached_pk = cached.get("session_pk")
        cached_placement = cached.get("answered_placement")
        if not (
            isinstance(cached_state, str)
            and isinstance(cached_revision, int)
            and isinstance(cached_pk, str)
            and isinstance(cached_placement, str)
        ):
            return None
        if cached_state in (
            services.EventQnaSession.State.ARCHIVED,
            services.EventQnaSession.State.DRAFT,
        ):
            return None
        expires_at_ts = cached.get("expires_at_ts")
        if expires_at_ts is not None and expires_at_ts <= time():
            return None
        default_sort = cached.get("default_sort")
        if default_sort not in valid_sorts:
            return None
        etag = services.compute_poll_etag(
            session_pk=cached_pk,
            state=cached_state,
            revision=cached_revision,
            answered_placement=cached_placement,
            effective_sort=sort or default_sort,
            statuses_key=",".join(sorted(selected)),
            moderator=False,
            digest=digest,
        )
        if if_none_match is not None and if_none_match == etag:
            response = HttpResponse(status=304)
            response["ETag"] = etag
            return _with_participant(_private(response), token)
        full = services.get_cached_poll_full(etag)
        if full is None or full.get("state") != cached_state:
            return None
        open_now = full.get("state") == services.EventQnaSession.State.OPEN
        response = JsonResponse(
            {
                "items": full.get("items", []),
                "counts": full.get("counts", {}),
                "etag": etag,
                "state": full.get("state"),
                "capabilities": {"can_ask": open_now, "can_vote": open_now},
            }
        )
        response["ETag"] = etag
        return _with_participant(_private(response), token)
    except Exception:
        return None


def _store_poll_cache(
    event: Any,
    current: Any,
    *,
    etag: str,
    items: list[dict[str, Any]] | None = None,
    counts: dict[str, int] | None = None,
) -> None:
    """Snapshot a database 200 for zero-SQL polls until the short TTL lapses.

    Only rooms anyone may attend are cached: an authorized response for a
    restricted occurrence must never populate entries a later anonymous
    poll could reuse. The access descriptor rides along so warm reads can
    re-enforce the attendance check with no SQL.
    """

    try:
        if not can_attend_qna(event, None):
            return
        expires_at = current.expires_at
        state_payload: dict[str, Any] = {
            "session_pk": str(current.pk),
            "slug": event.slug,
            "state": current.state,
            "revision": int(current.revision),
            "answered_placement": current.answered_placement,
            "default_sort": current.default_sort,
            "expires_at_ts": expires_at.timestamp() if expires_at is not None else None,
        }
        state_payload.update(_poll_access_descriptor(event))
        services.store_cached_poll_state(
            str(event.public_id),
            state_payload,
        )
        if items is not None and counts is not None:
            services.store_cached_poll_full(
                etag, {"items": items, "counts": counts, "state": current.state}
            )
    except Exception:
        pass


def qna_questions(request: HttpRequest, event_id: str, slug: str) -> HttpResponse:
    try:
        safe = request.method in {"GET", "HEAD"}
        if safe and _may_be_moderator(request):
            using = DEFAULT_DB_ALIAS
        else:
            # Safe anonymous polls read the standby; Q&A API writes
            # (public-event-qna-questions) read the standby until their first
            # primary write via DB_REPLICA_UNTIL_WRITE_URL_NAMES.
            using = router.db_for_read(services.Event)
        if safe:
            # The public budget covers cached polls too: warm 304/200 hits
            # return below without reaching _api_context, so rate here once
            # and skip the second charge inside _api_context.
            _rate_public(request)
            cached = _poll_cached_response(request, event_id, slug)
            if cached is not None:
                return cached
        # Redis still screens every request before room resolution. On a
        # PostgreSQL submit the durable public charge leads the write CTE.
        public_budget = None
        if request.method == "POST" and connection.vendor == "postgresql":
            public_budget = _rate_public(request, defer_write=True)
        try:
            event, session, actor = _api_context(
                request, event_id, slug, using=using, skip_rate=safe or public_budget is not None
            )
        except (QnaError, RevisionConflict):
            # Missing or inaccessible rooms consume only the public budget.
            # An exhausted IP still receives 429 before any room error.
            if public_budget is not None:
                _rate_ip(request, "public", window=_PUBLIC_RATE_WINDOW, limit=_PUBLIC_RATE_LIMIT)
            raise
        if safe:
            unknown = set(request.GET) - _POLL_QUERY_PARAMS
            if unknown:
                raise QnaError(400, "invalid_query", "Only sort and status are supported.")
            sort = request.GET.get("sort") or None
            raw_statuses = request.GET.get("status", "")
            statuses = {item for item in raw_statuses.split(",") if item} or None
            participant, token = _participant(request)
            if_none_match = _request_validator(request)
            items, counts, etag, current = services.list_questions(
                event.id,
                participant=participant,
                moderator=actor is not None,
                sort=sort,
                statuses=statuses,
                expected_session=str(session.pk),
                using=using,
                session=session,
                check_votes=token is None,
                if_none_match=if_none_match,
            )
            if if_none_match is not None and if_none_match == etag:
                if actor is None:
                    _store_poll_cache(event, current, etag=etag)
                response = HttpResponse(status=304)
                response["ETag"] = etag
                return _with_participant(_private(response), token)
            # UX-07: the poll result is the room's whole lifecycle state.
            # Because the ETag covers the session state, a 304 here also
            # vouches that the capabilities below are unchanged.
            open_now = current.state == services.EventQnaSession.State.OPEN
            response = JsonResponse(
                {
                    "items": items,
                    "counts": counts,
                    "etag": etag,
                    "state": current.state,
                    **({"revision": current.revision} if actor is not None else {}),
                    "capabilities": {"can_ask": open_now, "can_vote": open_now},
                }
            )
            response["ETag"] = etag
            if actor is None:
                _store_poll_cache(event, current, etag=etag, items=items, counts=counts)
            return _with_participant(_private(response), token)
        if request.method == "POST":
            participant, token = _participant(request)
            try:
                payload = _body(request)
            except (RequestDataTooBig, UnreadablePostError):
                if public_budget is not None:
                    _rate_ip(
                        request, "public", window=_PUBLIC_RATE_WINDOW, limit=_PUBLIC_RATE_LIMIT
                    )
                raise
            except QnaError:
                # A malformed attempt still spends its ordered budgets.
                services.charge_question_attempt(
                    session.pk, participant, _client_ip(request), public_budget=public_budget
                )
                raise
            question = services.submit_question(
                event.id,
                source_ip=_client_ip(request),
                public_budget=public_budget,
                text=payload.get("text"),
                author_name=payload.get("author_name"),
                participant=participant,
                expected_session=str(session.pk),
                session=session,
                public_preview=can_attend_qna(event, None),
            )
            response = JsonResponse(
                services.serialize_question(question, participant=participant, voted=True),
                status=201,
            )
            return _with_participant(_private(response), token)
        response = HttpResponse("Method not allowed", status=405)
        response["Allow"] = "GET, HEAD, POST"
        return _private(response)
    except (QnaError, RevisionConflict) as error:
        return _json_error(error)


def qna_question(request: HttpRequest, event_id: str, slug: str, question_id: str) -> HttpResponse:
    try:
        event, session, actor = _api_context(
            request, event_id, slug, actor_capability="events.qna.moderate"
        )
        if request.method != "PATCH":
            response = HttpResponse("Method not allowed", status=405)
            response["Allow"] = "PATCH"
            return _private(response)
        participant = security.participant_from_token(
            request.COOKIES.get(security.PARTICIPANT_COOKIE)
        )
        try:
            question = services.update_question(
                event.id,
                question_id,
                _body(request),
                participant=participant,
                moderator=actor is not None,
                audit_context=actor.audit_context if actor is not None else None,
                expected_session=str(session.pk),
            )
        except QnaError as error:
            if actor is None and error.status == 403:
                _audit_denied_staff_moderation(request)
            raise
        return _private(
            JsonResponse(
                services.serialize_question(question, participant=participant),
            )
        )
    except (QnaError, RevisionConflict) as error:
        return _json_error(error)


def qna_vote(request: HttpRequest, event_id: str, slug: str, question_id: str) -> HttpResponse:
    try:
        event, session, _actor = _api_context(request, event_id, slug)
        if request.method not in {"POST", "DELETE"}:
            response = HttpResponse("Method not allowed", status=405)
            response["Allow"] = "POST, DELETE"
            return _private(response)
        participant, token = _participant(request)
        _rate_identity(f"vote:{session.id}", participant, window=3600, limit=120)
        score, voted = services.vote_question(
            event.id,
            question_id,
            participant=participant,
            add=request.method == "POST",
            expected_session=str(session.pk),
            session=session,
        )
        return _with_participant(_private(JsonResponse({"score": score, "voted": voted})), token)
    except (QnaError, RevisionConflict) as error:
        return _json_error(error)


def qna_cohost_gate(request: HttpRequest, event_id: str, slug: str, name: str) -> HttpResponse:
    try:
        _rate_public(request)
        event, redirect = _event(event_id, slug, using=DEFAULT_DB_ALIAS)
        if redirect is not None:
            return redirect
        if not can_attend_qna(event, request.user):
            raise services.QnaNotFound()
        if request.method == "GET":
            session = services._public_session(event.id, user=request.user)
            return _private(
                render(
                    request,
                    "events/qna/cohost_gate.html",
                    {
                        "event": event,
                        "event_url": f"/events/{event.public_id}/{event.slug}",
                        "session": session,
                        "name": name,
                        "error": "",
                    },
                )
            )
        if request.method != "POST":
            response = HttpResponse("Method not allowed", status=405)
            response["Allow"] = "GET, POST"
            return _private(response)
        _rate_ip(request, "cohost", window=300, limit=10)
        invite, error = services.redeem_cohost(
            event.id, name, request.POST.get("passcode", ""), user=request.user
        )
        if invite is None:
            session = services._qna_session(event.id)
            return _private(
                render(
                    request,
                    "events/qna/cohost_gate.html",
                    {
                        "event": event,
                        "event_url": f"/events/{event.public_id}/{event.slug}",
                        "session": session,
                        "name": name,
                        "error": error,
                    },
                    status=403,
                )
            )
        response = HttpResponseRedirect(f"{services.event_qna_path(event)}/host/")
        response.set_cookie(
            security.COHOST_COOKIE,
            security.new_cohost_token(str(invite.session_id), invite.invite_id),
            max_age=security.COHOST_TTL,
            secure=True,
            httponly=True,
            samesite="Lax",
            path="/",
        )
        return response
    except (QnaError, RevisionConflict) as error:
        return _json_error(error)


def _host_page(
    request: HttpRequest, event_id: str, slug: str, *, presentation: bool
) -> HttpResponse:
    try:
        event, redirect = _event(event_id, slug)
        if redirect is not None:
            return redirect
        session = services.qna_session_for(event)
        actor = _moderation_actor(request, session, capability_key="events.qna.read")
        if actor is None:
            # A valid staff account whose Studio session just ended used to get
            # this page's denial as raw JSON.  A safe navigational GET may carry
            # the sign-in-again handoff instead: still a 403 denial, still no
            # authorization, and co-host grants, attendees, and unsafe methods
            # keep the existing behavior below.
            renewal = staff_session_renewal(
                request,
                permission=CAPABILITY_REGISTRY.require("events.qna.read").django_permission,
            )
            if renewal is not None:
                context = {
                    **renewal,
                    "event": event,
                    "event_url": f"/events/{event.public_id}/{event.slug}",
                }
                return _private(
                    render(
                        request,
                        "events/qna/session_renewal.html",
                        context,
                        status=403,
                    )
                )
        if (actor is None or actor.user_id is None) and not can_attend_qna(event, request.user):
            raise services.QnaNotFound()
        if actor is None:
            raise QnaError(403, "forbidden", "A co-host grant or Studio authorization is required.")
        template = "events/qna/present.html" if presentation else "events/qna/host.html"
        config = _config(session, event, moderator=True)
        if presentation and "ws_path" in config and can_attend_qna(event, None):
            config["presenter_key"] = realtime.presenter_key(session.pk)
            config["revision"] = session.revision
        can_remove = presentation and (
            actor.cohost_invite_id is not None
            or _staff_principal(request, capability_key="events.qna.moderate") is not None
        )
        return _private(
            render(
                request,
                template,
                {
                    "event": event,
                    "event_url": f"/events/{event.public_id}/{event.slug}",
                    "session": session,
                    "qna": config,
                    "qna_config": config,
                    "can_open_qna_studio": actor.user_id is not None,
                    "can_remove_question": can_remove,
                    "qna_presentation": presentation,
                },
            )
        )
    except (QnaError, RevisionConflict) as error:
        return _json_error(error)


def qna_host(request: HttpRequest, event_id: str, slug: str) -> HttpResponse:
    return _host_page(request, event_id, slug, presentation=False)


@ensure_csrf_cookie
def qna_present(request: HttpRequest, event_id: str, slug: str) -> HttpResponse:
    return _host_page(request, event_id, slug, presentation=True)


def qna_qr(request: HttpRequest, event_id: str, slug: str, kind: str) -> HttpResponse:
    try:
        event, redirect = _event(event_id, slug)
        if redirect is not None:
            return redirect
        session = (
            services._public_session(event.id, user=request.user)
            if request.user.is_authenticated
            else services.public_session_for(
                event, user=request.user, using=event._state.db or DEFAULT_DB_ALIAS
            )
        )
        if kind == "svg":
            response = HttpResponse(
                qr.svg(services.event_qna_share_url(event, session)),
                content_type="image/svg+xml",
            )
        elif kind == "png":
            try:
                size = int(request.GET.get("size", "512"))
            except ValueError as exc:
                raise QnaError(400, "invalid_size", "The QR size is invalid.") from exc
            if not 64 <= size <= 2048:
                raise QnaError(400, "invalid_size", "The QR size must be between 64 and 2048.")
            response = HttpResponse(
                qr.png(services.event_qna_share_url(event, session), size=size),
                content_type="image/png",
            )
        else:
            raise QnaError(404, "not_found", "The QR resource was not found.")
        if not can_attend_qna(event):
            return _private(response)
        response["Cache-Control"] = PUBLIC_SHORT_CACHE_CONTROL
        return response
    except (QnaError, RevisionConflict) as error:
        return _json_error(error)
    except qr.QRCodeUnavailable:
        response = HttpResponse("The Q&A share code is temporarily unavailable.", status=503)
        response["Cache-Control"] = "no-store"
        return response
