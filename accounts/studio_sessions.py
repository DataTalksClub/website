"""Provider-neutral Staff Session lifecycle and deterministic adapters."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.signals import user_logged_in, user_logged_out
from django.db import transaction
from django.dispatch import receiver
from django.http import HttpRequest
from django.utils import timezone

from core.models import StaffSession
from core.request_cache import current_memo, memoized

SESSION_REFERENCE_KEY = "studio_staff_session_id"

#: Memo prefix for the per-request staff-session evidence cache.  Every
#: Studio page authorizes once per navigation capability (intake t4439u),
#: and each bare ``resolve`` both re-reads the session row and rewrites its
#: ``last_seen_at`` on the primary.  One resolve per request is the same
#: evidence with ~19 fewer primary writes per render.
_SESSION_EVIDENCE_MEMO_PREFIX = ("accounts.studio_sessions", "evidence")


def _invalidate_session_evidence_cache(user_id: Any = None) -> None:
    """Drop memoized staff-session evidence, e.g. after revoke/create."""

    memo = current_memo()
    if not memo:
        return
    for key in [
        key
        for key in memo
        if isinstance(key, tuple)
        and key[:2] == _SESSION_EVIDENCE_MEMO_PREFIX
        and (user_id is None or (len(key) > 3 and key[3] == user_id))
    ]:
        memo.pop(key, None)


def _schedule_activity_touch(session_id: uuid.UUID, *, at: datetime) -> None:
    """Defer one ``last_seen_at`` touch to the end of the request.

    The evidence memo above already collapses ~20 resolves into one SELECT
    plus one touch per render. Touching synchronously still marks the
    request as written, which pins the rest of the render -- and the
    visitor's next navigation via the read-your-own-writes cookie -- to the
    remote primary. The idle timeout counts in minutes, so the touch lands
    in an end-of-request callback instead: the render stays read-only while
    the activity timestamp still advances once per request. Outside a
    request ``on_request_end`` declines and the caller touches synchronously.
    The update filters on ``revoked_at`` so a session revoked after the
    resolve (expiry path, logout) is never re-touched.
    """

    from core.request_cache import on_request_end

    key = ("accounts.studio_sessions", "touch", str(session_id))

    def _touch() -> None:
        StaffSession.objects.filter(id=session_id, revoked_at__isnull=True).update(last_seen_at=at)

    if not on_request_end(key, _touch):
        _touch()


@dataclass(frozen=True, slots=True)
class StaffSessionEvidence:
    session_id: uuid.UUID
    user_id: Any
    authenticated_at: datetime


class StaffSessionAdapter(Protocol):
    def resolve(self, *, reference: object, user_id: Any) -> StaffSessionEvidence | None: ...


class DatabaseStaffSessionAdapter:
    """Resolve an opaque model UUID without retaining Django's raw session key."""

    def resolve(self, *, reference: object, user_id: Any) -> StaffSessionEvidence | None:
        return memoized(
            (*_SESSION_EVIDENCE_MEMO_PREFIX, str(reference), user_id),
            lambda: self._resolve_uncached(reference=reference, user_id=user_id),
        )

    def _resolve_uncached(self, *, reference: object, user_id: Any) -> StaffSessionEvidence | None:
        try:
            session_id = uuid.UUID(str(reference))
        except (AttributeError, TypeError, ValueError):
            return None
        session = (
            StaffSession.objects.filter(id=session_id, user_id=user_id, revoked_at__isnull=True)
            .only("id", "user_id", "authenticated_at", "last_seen_at")
            .first()
        )
        if session is None:
            return None
        now = timezone.now()
        idle_reference = session.last_seen_at or session.authenticated_at
        expired_idle = now - idle_reference > timedelta(
            seconds=settings.STUDIO_SESSION_IDLE_SECONDS
        )
        expired_absolute = now - session.authenticated_at > timedelta(
            seconds=settings.STUDIO_SESSION_ABSOLUTE_SECONDS
        )
        if expired_idle or expired_absolute:
            revoke_staff_session(
                session.id,
                user=user_id,
                at=max(now, session.authenticated_at),
            )
            return None
        _schedule_activity_touch(session.id, at=now)
        return StaffSessionEvidence(
            session_id=session.id,
            user_id=session.user_id,
            authenticated_at=session.authenticated_at,
        )


class DeterministicStaffSessionAdapter:
    """Pure adapter for tests; exceptions are explicit fail-closed fixtures."""

    def __init__(
        self,
        evidence: StaffSessionEvidence | None,
        *,
        expected_reference: uuid.UUID | None = None,
        unavailable: bool = False,
    ) -> None:
        self.evidence = evidence
        self.expected_reference = expected_reference or (
            evidence.session_id if evidence is not None else None
        )
        self.unavailable = unavailable

    def resolve(self, *, reference: object, user_id: Any) -> StaffSessionEvidence | None:
        if self.unavailable:
            raise RuntimeError("staff session adapter unavailable")
        try:
            supplied_reference = uuid.UUID(str(reference))
        except (AttributeError, TypeError, ValueError):
            return None
        if (
            self.evidence is None
            or self.expected_reference is None
            or supplied_reference != self.expected_reference
            or supplied_reference != self.evidence.session_id
            or self.evidence.user_id != user_id
        ):
            return None
        return self.evidence


def create_staff_session(
    *, user: Any, request: HttpRequest, at: datetime | None = None
) -> StaffSession:
    """Create a revocable record and bind only its opaque UUID to Django's session."""

    existing_reference = session_reference(request)
    try:
        existing_id = uuid.UUID(str(existing_reference))
    except (AttributeError, TypeError, ValueError):
        existing_id = None
    if existing_id is not None:
        revoke_staff_session(existing_id, user=user)
    session = StaffSession.objects.create(user=user, authenticated_at=at or timezone.now())
    request.session[SESSION_REFERENCE_KEY] = str(session.id)
    _invalidate_session_evidence_cache(getattr(user, "pk", user))
    return session


def revoke_staff_session(
    session_id: uuid.UUID,
    *,
    user: Any | None = None,
    at: datetime | None = None,
) -> bool:
    queryset = StaffSession.objects.filter(id=session_id, revoked_at__isnull=True)
    if user is not None:
        queryset = queryset.filter(user=user)
    session = queryset.only("authenticated_at").first()
    if session is None:
        return False
    revoked_at = at or timezone.now()
    if revoked_at < session.authenticated_at:
        raise ValueError("revocation time cannot predate authentication")
    changed = queryset.update(revoked_at=revoked_at)
    if changed:
        _invalidate_session_evidence_cache(getattr(user, "pk", user))
    return changed == 1


def revoke_all_staff_sessions(user: Any, *, at: datetime | None = None) -> int:
    with transaction.atomic():
        sessions = StaffSession.objects.filter(user=user, revoked_at__isnull=True)
        revoked_at = at or timezone.now()
        if sessions.filter(authenticated_at__gt=revoked_at).exists():
            raise ValueError("revocation time cannot predate authentication")
        changed = sessions.update(revoked_at=revoked_at)
    if changed:
        _invalidate_session_evidence_cache(getattr(user, "pk", user))
    return changed


def session_reference(request: HttpRequest) -> object:
    return request.session.get(SESSION_REFERENCE_KEY)


@receiver(user_logged_in, dispatch_uid="accounts.create_provider_neutral_staff_session")
def create_session_after_login(sender: Any, request: HttpRequest, user: Any, **kwargs: Any) -> None:
    del sender, kwargs
    if user.is_active and user.is_staff:
        create_staff_session(user=user, request=request)


@receiver(user_logged_out, dispatch_uid="accounts.revoke_provider_neutral_staff_session")
def revoke_session_after_logout(
    sender: Any,
    request: HttpRequest | None,
    user: Any,
    **kwargs: Any,
) -> None:
    del sender, kwargs
    if request is None:
        return
    try:
        reference = uuid.UUID(str(session_reference(request)))
    except (AttributeError, TypeError, ValueError):
        return
    revoke_staff_session(reference, user=user)


def refresh_user(user_id: Any) -> Any | None:
    """Return current database state without trusting request or permission caches."""

    return get_user_model()._default_manager.filter(pk=user_id).first()
