"""Application services for Event-owned Q&A provisioning.

This boundary deliberately adapts the DataQnA room-create/idempotency seam
instead of adding a view or model signal.  The Event service creates the local
one-to-one relation and durable intent atomically; the worker re-reads current
rows and invokes the selected server-side backend after commit.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from community_base.events.models import Event
from community_base.jobs.dispatch import dispatch_after_commit
from community_base.jobs.models import JobIntent
from django.conf import settings
from django.core.cache import cache
from django.db import DEFAULT_DB_ALIAS, IntegrityError, transaction
from django.db.models import Exists, F, OuterRef
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from core.audit import AuditWriteContext, record_audit_event
from core.models import RevisionConflict
from core.page_cache import note_model_write
from core.runtime_config import get_str_setting
from event_registrants.models import EventCohort
from events.cohorts import can_attend_qna, resolve_qna_room, series_qna_path
from events.lifecycle import has_ended, is_published

from .backend import BackendSession, get_qna_backend
from .errors import QnaArchived, QnaError, QnaNotFound, QnaRateLimited
from .ids import normalize_cohost_name, normalize_passcode, opaque_id
from .models import (
    EventQnaCohostInvite,
    EventQnaQuestion,
    EventQnaRateLimit,
    EventQnaSession,
    EventQnaVote,
)
from .realtime import notify_after_commit, publish_committed_preview
from .security import (
    constant_time_equals,
    new_passcode,
    participant_digest,
    passcode_digest,
    passcode_matches,
)

PROVISION_HANDLER = "events.qna.provision"
PROVISION_VERSION = 1
MAX_QUESTION_LENGTH = 315
MAX_NAME_LENGTH = 60
QUESTION_EDIT_WINDOW = 300
ARCHIVE_DELETE_DAYS = 7
COHOST_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,47}$")
PUBLIC_STATUSES = frozenset({EventQnaQuestion.Status.VISIBLE, EventQnaQuestion.Status.ANSWERED})
QUESTION_STATUSES = frozenset(EventQnaQuestion.Status.values)
DEFAULT_SETTINGS = {
    "listed": True,
    "allow_names": True,
    "require_names": False,
    "answered_placement": EventQnaSession.AnsweredPlacement.SEPARATE,
    "default_sort": EventQnaSession.DefaultSort.POPULAR,
}
_TRANSITIONS: dict[str, set[str]] = {
    EventQnaSession.State.DRAFT: {EventQnaSession.State.OPEN, EventQnaSession.State.ARCHIVED},
    EventQnaSession.State.OPEN: {EventQnaSession.State.CLOSED, EventQnaSession.State.ARCHIVED},
    EventQnaSession.State.CLOSED: {EventQnaSession.State.OPEN, EventQnaSession.State.ARCHIVED},
    EventQnaSession.State.ARCHIVED: {EventQnaSession.State.OPEN, EventQnaSession.State.CLOSED},
}


class EventQnaError(ValueError):
    """A safe Event/Q&A provisioning contract error."""


class EventQnaNotFound(LookupError):
    """The requested Event does not exist."""


@dataclass(frozen=True, slots=True)
class EventQnaProvisioning:
    session: EventQnaSession
    job: JobIntent
    session_created: bool
    job_created: bool


def _coerce_event_id(event_id: uuid.UUID | str | int) -> uuid.UUID:
    """Normalize any event handle to the site identity UUID (content_id).

    The satellite rows store the shared row's integer key, so staff routes and
    legacy queued intents carry either form; deduplication keys and durable
    payloads keep the stable UUID either way.
    """

    if isinstance(event_id, int) and not isinstance(event_id, bool):
        if event_id < 1:
            raise EventQnaError("event_id_invalid")
        from community_base.events.models import Event

        try:
            return Event.objects.values_list("content_id", flat=True).get(pk=event_id)
        except Event.DoesNotExist as exc:
            raise EventQnaNotFound("event_not_found") from exc
    if isinstance(event_id, uuid.UUID):
        if event_id.variant != uuid.RFC_4122:
            raise EventQnaError("event_id_invalid")
        return event_id
    if not isinstance(event_id, str):
        raise EventQnaError("event_id_invalid")
    try:
        parsed = uuid.UUID(event_id)
    except ValueError as exc:
        raise EventQnaError("event_id_invalid") from exc
    if str(parsed) != event_id or parsed.variant != uuid.RFC_4122:
        raise EventQnaError("event_id_invalid")
    return parsed


def provisioning_deduplication_key(event_id: uuid.UUID | str) -> str:
    parsed = _coerce_event_id(event_id)
    return f"event-qna-provision:{parsed}:v{PROVISION_VERSION}"


def provisioning_payload(event_id: uuid.UUID | str) -> dict[str, object]:
    parsed = _coerce_event_id(event_id)
    return {"event_id": str(parsed), "version": PROVISION_VERSION}


def _get_or_create_session(
    event: Event,
    *,
    using: str,
) -> tuple[EventQnaSession, bool]:
    manager = EventQnaSession.objects.using(using)
    session, created = manager.get_or_create(
        event_id=event.id,
        defaults={
            # Every event has a Q&A from the moment it exists: the room opens
            # with the event and is reachable as soon as the event is
            # published (the public route still refuses an unpublished event).
            "state": EventQnaSession.State.OPEN,
            "backend_key": "native",
            "backend_reference": "",
            "revision": 1,
        },
    )
    if not session.backend_key:
        raise EventQnaError("qna_backend_missing")
    # Validate a replayed/imported row before creating a new durable intent.  This
    # keeps a corrupt backend choice blocked instead of silently switching it.
    get_qna_backend(session.backend_key)
    return session, created


def _ensure_provisioning(
    event_id: uuid.UUID,
    *,
    using: str,
    dispatch: bool,
) -> EventQnaProvisioning | EventQnaSession:
    try:
        # The site identity UUID (the package row's content_id) is the handle
        # every caller and stored intent carries; the integer package key is an
        # internal detail.
        event = Event.objects.using(using).get(content_id=event_id)
    except Event.DoesNotExist as exc:
        raise EventQnaNotFound("event_not_found") from exc

    session, session_created = _get_or_create_session(event, using=using)
    if not dispatch:
        return session

    # The site identity UUID (content_id) is the stable handle in keys and
    # payloads: the package's integer key is an internal detail, and intents
    # queued before the swap carry the UUID.
    job, job_created = dispatch_after_commit(
        PROVISION_HANDLER,
        provisioning_deduplication_key(event.content_id),
        provisioning_payload(event.content_id),
        using=using,
    )
    if session.provisioning_job_id not in {None, job.id}:
        raise EventQnaError("qna_provisioning_intent_conflict")
    if session.provisioning_job_id is None:
        updated = (
            EventQnaSession.objects.using(using)
            .filter(pk=session.pk, provisioning_job_id__isnull=True)
            .update(provisioning_job_id=job.id, updated_at=timezone.now())
        )
        if updated == 1:
            session.provisioning_job_id = job.id
        else:
            session.refresh_from_db(using=using)
            if session.provisioning_job_id != job.id:
                raise EventQnaError("qna_provisioning_intent_conflict")
    return EventQnaProvisioning(session, job, session_created, job_created)


def ensure_event_qna(
    event_id: uuid.UUID | str | int,
    *,
    using: str = DEFAULT_DB_ALIAS,
) -> EventQnaProvisioning:
    """Ensure one open session and one stable durable provisioning intent.

    Callers may already own an Event transaction; this nested atomic block keeps
    the relation, job row, and on-commit wake part of the same outer commit.
    """

    parsed = _coerce_event_id(event_id)
    with transaction.atomic(using=using):
        result = _ensure_provisioning(parsed, using=using, dispatch=True)
        assert isinstance(result, EventQnaProvisioning)
        return result


def ensure_native_event_qna(
    event_id: uuid.UUID | str | int,
    *,
    using: str = DEFAULT_DB_ALIAS,
) -> EventQnaSession:
    """Re-read and converge the native session in a leased worker."""

    parsed = _coerce_event_id(event_id)
    with transaction.atomic(using=using):
        session = _ensure_provisioning(parsed, using=using, dispatch=False)
        assert isinstance(session, EventQnaSession)
        backend = get_qna_backend(session.backend_key)
        result: BackendSession = backend.ensure_session(
            event_id=parsed,
            session_id=session.id,
            idempotency_key=provisioning_deduplication_key(parsed),
        )
        if session.backend_reference != result.backend_reference:
            session.backend_reference = result.backend_reference
            session.save(using=using, update_fields=("backend_reference", "updated_at"))
        return session


def retry_event_qna_provision(
    event_id: uuid.UUID | str | int,
    *,
    using: str = DEFAULT_DB_ALIAS,
    audit_context: AuditWriteContext | None = None,
) -> EventQnaProvisioning:
    """Reuse a blocked durable intent without creating another session or job."""

    parsed = _coerce_event_id(event_id)
    with transaction.atomic(using=using):
        result = ensure_event_qna(parsed, using=using)
        job = result.job
        if job.status == JobIntent.Status.DEAD:
            now = timezone.now()
            reset = (
                JobIntent.objects.using(using)
                .filter(id=job.id, status=JobIntent.Status.DEAD)
                .update(
                    status=JobIntent.Status.PENDING,
                    attempts=0,
                    available_at=now,
                    lease_token=None,
                    lease_expires_at=None,
                    last_error="",
                )
            )
            del reset  # A lost race means the intent already left DEAD.
        job.refresh_from_db(using=using)
        if audit_context is not None:
            _audit(
                "events.qna.provision_retry_requested",
                result.session,
                audit_context=audit_context,
                metadata={"job_id": str(job.id), "status": job.status},
                using=using,
            )
        return EventQnaProvisioning(
            result.session,
            job,
            result.session_created,
            result.job_created,
        )


def open_draft_sessions_of_upcoming_events(
    *,
    apply: bool,
    audit_context: AuditWriteContext | None = None,
    using: str = DEFAULT_DB_ALIAS,
) -> dict[str, int]:
    """Open the still-``draft`` rooms of published events that have not ended.

    Rooms open with their event since 2026-12-05; sessions created before then
    were left in ``draft`` and give their event no Q&A.  A past event's draft
    room stays draft (its page only links a room that holds questions).
    ``apply=False`` counts without writing.  Returns counts only.
    """

    counts = {"draft_upcoming": 0, "opened": 0}
    drafts = (
        EventQnaSession.objects.using(using)
        .select_related("event__event_series", "event__cohort_link__cohort")
        .filter(state=EventQnaSession.State.DRAFT, event__isnull=False)
        .order_by("event_id")
    )
    for session in drafts:
        event = session.event
        if (
            event is None
            or not is_published(event)
            or has_ended(event.start_datetime, event.end_datetime)
        ):
            continue
        room = resolve_qna_room(event, using=using)
        if room is None or room.session.pk != session.pk:
            continue
        counts["draft_upcoming"] += 1
        if apply:
            with transaction.atomic(using=using):
                _transition_locked(session, EventQnaSession.State.OPEN)
                if audit_context is not None:
                    _audit(
                        "events.qna.lifecycle_changed",
                        session,
                        audit_context=audit_context,
                        metadata={"state": session.state},
                        using=using,
                    )
            counts["opened"] += 1
    return counts


# ---------------------------------------------------------------------------
# Native Q&A domain services.  These functions are the only place where the
# public, Studio, management API, and durable-job adapters mutate Q&A rows.


def _event_row(event_id: uuid.UUID | str | int, *, using: str = DEFAULT_DB_ALIAS) -> Event:
    """The shared event row for any handle: identity UUID or integer row key."""

    lookup = (
        {"pk": event_id}
        if isinstance(event_id, int) and not isinstance(event_id, bool)
        else {"content_id": _coerce_event_id(event_id)}
    )
    try:
        return (
            Event.objects.using(using)
            .select_related("event_series", "cohort_link__cohort")
            .get(**lookup)
        )
    except Event.DoesNotExist as exc:
        raise QnaNotFound() from exc


def _qna_session(
    event_id: uuid.UUID | str | int, *, using: str = DEFAULT_DB_ALIAS
) -> EventQnaSession:
    return qna_session_for(_event_row(event_id, using=using), using=using)


def qna_session_for(event: Event, *, using: str = DEFAULT_DB_ALIAS) -> EventQnaSession:
    room = resolve_qna_room(event, using=using)
    if room is None:
        raise QnaNotFound()
    return room.session


def _public_session(
    event_id: uuid.UUID | str | int, *, user: Any = None, using: str = DEFAULT_DB_ALIAS
) -> EventQnaSession:
    event = _event_row(event_id, using=using)
    return public_session_for(event, user=user, using=using)


def public_session_for(
    event: Event, *, user: Any = None, using: str = DEFAULT_DB_ALIAS
) -> EventQnaSession:
    """Resolve an already-loaded event's room and enforce public access."""

    if not can_attend_qna(event, user):
        raise QnaNotFound()
    session = qna_session_for(event, using=using)
    if session.state == EventQnaSession.State.ARCHIVED:
        raise QnaArchived()
    if session.state == EventQnaSession.State.DRAFT:
        raise QnaNotFound()
    return session


def _refresh_expiry(session: EventQnaSession) -> EventQnaSession:
    if (
        session.state == EventQnaSession.State.OPEN
        and session.expires_at is not None
        and session.expires_at <= timezone.now()
    ):
        if (session._state.db or DEFAULT_DB_ALIAS) != DEFAULT_DB_ALIAS:
            with transaction.atomic(using=DEFAULT_DB_ALIAS):
                primary_session = EventQnaSession.objects.using(DEFAULT_DB_ALIAS).get(pk=session.pk)
                if (
                    primary_session.state == EventQnaSession.State.OPEN
                    and primary_session.expires_at is not None
                    and primary_session.expires_at <= timezone.now()
                ):
                    try:
                        _transition_locked(primary_session, EventQnaSession.State.CLOSED)
                    except RevisionConflict:
                        primary_session.refresh_from_db(using=DEFAULT_DB_ALIAS)
                return primary_session
        try:
            _transition_locked(session, EventQnaSession.State.CLOSED)
        except RevisionConflict:
            session.refresh_from_db(using=session._state.db or DEFAULT_DB_ALIAS)
    return session


def _bump_session(session: EventQnaSession, *, fields: tuple[str, ...] = ()) -> None:
    using = session._state.db or DEFAULT_DB_ALIAS
    previous_revision = session.revision
    session.revision = previous_revision + 1
    session.updated_at = timezone.now()
    values = {field: getattr(session, field) for field in fields}
    if _preserve_occurrence_room(session):
        values["is_event_override"] = True
    values.update(revision=session.revision, updated_at=session.updated_at)
    updated = (
        EventQnaSession.objects.using(using)
        .filter(pk=session.pk, revision=previous_revision)
        .update(**values)
    )
    if updated != 1:
        raise RevisionConflict(expected=previous_revision, actual=session.revision)
    _invalidate_poll_state_for_session(session.pk)
    if "state" in fields or ("q_total" in fields and session.q_total <= 1):
        note_model_write(Event)


def _preserve_occurrence_room(session: EventQnaSession) -> bool:
    if (
        session.event_id is None
        or session.is_event_override
        or EventCohort.objects.using(session._state.db)
        .filter(event_id=session.event_id, hosts_cohort_qna=True)
        .exists()
    ):
        return False
    session.is_event_override = True
    return True


@transaction.atomic
def set_event_qna_room(
    event_id: uuid.UUID | str | int,
    *,
    separate: bool,
    expected_session: str,
    expected_revision: int,
    audit_context: AuditWriteContext,
) -> None:
    """Choose the room for one occurrence, keeping the other room intact."""
    event = _event_row(event_id)
    event = Event.objects.select_for_update().get(pk=event.pk)
    if event.event_series_id is None:
        raise QnaError(400, "no_event_series", "This event has no series Q&A to inherit.")
    current = qna_session_for(event)
    _check_session_identity(current, expected_session)
    if current.revision != expected_revision:
        raise RevisionConflict(expected=expected_revision, actual=current.revision)
    own, _created = _get_or_create_session(event, using=DEFAULT_DB_ALIAS)
    if own.is_event_override == separate:
        return
    own.is_event_override = separate
    own.save(update_fields=("is_event_override", "updated_at"))
    note_model_write(Event)
    try:
        cache.delete(_poll_state_key(event.public_id))
    except Exception:
        pass
    _invalidate_poll_state_for_session(current.pk)
    _invalidate_poll_state_for_session(own.pk)
    _audit(
        "events.qna.room_scope_changed",
        own,
        audit_context=audit_context,
        metadata={"event_id": str(event.content_id), "separate": separate},
        using=DEFAULT_DB_ALIAS,
    )


def _check_session_identity(session: EventQnaSession, expected_session: str | None) -> None:
    if expected_session is not None and expected_session != str(session.pk):
        raise QnaError(409, "room_changed", "The event now uses another room. Refresh and retry.")


def _transition_locked(session: EventQnaSession, target: str) -> EventQnaSession:
    current = session.state
    if target == current:
        return session
    if target not in _TRANSITIONS.get(current, set()):
        raise QnaError(
            400,
            "invalid_transition",
            f"Cannot move a Q&A session from {current} to {target}.",
        )
    now = timezone.now()
    session.state = target
    session.state_changed_at = now
    session.archive_delete_at = (
        now + timedelta(days=ARCHIVE_DELETE_DAYS)
        if target == EventQnaSession.State.ARCHIVED
        else None
    )
    _bump_session(session, fields=("state", "state_changed_at", "archive_delete_at"))
    return session


def transition_session(
    event_id: uuid.UUID | str | int,
    target: str,
    *,
    using: str = DEFAULT_DB_ALIAS,
    audit_context: AuditWriteContext | None = None,
) -> EventQnaSession:
    with transaction.atomic(using=using):
        session = _qna_session(event_id, using=using)
        session = EventQnaSession.objects.using(using).select_related("event").get(pk=session.pk)
        _transition_locked(session, target)
        if audit_context is not None:
            _audit(
                "events.qna.lifecycle_changed",
                session,
                audit_context=audit_context,
                metadata={"state": session.state},
                using=using,
            )
        return session


def _clean_settings(raw: object, base: dict[str, Any] | None = None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise QnaError(400, "invalid_settings", "The Q&A settings are invalid.")
    result = {key: (base or {}).get(key, value) for key, value in DEFAULT_SETTINGS.items()}
    for key, value in raw.items():
        if key not in DEFAULT_SETTINGS:
            raise QnaError(400, "invalid_settings", "The Q&A settings are invalid.")
        if key in {"answered_placement", "default_sort"}:
            allowed = (
                {choice.value for choice in EventQnaSession.AnsweredPlacement}
                if key == "answered_placement"
                else {choice.value for choice in EventQnaSession.DefaultSort}
            )
            if value not in allowed:
                raise QnaError(400, "invalid_settings", "The Q&A settings are invalid.")
        elif not isinstance(value, bool):
            raise QnaError(400, "invalid_settings", "The Q&A settings are invalid.")
        result[key] = value
    if not result["allow_names"] and result["require_names"]:
        # The merged state, not each raw value, is what has to hold: with
        # names disallowed but required, _validate_name rejects every
        # possible answer and an open room can accept no question at all
        # (audit EVT-05).
        raise QnaError(400, "invalid_settings", "The Q&A settings are invalid.")
    return result


def _parse_expiry(value: object) -> Any:
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise QnaError(400, "invalid_request", "expires_at must be an RFC 3339 timestamp.")
    parsed = parse_datetime(value.replace("Z", "+00:00"))
    if parsed is None or timezone.is_naive(parsed):
        raise QnaError(400, "invalid_request", "expires_at must be an RFC 3339 timestamp.")
    return parsed


def update_session(
    event_id: uuid.UUID | str | int,
    payload: dict[str, Any],
    *,
    using: str = DEFAULT_DB_ALIAS,
    actor_role: str = "operator",
    expected_revision: int | None = None,
    expected_session: str | None = None,
    audit_context: AuditWriteContext | None = None,
) -> EventQnaSession:
    if actor_role == "cohost":
        # The pinned docs and tests disagree about co-host lifecycle/settings
        # authority.  The accepted website architecture deliberately chooses
        # the conservative rule until product/security resolves that conflict.
        raise QnaError(403, "cohost_scope", "A co-host may moderate questions only.")
    allowed = {"settings", "expires_at", "retention_days", "state"}
    if set(payload) - allowed:
        raise QnaError(400, "invalid_fields", "The Q&A settings are invalid.")
    with transaction.atomic(using=using):
        session = _qna_session(event_id, using=using)
        session = EventQnaSession.objects.using(using).get(pk=session.pk)
        _check_session_identity(session, expected_session)
        if expected_revision is not None and session.revision != expected_revision:
            raise RevisionConflict(expected=expected_revision, actual=session.revision)
        _refresh_expiry(session)
        if session.state == EventQnaSession.State.ARCHIVED and set(payload) - {"state"}:
            raise QnaError(409, "archived", "An archived session can only be reopened.")
        fields: list[str] = []
        if "settings" in payload:
            settings_value = _clean_settings(
                payload["settings"],
                {
                    "listed": session.listed,
                    "allow_names": session.allow_names,
                    "require_names": session.require_names,
                    "answered_placement": session.answered_placement,
                    "default_sort": session.default_sort,
                },
            )
            session.listed = settings_value["listed"]
            session.allow_names = settings_value["allow_names"]
            session.require_names = settings_value["require_names"]
            session.answered_placement = settings_value["answered_placement"]
            session.default_sort = settings_value["default_sort"]
            fields.extend(
                ["listed", "allow_names", "require_names", "answered_placement", "default_sort"]
            )
        if "expires_at" in payload:
            session.expires_at = _parse_expiry(payload["expires_at"])
            fields.append("expires_at")
        if "retention_days" in payload:
            value = payload["retention_days"]
            # EVT-07: indefinite retention is not enabled by accident
            # (event-qna-integration.md, "Retention").  The command boundary
            # accepts only the finite reviewed class; a privacy-owner decision
            # must precede any null/indefinite policy, so null is refused here
            # rather than silently persisted.  Existing rows are untouched.
            if value is None:
                raise QnaError(
                    400,
                    "retention_policy_required",
                    "retention_days must be a positive number of days; "
                    "indefinite retention requires an approved policy decision.",
                )
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise QnaError(400, "invalid_request", "retention_days must be at least 1.")
            session.retention_days = value
            fields.append("retention_days")
        if fields:
            _bump_session(session, fields=tuple(fields))
        if "state" in payload:
            _transition_locked(session, payload["state"])
        if audit_context is not None:
            _audit(
                "events.qna.session_updated",
                session,
                audit_context=audit_context,
                metadata={
                    "state": session.state,
                    "fields": sorted(set(fields) | ({"state"} if "state" in payload else set())),
                },
                using=using,
            )
        return session


def _validate_text(value: object) -> str:
    if not isinstance(value, str):
        raise QnaError(400, "invalid_request", "text must be 1 to 315 characters.")
    text = value.strip()
    if not 1 <= len(text) <= MAX_QUESTION_LENGTH:
        raise QnaError(400, "invalid_request", "text must be 1 to 315 characters.")
    return text


def _validate_name(value: object, session: EventQnaSession) -> str:
    if value in (None, ""):
        name = ""
    elif isinstance(value, str):
        name = value.strip()
    else:
        raise QnaError(400, "invalid_request", "The name is invalid.")
    if len(name) > MAX_NAME_LENGTH:
        raise QnaError(400, "invalid_request", "The name must be 60 characters or fewer.")
    if name and not session.allow_names:
        raise QnaError(400, "names_disabled", "This Q&A session does not accept names.")
    if not name and session.require_names:
        raise QnaError(400, "name_required", "This Q&A session requires a name.")
    return name


def _can_author_edit_digest(
    question: EventQnaQuestion,
    participant_hash: str | None,
    *,
    now: datetime,
) -> bool:
    if not participant_hash or question.participant_digest != participant_hash:
        return False
    if question.status != EventQnaQuestion.Status.VISIBLE or question.score > 1:
        return False
    return (question.created_at + timedelta(seconds=QUESTION_EDIT_WINDOW)) > now


def can_author_edit(question: EventQnaQuestion, participant: str | None, *, now=None) -> bool:
    digest = participant_digest(participant) if participant else None
    return _can_author_edit_digest(question, digest, now=now or timezone.now())


def _is_postgres(using: str) -> bool:
    from django.db import connections as _connections

    try:
        return _connections[using].vendor == "postgresql"
    except Exception:
        return False


def _vote_cte_tables() -> tuple[str, str, str, str]:
    return (
        EventQnaSession._meta.db_table,
        EventQnaQuestion._meta.db_table,
        EventQnaVote._meta.db_table,
        "event_registrants_eventcohort",
    )


def _question_budgets(
    session_id: object, participant: str, source_ip: str, public_budget: tuple[str, int, int] | None
) -> list[tuple[str, int, int]]:
    return [
        *([public_budget] if public_budget is not None else []),
        (f"question:{session_id}:{participant}", 10, 1),
        (f"question-hour:{session_id}:{participant}", 3600, 20),
        (f"question-ip:{source_ip}", 3600, 300),
    ]


def charge_question_attempt(
    session_id: object,
    participant: str,
    source_ip: str,
    *,
    public_budget: tuple[str, int, int] | None = None,
) -> None:
    retry = admit_rates(_question_budgets(session_id, participant, source_ip, public_budget))
    if retry is not None:
        raise QnaRateLimited(retry)


def submit_question(
    event_id: uuid.UUID | str | int,
    *,
    text: object,
    author_name: object = None,
    participant: str,
    expected_session: str | None = None,
    using: str = DEFAULT_DB_ALIAS,
    session: EventQnaSession | None = None,
    source_ip: str | None = None,
    public_budget: tuple[str, int, int] | None = None,
    public_preview: bool = False,
) -> EventQnaQuestion:
    if source_ip is not None and session is None:
        raise ValueError("A public submission requires the resolved session")
    if not participant:
        raise QnaError(400, "participant_required", "A participant identity is required.")
    # Reuse the view's already-resolved session: the pre-write event/room
    # reads rode the standby, and re-fetching them on the primary would put
    # ~20 statements back on the WireGuard primary (12.5-17.9s p95).
    if session is None:
        with transaction.atomic(using=using):
            resolved = _qna_session(event_id, using=using)
            resolved = EventQnaSession.objects.using(using).get(pk=resolved.pk)
            _check_session_identity(resolved, expected_session)
            _refresh_expiry(resolved)
            if resolved.state != EventQnaSession.State.OPEN:
                raise QnaError(
                    409, "questions_closed", "This Q&A session is not accepting questions."
                )
            clean_text = _validate_text(text)
            clean_name = _validate_name(author_name, resolved)
            digest = participant_digest(participant)
            return _submit_question_write(resolved, clean_text, clean_name, digest, using=using)
    # Only a valid, open PostgreSQL submission can combine the ordered
    # participant and IP budgets with the write. Charge rejected attempts
    # too, before returning a validation error or changing an expired room.
    admissions = []
    if source_ip is not None:
        if (
            _is_postgres(DEFAULT_DB_ALIAS)
            and session.state == EventQnaSession.State.OPEN
            and (session.expires_at is None or session.expires_at > timezone.now())
        ):
            admissions = _question_budgets(session.pk, participant, source_ip, public_budget)
        else:
            charge_question_attempt(session.pk, participant, source_ip, public_budget=public_budget)
    try:
        _check_session_identity(session, expected_session)
        _refresh_expiry(session)
        if session.state != EventQnaSession.State.OPEN:
            raise QnaError(409, "questions_closed", "This Q&A session is not accepting questions.")
        clean_text = _validate_text(text)
        clean_name = _validate_name(author_name, session)
    except QnaError:
        if admissions and source_ip is not None:
            charge_question_attempt(session.pk, participant, source_ip, public_budget=public_budget)
        raise
    digest = participant_digest(participant)
    # Writes always go to the primary even when the reused session object
    # itself was read from the standby.
    return _submit_question_write(
        session,
        clean_text,
        clean_name,
        digest,
        using=DEFAULT_DB_ALIAS,
        admissions=admissions,
        public_preview=public_preview,
    )


def _submit_question_write(
    session: EventQnaSession,
    clean_text: str,
    clean_name: str,
    digest: str,
    *,
    using: str,
    admissions: list[tuple[str, int, int]] | None = None,
    public_preview: bool = False,
) -> EventQnaQuestion:
    if _is_postgres(using):
        question = _submit_question_cte(
            session, clean_text, clean_name, digest, using=using, admissions=admissions
        )
        _submitted(session, question, public_preview)
        return question
    # SQLite/test fallback: no savepoint nesting, no refresh, no extra
    # exists. Question INSERT + self-vote INSERT + session bump = 3 writes
    # plus the reused session (0 reads here).
    with transaction.atomic(using=using):
        question = EventQnaQuestion.objects.using(using).create(
            question_id=opaque_id(),
            session_id=session.pk,
            text=clean_text,
            author_name=clean_name,
            participant_digest=digest,
            status=EventQnaQuestion.Status.VISIBLE,
            score=1,
        )
        EventQnaVote.objects.using(using).create(
            question_id=question.question_id,
            participant_digest=digest,
        )
        previous_revision = session.revision
        EventQnaSession.objects.using(using).filter(pk=session.pk).update(
            q_total=F("q_total") + 1,
            revision=previous_revision + 1,
            updated_at=timezone.now(),
        )
        session.q_total = (session.q_total or 0) + 1
        session.revision = previous_revision + 1
        # Mirror _preserve_occurrence_room without an extra read when the
        # room already overrides or has no event.
        if session.event_id is not None and not session.is_event_override:
            needs = (
                not EventCohort.objects.using(using)
                .filter(event_id=session.event_id, hosts_cohort_qna=True)
                .exists()
            )
            if needs:
                EventQnaSession.objects.using(using).filter(pk=session.pk).update(
                    is_event_override=True
                )
                session.is_event_override = True
        _submitted(session, question, public_preview)
        return question


def _submit_question_cte(
    session: EventQnaSession,
    clean_text: str,
    clean_name: str,
    digest: str,
    *,
    using: str,
    admissions: list[tuple[str, int, int]] | None = None,
) -> EventQnaQuestion:
    """Single-statement question submit on PostgreSQL (1 primary round trip)."""

    from django.db import connections as _connections

    session_table, question_table, vote_table, cohort_table = _vote_cte_tables()
    q = _connections[using].ops.quote_name
    new_qid = opaque_id()
    qt = q(question_table)
    st = q(session_table)
    vt = q(vote_table)
    ct = q(cohort_table)
    override_case = (
        f"is_event_override = CASE WHEN s.event_id IS NOT NULL "
        f"AND NOT s.is_event_override "
        f"AND NOT EXISTS (SELECT 1 FROM {ct} ec "
        f"WHERE ec.event_id = s.event_id AND ec.hosts_cohort_qna) "
        f"THEN TRUE ELSE s.is_event_override END "
    )
    # Gate the write on the primary row's current state. UPDATE rechecks
    # its predicate after waiting for a concurrent close, even if admission
    # first had to wait for another request's quota bucket.
    budget_sql, budget_params = _admission_sql(admissions or [], using=using)
    with _connections[using].cursor() as cursor:
        cursor.execute(
            f"WITH {budget_sql}, upd_s AS ("
            f"UPDATE {st} s SET q_total = s.q_total + 1, "
            f"revision = s.revision + 1, updated_at = NOW(), "
            f"{override_case}"
            "WHERE s.id = %s AND s.state = 'open' AND (SELECT retry FROM budget) IS NULL "
            "RETURNING revision, q_total"
            f"), new_q AS ("
            f"INSERT INTO {qt} "
            f"(question_id, session_id, text, author_name, "
            f"participant_digest, status, score, pinned, "
            f"created_at, answered_at) "
            f"SELECT %s, %s, %s, %s, %s, 'visible', 1, FALSE, "
            f"NOW(), NULL "
            f"WHERE EXISTS (SELECT 1 FROM upd_s) "
            f"RETURNING question_id, text, author_name, "
            f"participant_digest, status, score, pinned, "
            f"created_at, answered_at, session_id"
            f"), new_v AS ("
            f"INSERT INTO {vt} (question_id, participant_digest, "
            f"created_at) "
            f"SELECT (SELECT question_id FROM new_q), %s, NOW() "
            f"WHERE EXISTS (SELECT 1 FROM new_q) "
            f"ON CONFLICT (question_id, participant_digest) "
            f"DO NOTHING "
            f"RETURNING question_id"
            ") SELECT nq.question_id, nq.text, nq.author_name, "
            "nq.participant_digest, "
            "nq.status, nq.score, nq.pinned, nq.created_at, "
            "nq.answered_at, us.revision, us.q_total, budget.retry "
            "FROM budget LEFT JOIN new_q nq ON TRUE LEFT JOIN upd_s us ON TRUE",
            [
                *budget_params,
                str(session.pk),
                new_qid,
                str(session.pk),
                clean_text,
                clean_name,
                digest,
                digest,
            ],
        )
        row = cursor.fetchone()
    assert row is not None
    if row[-1] is not None:
        raise QnaRateLimited(row[-1])
    if row[0] is None:
        raise QnaError(409, "questions_closed", "This Q&A session is not accepting questions.")
    (
        qid,
        qtext,
        qname,
        qdigest,
        qstatus,
        qscore,
        qpinned,
        qcreated,
        qanswered,
        new_revision,
        new_total,
    ) = row[:-1]
    session.revision = int(new_revision)
    session.q_total = int(new_total)
    return EventQnaQuestion(
        question_id=qid,
        session_id=session.pk,
        text=qtext,
        author_name=qname,
        participant_digest=qdigest,
        status=qstatus,
        score=int(qscore),
        pinned=bool(qpinned),
        created_at=qcreated,
        answered_at=qanswered,
    )


def _submitted(session: EventQnaSession, question: EventQnaQuestion, public_preview: bool) -> None:
    preview = None
    if public_preview and question.status == EventQnaQuestion.Status.VISIBLE:
        # Never pass the model, author identity or participant-specific fields
        # to the relay. The authorized snapshot supplies attribution and order.
        preview = {
            "question_id": question.question_id,
            "text": question.text,
            "author_name": None,
            "score": 1,
            "status": "visible",
            "pinned": False,
            "created_at": question.created_at.isoformat(),
            "revision": session.revision,
        }
        if publish_committed_preview(
            session.pk, preview, _poll_sessmap_key(session.pk), _poll_state_key("")
        ):
            return
    _invalidate_poll_state_for_session(session.pk, preview=preview)


def _set_status_locked(
    session: EventQnaSession,
    question: EventQnaQuestion,
    target: str,
    *,
    using: str,
) -> EventQnaQuestion:
    if target not in QUESTION_STATUSES:
        raise QnaError(400, "invalid_status", "The question status is invalid.")
    current = question.status
    if current == target:
        return question
    # Deletion is terminal (event-qna-integration.md): a deleted question can
    # never be restored to a listed status.  Repeating the delete is a safe
    # no-op so a retried moderation command does not error.
    if current == EventQnaQuestion.Status.DELETED:
        if target == EventQnaQuestion.Status.DELETED:
            return question
        raise QnaError(409, "deleted", "A deleted question can no longer be changed.")
    question.status = target
    question.answered_at = timezone.now() if target == EventQnaQuestion.Status.ANSWERED else None
    if target in {EventQnaQuestion.Status.ANSWERED, EventQnaQuestion.Status.DELETED}:
        question.pinned = False
    question.save(using=using, update_fields=("status", "answered_at", "pinned"))
    if current == EventQnaQuestion.Status.ANSWERED:
        session.q_answered = max(0, session.q_answered - 1)
    if target == EventQnaQuestion.Status.ANSWERED:
        session.q_answered += 1
    if target == EventQnaQuestion.Status.DELETED:
        session.q_total = max(0, session.q_total - 1)
    _bump_session(session, fields=("q_total", "q_answered"))
    return question


def _set_pin_locked(
    session: EventQnaSession,
    question: EventQnaQuestion,
    pinned: bool,
    *,
    using: str,
) -> EventQnaQuestion:
    if question.status == EventQnaQuestion.Status.DELETED:
        raise QnaError(409, "deleted", "A deleted question cannot be pinned.")
    if pinned:
        EventQnaQuestion.objects.using(using).filter(
            session=session,
            pinned=True,
        ).exclude(pk=question.pk).update(pinned=False)
    question.pinned = bool(pinned)
    question.save(using=using, update_fields=("pinned",))
    _bump_session(session)
    return question


def update_question(
    event_id: uuid.UUID | str | int,
    question_id: str,
    payload: dict[str, Any],
    *,
    participant: str | None = None,
    moderator: bool = False,
    using: str = DEFAULT_DB_ALIAS,
    audit_context: AuditWriteContext | None = None,
    expected_revision: int | None = None,
    expected_session: str | None = None,
) -> EventQnaQuestion:
    with transaction.atomic(using=using):
        session = _qna_session(event_id, using=using)
        session = EventQnaSession.objects.using(using).get(pk=session.pk)
        _check_session_identity(session, expected_session)
        if session.state == EventQnaSession.State.ARCHIVED:
            raise QnaArchived()
        if expected_revision is not None and session.revision != expected_revision:
            # The session is the documented concurrency resource for question
            # moderation: it is the aggregate that owns the questions and its
            # revision is what both management adapters already carry (EVT-02).
            raise RevisionConflict(expected=expected_revision, actual=session.revision)
        try:
            question = EventQnaQuestion.objects.using(using).get(
                question_id=question_id, session=session
            )
        except EventQnaQuestion.DoesNotExist as exc:
            raise QnaNotFound() from exc
        # EVT-05: type-validate before any role check or set membership.  An
        # unhashable status value used to escape the safe error envelope as a
        # raw TypeError from set hashing on the author path too, and bool()
        # turned the JSON string "false" into a pin.  Explicit null status
        # keeps its established meaning: omitted.
        if "status" in payload:
            status_value = payload["status"]
            if status_value is not None and (
                not isinstance(status_value, str) or status_value not in QUESTION_STATUSES
            ):
                raise QnaError(400, "invalid_status", "The question status is invalid.")
        if "pinned" in payload and not isinstance(payload["pinned"], bool):
            raise QnaError(400, "invalid_fields", "The question update is invalid.")
        if not moderator:
            if not can_author_edit(question, participant):
                raise QnaError(403, "forbidden", "This question can no longer be changed.")
            if set(payload) - {"text", "status"} or payload.get("status") not in {None, "deleted"}:
                raise QnaError(403, "forbidden", "You may only edit or withdraw your question.")
        elif set(payload) - {"text", "status", "pinned"}:
            raise QnaError(400, "invalid_fields", "The question update is invalid.")
        if question.status == EventQnaQuestion.Status.DELETED and set(payload) - {"status"}:
            # Terminal state at the shared update boundary: only the status
            # path may touch a deleted question (repeat delete is a no-op,
            # restore is refused in the status transition itself), so no text
            # or pin write can reach a withdrawn row (audit EVT-04).
            raise QnaError(409, "deleted", "A deleted question can no longer be changed.")
        if "text" in payload:
            question.text = _validate_text(payload["text"])
            question.save(using=using, update_fields=("text",))
            _bump_session(session)
        if "status" in payload and payload["status"] is not None:
            _set_status_locked(session, question, payload["status"], using=using)
        if "pinned" in payload:
            if not moderator:
                raise QnaError(403, "forbidden", "Only moderators can pin questions.")
            _set_pin_locked(session, question, payload["pinned"], using=using)
        question.refresh_from_db(using=using)
        if audit_context is not None and moderator:
            _audit(
                "events.qna.question_moderated",
                session,
                audit_context=audit_context,
                metadata={
                    "question_id": question.question_id,
                    "status": question.status,
                    "pinned": question.pinned,
                },
                using=using,
            )
        return question


def vote_question(
    event_id: uuid.UUID | str | int,
    question_id: str,
    *,
    participant: str,
    add: bool,
    expected_session: str | None = None,
    using: str = DEFAULT_DB_ALIAS,
    session: EventQnaSession | None = None,
) -> tuple[int, bool]:
    if not participant:
        raise QnaError(400, "participant_required", "A participant identity is required.")
    digest = participant_digest(participant)
    # Reuse the view's already-resolved session instead of re-fetching
    # event + room + session on the primary (the 20.8 dbp pre-write cost).
    if session is None:
        with transaction.atomic(using=using):
            resolved = _qna_session(event_id, using=using)
            resolved = EventQnaSession.objects.using(using).get(pk=resolved.pk)
            _check_session_identity(resolved, expected_session)
            _refresh_expiry(resolved)
            if resolved.state != EventQnaSession.State.OPEN:
                raise QnaError(409, "voting_closed", "Voting is closed for this Q&A session.")
            return _vote_question_write(resolved, question_id, digest, add=add, using=using)
    _check_session_identity(session, expected_session)
    _refresh_expiry(session)
    if session.state != EventQnaSession.State.OPEN:
        raise QnaError(409, "voting_closed", "Voting is closed for this Q&A session.")
    # Writes always go to the primary even when the reused session object
    # itself was read from the standby; the CTE re-validates state and
    # question status on the primary.
    return _vote_question_write(session, question_id, digest, add=add, using=DEFAULT_DB_ALIAS)


def _vote_question_write(
    session: EventQnaSession, question_id: str, digest: str, *, add: bool, using: str
) -> tuple[int, bool]:
    if _is_postgres(using):
        return _vote_question_cte(session, question_id, digest, add=add, using=using)
    with transaction.atomic(using=using):
        try:
            question = EventQnaQuestion.objects.using(using).get(
                question_id=question_id, session_id=session.pk
            )
        except EventQnaQuestion.DoesNotExist as exc:
            raise QnaNotFound() from exc
        if question.status not in PUBLIC_STATUSES:
            raise QnaNotFound()
        old_score = int(question.score)
        if add:
            try:
                EventQnaVote.objects.using(using).create(
                    question_id=question.question_id, participant_digest=digest
                )
            except IntegrityError:
                # Already voted: true no-op, no revision burn (EVT-08).
                return old_score, True
            EventQnaQuestion.objects.using(using).filter(pk=question.pk).update(
                score=F("score") + 1
            )
            previous_revision = session.revision
            EventQnaSession.objects.using(using).filter(pk=session.pk).update(
                revision=previous_revision + 1, updated_at=timezone.now()
            )
            session.revision = previous_revision + 1
            _invalidate_poll_state_for_session(session.pk)
            return old_score + 1, True
        deleted, _ = (
            EventQnaVote.objects.using(using)
            .filter(question_id=question.question_id, participant_digest=digest)
            .delete()
        )
        if not deleted:
            return old_score, False
        new_score = max(0, old_score - 1)
        EventQnaQuestion.objects.using(using).filter(pk=question.pk).update(score=new_score)
        previous_revision = session.revision
        EventQnaSession.objects.using(using).filter(pk=session.pk).update(
            revision=previous_revision + 1, updated_at=timezone.now()
        )
        session.revision = previous_revision + 1
        _invalidate_poll_state_for_session(session.pk)
        return new_score, False


def _vote_question_cte(
    session: EventQnaSession, question_id: str, digest: str, *, add: bool, using: str
) -> tuple[int, bool]:
    """Single-statement vote toggle on PostgreSQL (1 primary round trip).

    The data-modifying CTE validates the question (same session, listable
    status) and the session state on the primary, inserts or deletes the vote,
    bumps ``score`` and atomically sets ``revision = revision + 1`` only when
    the vote actually changed. A repeated identical vote is a true no-op with
    no revision burn and no extra ``EXISTS`` round trip: ``voted`` equals
    ``add`` on every success.
    """

    from django.db import connections as _connections

    session_table, question_table, vote_table, cohort_table = _vote_cte_tables()
    q = _connections[using].ops.quote_name
    sid = str(session.pk)
    st = q(session_table)
    qt = q(question_table)
    vt = q(vote_table)
    ct = q(cohort_table)
    override_case = (
        f"is_event_override = CASE WHEN s.event_id IS NOT NULL "
        f"AND NOT s.is_event_override "
        f"AND NOT EXISTS (SELECT 1 FROM {ct} ec "
        f"WHERE ec.event_id = s.event_id AND ec.hosts_cohort_qna) "
        f"THEN TRUE ELSE s.is_event_override END "
    )
    if add:
        change_cte = (
            f"ins AS ("
            f"INSERT INTO {vt} (question_id, participant_digest, "
            f"created_at) "
            f"SELECT (SELECT qid FROM target), %s, NOW() "
            f"WHERE EXISTS (SELECT 1 FROM target) "
            f"AND EXISTS (SELECT 1 FROM sess) "
            f"ON CONFLICT (question_id, participant_digest) "
            f"DO NOTHING "
            f"RETURNING question_id"
            f"), upd_q AS ("
            f"UPDATE {qt} qq SET score = qq.score + 1 "
            f"WHERE qq.question_id = (SELECT qid FROM target) "
            f"AND EXISTS (SELECT 1 FROM ins) "
            f"RETURNING qq.score"
            f"), upd_s AS ("
            f"UPDATE {st} s SET revision = s.revision + 1, "
            f"updated_at = NOW(), "
            + override_case
            + "WHERE s.id = %s AND EXISTS (SELECT 1 FROM ins) "
            "RETURNING s.revision"
            ")"
        )
        change_count = "SELECT COUNT(*) FROM ins"
        params: list[Any] = [question_id, sid, sid, digest, sid, question_id]
    else:
        change_cte = (
            f"del AS ("
            f"DELETE FROM {vt} "
            f"WHERE question_id = (SELECT qid FROM target) "
            f"AND participant_digest = %s "
            f"AND EXISTS (SELECT 1 FROM sess) "
            f"RETURNING question_id"
            f"), upd_q AS ("
            f"UPDATE {qt} qq SET score = GREATEST(qq.score - 1, 0) "
            f"WHERE qq.question_id = (SELECT qid FROM target) "
            f"AND EXISTS (SELECT 1 FROM del) "
            f"RETURNING qq.score"
            f"), upd_s AS ("
            f"UPDATE {st} s SET revision = s.revision + 1, "
            f"updated_at = NOW(), "
            + override_case
            + "WHERE s.id = %s AND EXISTS (SELECT 1 FROM del) "
            "RETURNING s.revision"
            ")"
        )
        change_count = "SELECT COUNT(*) FROM del"
        params = [question_id, sid, sid, digest, sid, question_id]
    with _connections[using].cursor() as cursor:
        cursor.execute(
            f"WITH target AS ("
            f"SELECT qq.question_id AS qid FROM {q(question_table)} qq "
            f"WHERE qq.question_id = %s AND qq.session_id = %s "
            f"AND qq.status IN ('visible', 'answered')"
            f"), sess AS ("
            f"SELECT id FROM {q(session_table)} WHERE id = %s AND state = 'open'"
            f"), {change_cte} "
            f"SELECT "
            f"COALESCE((SELECT score FROM upd_q), "
            f"(SELECT score FROM {q(question_table)} WHERE question_id = %s)) AS score, "
            f"(SELECT COUNT(*) FROM target) AS found, "
            f"(SELECT COUNT(*) FROM sess) AS sess_open, "
            f"({change_count}) AS changed",
            params,
        )
        row = cursor.fetchone()
    if row is None:
        raise QnaNotFound()
    score, found, sess_open, changed = row
    if int(found or 0) == 0:
        raise QnaNotFound()
    if int(sess_open or 0) == 0:
        raise QnaError(409, "voting_closed", "Voting is closed for this Q&A session.")
    if int(changed or 0) > 0:
        _invalidate_poll_state_for_session(session.pk)
    return int(score or 0), bool(add)


QNA_POLL_STATE_TTL_SECONDS = 4.0
QNA_POLL_FULL_TTL_SECONDS = 4.0
QNA_POLL_SESSMAP_TTL_SECONDS = 300.0


def _poll_state_key(event_public_id: object) -> str:
    return f"qna:poll-state:v1:{event_public_id}"


def _poll_full_key(etag: str) -> str:
    return f"qna:poll-full:v1:{etag}"


def _poll_sessmap_key(session_pk: object) -> str:
    return f"qna:poll-sess:v1:{session_pk}"


def compute_poll_etag(
    *,
    session_pk: object,
    state: str,
    revision: int,
    answered_placement: str,
    effective_sort: str,
    statuses_key: str,
    moderator: bool,
    digest: str | None,
) -> str:
    """The list validator, computable from cached room fields with no SQL."""

    etag_base = (
        f"{session_pk}:{state}:{revision}:"
        f"{answered_placement}:{effective_sort}:{statuses_key}:"
        f"{int(bool(moderator))}:{digest or ''}"
    )
    return f'W/"{hashlib.sha256(etag_base.encode()).hexdigest()[:20]}"'


def get_cached_poll_state(event_public_id: object) -> dict[str, Any] | None:
    """The cached room fields for one event, or None on any miss/failure."""

    try:
        payload = cache.get(_poll_state_key(event_public_id))
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def store_cached_poll_state(event_public_id: object, payload: dict[str, Any]) -> None:
    """Cache room fields for ETag-without-DB 304s plus the reverse lookup."""

    try:
        cache.set(_poll_state_key(event_public_id), payload, QNA_POLL_STATE_TTL_SECONDS)
        session_pk = payload.get("session_pk")
        if session_pk is not None:
            cache.set(
                _poll_sessmap_key(session_pk),
                # Redis serializes plain integers as decimal bytes. This lets the
                # commit notification invalidate the mapped snapshot in Redis.
                int(str(event_public_id)),
                QNA_POLL_SESSMAP_TTL_SECONDS,
            )
    except Exception:
        pass


def get_cached_poll_full(etag: str) -> dict[str, Any] | None:
    """A cached short-TTL 200 payload keyed by its ETag, else None."""

    try:
        payload = cache.get(_poll_full_key(etag))
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def store_cached_poll_full(etag: str, payload: dict[str, Any]) -> None:
    try:
        cache.set(_poll_full_key(etag), payload, QNA_POLL_FULL_TTL_SECONDS)
    except Exception:
        pass


def _invalidate_poll_state_for_session(
    session_pk: object, *, preview: dict[str, Any] | None = None
) -> None:
    """Drop the cached room fields after a revision-bumping write.

    Old full-200 entries need no deletion: they are keyed by the old ETag,
    which a bumped revision never recomputes, so they expire unseen.
    Best-effort and fail-open; a missed delete only costs one DB poll.
    """

    def invalidate() -> None:
        try:
            public_id = cache.get(_poll_sessmap_key(session_pk))
            if public_id is not None:
                cache.delete(_poll_state_key(public_id))
        except Exception:
            pass

    invalidate()
    notify_after_commit(session_pk, invalidate, preview=preview)


def invalidate_poll_cache_for_event_public_id(public_id: object) -> None:
    """Drop the cached poll room after an Event-level access change.

    Archiving/unpublishing (``events/admin_services._unpublish_event``) or any
    ``Event.save()`` that flips ``status``/``required_level`` must not leave a
    warm public snapshot that still vouches the old ``is_published``/level
    fields: the warm path re-checks those fields from the snapshot with no
    SQL, so a stale snapshot would serve until its short TTL lapses.
    Best-effort and fail-open; full-200 entries keyed by the old ETag expire
    unseen within seconds once the state entry is gone.
    """

    if public_id is None:
        return
    try:
        cache.delete(_poll_state_key(public_id))
    except Exception:
        pass


def invalidate_poll_cache_for_event(event: Any) -> None:
    """Drop the cached poll room for one event row, if it has a public id."""

    public_id = getattr(event, "public_id", None)
    if public_id is not None:
        invalidate_poll_cache_for_event_public_id(public_id)


def _rank_questions(
    questions: list[EventQnaQuestion],
    *,
    sort: str,
    answered_placement: str,
) -> list[EventQnaQuestion]:
    if sort not in {choice.value for choice in EventQnaSession.DefaultSort}:
        raise QnaError(400, "invalid_sort", "sort must be popular or recent.")

    def base(question: EventQnaQuestion) -> tuple[Any, ...]:
        if sort == EventQnaSession.DefaultSort.RECENT:
            return (not question.pinned, -question.created_at.timestamp(), question.question_id)
        return (
            not question.pinned,
            -question.score,
            question.created_at.timestamp(),
            question.question_id,
        )

    ordered = sorted(questions, key=base)
    if answered_placement == EventQnaSession.AnsweredPlacement.BOTTOM:
        ordered.sort(key=lambda question: question.status == EventQnaQuestion.Status.ANSWERED)
    return ordered


def serialize_question(
    question: EventQnaQuestion,
    *,
    participant: str | None = None,
    voted: bool = False,
    participant_hash: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "question_id": question.question_id,
        "text": question.text,
        "author_name": question.author_name or None,
        "status": question.status,
        "score": int(question.score),
        "pinned": bool(question.pinned),
        "created_at": question.created_at.isoformat().replace("+00:00", "Z"),
        "answered_at": (
            question.answered_at.isoformat().replace("+00:00", "Z")
            if question.answered_at is not None
            else None
        ),
    }
    if participant is not None:
        digest = (
            participant_hash
            if participant_hash is not None
            else (participant_digest(participant) if participant else None)
        )
        result.update(
            {
                "own": bool(digest and question.participant_digest == digest),
                "voted": voted,
                "editable": _can_author_edit_digest(
                    question, digest if participant else None, now=now or timezone.now()
                ),
            }
        )
    return result


def list_questions(
    event_id: uuid.UUID | str | int,
    *,
    participant: str | None = None,
    moderator: bool = False,
    sort: str | None = None,
    statuses: set[str] | None = None,
    expected_session: str | None = None,
    using: str = DEFAULT_DB_ALIAS,
    session: EventQnaSession | None = None,
    check_votes: bool = True,
    if_none_match: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int], str, EventQnaSession]:
    if session is None:
        session = _qna_session(event_id, using=using)
    _check_session_identity(session, expected_session)
    if session.state == EventQnaSession.State.ARCHIVED and not moderator:
        raise QnaArchived()
    if session.state == EventQnaSession.State.DRAFT and not moderator:
        raise QnaNotFound()
    session = _refresh_expiry(session)
    selected_statuses = set(statuses) if statuses else set(PUBLIC_STATUSES)
    # Deleted is terminal and excluded from every collection, moderator ones
    # included; a requested deleted filter is not a listable status.
    if EventQnaQuestion.Status.DELETED in selected_statuses:
        raise QnaError(400, "invalid_status", "The question status is invalid.")
    if not selected_statuses.issubset(QUESTION_STATUSES):
        raise QnaError(400, "invalid_status", "The question status is invalid.")
    if not moderator:
        selected_statuses &= PUBLIC_STATUSES
    effective_sort = sort or session.default_sort
    if effective_sort not in {choice.value for choice in EventQnaSession.DefaultSort}:
        raise QnaError(400, "invalid_sort", "sort must be popular or recent.")
    # Revision-only ETag fast-path: the revision bumps on every mutation
    # that can change the list (submit, vote, update, pin, lifecycle,
    # expiry), so the ETag is a pure function of
    # (room, state, revision, placement, sort, statuses, moderator,
    # participant) and needs no question rows to compute. The room (session
    # pk) rides along so an admin room switch (separate/combine, which flips
    # is_event_override without bumping any revision) still invalidates
    # validators. The participant discriminator is the HMAC digest, never
    # the raw token: per-participant voted/own flags ride the same validator,
    # so a validator reused across a cookie-identity change must not match.
    # When the client already holds the ETag for the current revision,
    # answer 304 with no question query. The view serves this from the
    # short-TTL room snapshot with zero SQL; reached directly, this service
    # path only needs the already-resolved session (no question read).
    read_db = session._state.db or using
    # Fresh cookies never had a vote to overlay, so they share one digest
    # (and one cached 200) instead of one validator per minted token.
    digest = participant_digest(participant) if (participant and check_votes) else None
    statuses_key = ",".join(sorted(selected_statuses))
    etag = compute_poll_etag(
        session_pk=session.pk,
        state=session.state,
        revision=session.revision,
        answered_placement=session.answered_placement,
        effective_sort=effective_sort,
        statuses_key=statuses_key,
        moderator=moderator,
        digest=digest,
    )
    if if_none_match is not None and if_none_match == etag:
        fast_counts = {
            "visible": max(0, int(session.q_total or 0) - int(session.q_answered or 0)),
            "answered": int(session.q_answered or 0),
        }
        return [], fast_counts, etag, session
    questions_qs = EventQnaQuestion.objects.using(read_db).filter(
        session_id=session.pk,
        status__in=selected_statuses,
    )
    if digest and check_votes:
        questions_qs = questions_qs.annotate(
            _participant_voted=Exists(
                EventQnaVote.objects.using(read_db).filter(
                    question_id=OuterRef("pk"),
                    participant_digest=digest,
                )
            )
        )
    raw = list(questions_qs.order_by())
    ordered = _rank_questions(
        raw,
        sort=effective_sort,
        answered_placement=session.answered_placement,
    )
    counts = {
        "visible": sum(question.status == EventQnaQuestion.Status.VISIBLE for question in raw),
        "answered": sum(question.status == EventQnaQuestion.Status.ANSWERED for question in raw),
    }
    # UX-07: the ETag validates the whole representation, not just the
    # question rows. State and revision ride along so a lifecycle change
    # (close, reopen, expiry) reaches already-open rooms as a 200 with the
    # new state instead of a 304 that would leave a closed room looking
    # open; placement and the effective sort decide the ordering the ETag
    # vouches for, which matters because one client reuses its validator
    # across sort selections.
    now = timezone.now()
    items = [
        serialize_question(
            question,
            participant=participant,
            voted=bool(getattr(question, "_participant_voted", False)),
            participant_hash=digest,
            now=now,
        )
        for question in ordered
    ]
    return items, counts, etag, session


def create_cohost(
    event_id: uuid.UUID | str | int,
    *,
    name: object = None,
    passcode: object = None,
    actor_ref: str,
    using: str = DEFAULT_DB_ALIAS,
    audit_context: AuditWriteContext | None = None,
) -> dict[str, Any]:
    requested = normalize_cohost_name(name)
    if requested and COHOST_NAME_RE.fullmatch(requested) is None:
        raise QnaError(400, "invalid_name", "The co-host link name is invalid.")
    supplied = str(passcode).strip() if passcode not in (None, "") else new_passcode()
    if len(normalize_passcode(supplied)) < 6:
        raise QnaError(400, "invalid_passcode", "A co-host passcode is too short.")
    with transaction.atomic(using=using):
        event = _event_row(event_id, using=using)
        session = qna_session_for(event, using=using)
        session = EventQnaSession.objects.using(using).get(pk=session.pk)
        if session.state == EventQnaSession.State.ARCHIVED:
            raise QnaArchived()
        invite_name = requested
        for _ in range(5):
            if not invite_name:
                invite_name = f"{opaque_id()[:4].lower()}-{opaque_id()[:4].lower()}"
            try:
                invite = EventQnaCohostInvite.objects.using(using).create(
                    invite_id=opaque_id(),
                    session=session,
                    name=invite_name,
                    passcode_digest=passcode_digest(supplied),
                    created_by_ref=actor_ref,
                )
            except IntegrityError:
                if requested:
                    raise QnaError(
                        409,
                        "name_taken",
                        "This session already has that co-host link.",
                    ) from None
                invite_name = ""
                continue
            break
        else:
            raise QnaError(503, "name_exhausted", "A co-host link could not be allocated.")
        if _preserve_occurrence_room(session):
            session.save(using=using, update_fields=("is_event_override",))
        if audit_context is not None:
            _audit(
                "events.qna.cohost_created",
                session,
                audit_context=audit_context,
                metadata={"invite_id": invite.invite_id},
                using=using,
            )
        return {
            "invite_id": invite.invite_id,
            "name": invite.name,
            "passcode": supplied,
            "join_url": f"{event_qna_path(event)}/cohost/{invite.name}/",
            "created_at": invite.created_at.isoformat().replace("+00:00", "Z"),
        }


def redeem_cohost(
    event_id: uuid.UUID | str | int,
    name: object,
    passcode: object,
    *,
    user: Any = None,
    using: str = DEFAULT_DB_ALIAS,
) -> tuple[EventQnaCohostInvite | None, str | None]:
    generic = "That link and passcode do not match. Check them with the host."
    try:
        session = _public_session(event_id, user=user, using=using)
    except QnaError as error:
        return None, error.message
    normalized_name = normalize_cohost_name(name)
    invite = (
        EventQnaCohostInvite.objects.using(using)
        .filter(session=session, name=normalized_name, revoked_at__isnull=True)
        .first()
    )
    if invite is None or not passcode_matches(passcode, invite.passcode_digest):
        return None, generic
    return invite, None


def cohost_for_request(
    session_id: uuid.UUID | str, token: object, *, using: str = DEFAULT_DB_ALIAS
) -> EventQnaCohostInvite | None:
    from .security import cohost_claim

    claim = cohost_claim(token)
    if claim is None or not constant_time_equals(claim[0], str(session_id)):
        return None
    try:
        parsed_session_id = uuid.UUID(str(session_id))
    except ValueError:
        return None
    return (
        EventQnaCohostInvite.objects.using(using)
        .filter(invite_id=claim[1], session_id=parsed_session_id, revoked_at__isnull=True)
        .first()
    )


def revoke_cohost(
    event_id: uuid.UUID | str | int,
    invite_id: str,
    *,
    using: str = DEFAULT_DB_ALIAS,
    audit_context: AuditWriteContext | None = None,
) -> None:
    with transaction.atomic(using=using):
        session = _qna_session(event_id, using=using)
        invite = (
            EventQnaCohostInvite.objects.using(using)
            .filter(session=session, invite_id=invite_id, revoked_at__isnull=True)
            .first()
        )
        if invite is None:
            raise QnaNotFound()
        invite.revoked_at = timezone.now()
        invite.save(using=using, update_fields=("revoked_at",))
        if audit_context is not None:
            _audit(
                "events.qna.cohost_revoked",
                session,
                audit_context=audit_context,
                metadata={"invite_id": invite.invite_id},
                using=using,
            )


def admit_rate(
    scope: str, *, window_seconds: int, limit: int, using: str = DEFAULT_DB_ALIAS
) -> int | None:
    """Admit a fixed-window anonymous action and return retry seconds on denial."""

    if not scope or window_seconds < 1 or limit < 1:
        raise ValueError("invalid Q&A rate-limit arguments")
    now = timezone.now()
    epoch = int(now.timestamp())
    bucket = datetime.fromtimestamp(epoch - (epoch % window_seconds), tz=UTC)
    scope_digest = hashlib.sha256(f"{settings.SECRET_KEY}:{scope}".encode()).hexdigest()
    # Single-statement UPSERT: one primary round trip per admission instead of
    # get + create + conditional update (event-qna-vote-post-get-speed). The
    # conditional UPDATE only fires while the bucket is under budget; when the
    # row already hit the limit the statement touches it but returns no row,
    # which is the denial signal. Works on PostgreSQL and SQLite (both support
    # ON CONFLICT ... WHERE ... RETURNING).
    from django.db import connections as _connections

    # The ORM stores aware datetimes as naive UTC strings on SQLite; a raw
    # cursor with an aware value stores a different string, so the ON CONFLICT
    # target never matches and seeded buckets duplicate instead of denying.
    # Match the ORM storage exactly on non-PostgreSQL backends.
    if _connections[using].vendor != "postgresql":
        bucket = bucket.replace(tzinfo=None)
    table = EventQnaRateLimit._meta.db_table
    quoted = _connections[using].ops.quote_name(table)
    with _connections[using].cursor() as cursor:
        cursor.execute(
            f"INSERT INTO {quoted} "
            "(scope_digest, window_seconds, window_started_at, hits) "
            "VALUES (%s, %s, %s, 1) "
            f"ON CONFLICT (scope_digest, window_seconds, "
            "window_started_at) "
            f"DO UPDATE SET hits = {quoted}.hits + 1 "
            f"WHERE {quoted}.hits < %s "
            "RETURNING hits",
            [scope_digest, window_seconds, bucket, limit],
        )
        row = cursor.fetchone()
    if row is None:
        return max(1, window_seconds - (epoch % window_seconds))
    return None


def admit_rates(
    admissions: list[tuple[str, int, int]], *, using: str = DEFAULT_DB_ALIAS
) -> int | None:
    """Admit a chain of fixed-window anonymous actions in order.

    Each budget is admitted exactly as ``admit_rate`` would; the first
    exhausted budget ends the chain and the later budgets are never charged,
    so the denial scope, retry window, and bucket contents match calling
    ``admit_rate`` in sequence. On PostgreSQL the chain is one primary round
    trip (event-qna-submit-post-speed); other backends fall back to the
    sequential calls.
    """

    if not admissions:
        return None
    # Fail fast before any write: every tuple must satisfy the same rules
    # ``admit_rate`` enforces per call, and a duplicate (scope, window_seconds)
    # pair would make two CTE UPSERTs hit the same conflict row in one
    # statement, which PostgreSQL rejects ("cannot affect row a second time").
    seen_pairs: set[tuple[str, int]] = set()
    for scope, window_seconds, limit in admissions:
        if not scope or window_seconds < 1 or limit < 1:
            raise ValueError("invalid Q&A rate-limit arguments")
        pair = (scope, window_seconds)
        if pair in seen_pairs:
            raise ValueError("duplicate Q&A rate-limit scope and window seconds")
        seen_pairs.add(pair)
    if _is_postgres(using):
        from django.db import connections

        sql, params = _admission_sql(admissions, using=using)
        with connections[using].cursor() as cursor:
            cursor.execute(f"WITH {sql} SELECT retry FROM budget", params)
            row = cursor.fetchone()
        assert row is not None
        return row[0]
    for scope, window_seconds, limit in admissions:
        denied = admit_rate(scope, window_seconds=window_seconds, limit=limit, using=using)
        if denied is not None:
            return denied
    return None


def _admission_sql(admissions: list[tuple[str, int, int]], *, using: str) -> tuple[str, list[Any]]:
    """One-statement ordered admission chain on PostgreSQL.

    Every budget is the same single-row UPSERT ``admit_rate`` runs; each
    later INSERT is gated on ``WHERE EXISTS (SELECT 1 FROM <previous>)`` so
    evaluation follows the chain order and a denied budget charges nothing
    after it. One clock instant buckets the whole chain, which the
    sequential calls computed per admission (a boundary-straddling request
    could split its buckets across two windows by microseconds).
    """

    from django.db import connections as _connections

    if not admissions:
        return "budget AS (SELECT NULL::integer AS retry)", []
    table = EventQnaRateLimit._meta.db_table
    quoted = _connections[using].ops.quote_name(table)
    conflict = (
        f"ON CONFLICT (scope_digest, window_seconds, window_started_at) "
        f"DO UPDATE SET hits = {quoted}.hits + 1 WHERE {quoted}.hits < %s "
        "RETURNING hits"
    )
    now = timezone.now()
    epoch = int(now.timestamp())
    ctes: list[str] = []
    params: list[Any] = []
    for index, (scope, window_seconds, limit) in enumerate(admissions):
        bucket = datetime.fromtimestamp(epoch - (epoch % window_seconds), tz=UTC)
        scope_digest = hashlib.sha256(f"{settings.SECRET_KEY}:{scope}".encode()).hexdigest()
        values = "VALUES (%s, %s, %s, 1)"
        if index:
            values = f"SELECT %s, %s, %s, 1 WHERE EXISTS (SELECT 1 FROM adm{index - 1})"
        ctes.append(
            f"adm{index} AS (INSERT INTO {quoted} "
            "(scope_digest, window_seconds, window_started_at, hits) "
            f"{values} {conflict})"
        )
        params.extend([scope_digest, window_seconds, bucket, limit])
    # The first exhausted budget determines Retry-After. A single output
    # row also distinguishes denial from a room that closed before the write.
    conditions = []
    for index, (_, window_seconds, _) in enumerate(admissions):
        conditions.append(f"WHEN NOT EXISTS (SELECT 1 FROM adm{index}) THEN %s::integer")
        params.append(max(1, window_seconds - (epoch % window_seconds)))
    ctes.append(f"budget AS (SELECT CASE {' '.join(conditions)} END AS retry)")
    return ", ".join(ctes), params


def prune_expired_rate_buckets(
    *, now: datetime | None = None, using: str = DEFAULT_DB_ALIAS, batch_size: int = 5_000
) -> int:
    """Delete rate buckets whose window has fully elapsed; return the count.

    EVT-07: an IP-derived identity is hashed, but hashing is not deletion --
    without this, expired counters accumulate forever.  The policy derives
    from each bucket's own window: a row is eligible exactly once its whole
    window has passed (``window_started_at + window_seconds <= now``), so an
    active window's counter is never altered and an in-flight admission never
    loses its budget.  Bounded and resumable: one run deletes at most
    ``batch_size`` rows across the distinct windows present, so a backlog
    drains over scheduled runs instead of in one unbounded delete.
    """

    current = now or timezone.now()
    total = 0
    window_lengths = list(
        EventQnaRateLimit.objects.using(using).values_list("window_seconds", flat=True).distinct()
    )
    for seconds in window_lengths:
        if total >= batch_size:
            break
        horizon = current - timedelta(seconds=seconds)
        stale_ids = list(
            EventQnaRateLimit.objects.using(using)
            .filter(window_seconds=seconds, window_started_at__lte=horizon)
            .values_list("id", flat=True)[: batch_size - total]
        )
        if not stale_ids:
            continue
        deleted, _ = EventQnaRateLimit.objects.using(using).filter(id__in=stale_ids).delete()
        total += deleted
    return total


def _expired_rate_bucket_count(now: datetime, *, using: str = DEFAULT_DB_ALIAS) -> int:
    """How many buckets' whole window is over, per distinct window length."""

    total = 0
    window_lengths = (
        EventQnaRateLimit.objects.using(using).values_list("window_seconds", flat=True).distinct()
    )
    for seconds in window_lengths:
        total += (
            EventQnaRateLimit.objects.using(using)
            .filter(
                window_seconds=seconds,
                window_started_at__lte=now - timedelta(seconds=seconds),
            )
            .count()
        )
    return total


def retention_inventory(*, using: str = DEFAULT_DB_ALIAS) -> dict[str, int]:
    """Aggregate counts for the retention decision gate (EVT-07).

    Dry-run visibility before any approved cleanup rollout: how many archived
    sessions carry a delete deadline, how many of those are past due, how many
    sessions hold indefinite retention, and how many rate buckets have fully
    expired.  Aggregate-only -- no event, question, or participant material is
    selected or returned.
    """

    current = timezone.now()
    return {
        "archived_with_delete_deadline": EventQnaSession.objects.using(using)
        .filter(state=EventQnaSession.State.ARCHIVED, archive_delete_at__isnull=False)
        .count(),
        "archived_past_delete_deadline": EventQnaSession.objects.using(using)
        .filter(
            state=EventQnaSession.State.ARCHIVED,
            archive_delete_at__isnull=False,
            archive_delete_at__lte=current,
        )
        .count(),
        "indefinite_retention_sessions": EventQnaSession.objects.using(using)
        .filter(retention_days__isnull=True)
        .count(),
        "expired_rate_buckets": _expired_rate_bucket_count(current, using=using),
    }


def event_qna_path(event: Event) -> str:
    if event.public_id is None:
        raise QnaNotFound()
    return f"/events/{event.public_id}/{event.slug}/qna"


def event_qna_share_url(event: Event, session: EventQnaSession | None = None) -> str:
    """The absolute Q&A link a host shares, and the one the QR code encodes.

    The two have to be the same string: a QR code that resolved anywhere other
    than the shared link would send a room full of people to the wrong page.
    """

    room = session or qna_session_for(event)
    if room.series_id is not None:
        path = series_qna_path(room)
    elif room.event_id != event.pk:
        path = f"{event_qna_path(room.event)}/"
    else:
        path = f"{event_qna_path(event)}/"
    return f"{get_str_setting('site.origin.canonical')}{path}"


def serialize_public_config(
    session: EventQnaSession, *, event: Event | None = None, moderator: bool = False
) -> dict[str, Any]:
    """The exact participant-facing Q&A configuration (audit EVT-09).

    The public frontend is coupled to this schema and nothing broader: an
    explicit allowlist of the contract, canonical relative paths, the session
    state and its public settings, the fixed text limit, and the capability
    flags and banner the page renders.  Internal management identities (the
    Event and Q&A session UUIDs), the revision, retention and expiry internals,
    live counters, and every other management field are absent by construction
    rather than popped off afterwards, so a future management serializer
    expansion cannot silently widen public exposure.  The public identity of an
    event stays its positive public id and slug, carried inside the paths.

    An authorized host viewing a public surface gets exactly one permitted
    addition -- the host links -- and nothing else from the management DTO.
    """

    event = event or session.event
    assert event is not None
    open_now = session.state == EventQnaSession.State.OPEN
    config: dict[str, Any] = {
        "contract": "qna.v1",
        "api_base": f"{event_qna_path(event)}/api",
        "share_url": event_qna_share_url(event, session),
        "qr_url": f"{event_qna_path(event)}/qr.svg",
        "state": session.state,
        "settings": {
            "listed": session.listed,
            "allow_names": session.allow_names,
            "require_names": session.require_names,
            "answered_placement": session.answered_placement,
            "default_sort": session.default_sort,
        },
        "max_length": MAX_QUESTION_LENGTH,
        "can_ask": open_now,
        "can_vote": open_now,
        "banner": "" if open_now else "Questions are closed for this session.",
    }
    if moderator:
        config["host_links"] = {
            "studio": f"/studio/events/{event.id}/qna/",
            "api": f"{event_qna_path(event)}/api/questions/",
        }
    return config


def serialize_session(
    session: EventQnaSession,
    *,
    event: Event | None = None,
    moderator: bool = False,
    include_questions: bool = False,
    using: str = DEFAULT_DB_ALIAS,
) -> dict[str, Any]:
    event = event or session.event
    assert event is not None
    result: dict[str, Any] = {
        "contract": "qna.v1",
        "api_base": f"{event_qna_path(event)}/api",
        "max_length": MAX_QUESTION_LENGTH,
        "session_id": str(session.id),
        # The exposed event identity is the site UUID (content_id); the
        # integer row key stays internal to the shared schema.
        "event_id": str(event.content_id),
        "state": session.state,
        "settings": {
            "listed": session.listed,
            "allow_names": session.allow_names,
            "require_names": session.require_names,
            "answered_placement": session.answered_placement,
            "default_sort": session.default_sort,
        },
        "share_url": event_qna_share_url(event, session),
        "qr_url": f"{event_qna_path(event)}/qr.svg",
        "present_url": f"/events/{event.public_id}/{event.slug}/qna/present/",
        "expires_at": session.expires_at.isoformat().replace("+00:00", "Z")
        if session.expires_at
        else None,
        "retention_days": session.retention_days,
        "counts": {"questions": int(session.q_total), "answered": int(session.q_answered)},
        "revision": session.revision,
    }
    if moderator:
        result.update(
            {
                "can_ask": session.state == EventQnaSession.State.OPEN,
                "can_vote": session.state == EventQnaSession.State.OPEN,
                "host_links": {
                    "studio": f"/studio/events/{event.id}/qna/",
                    "api": f"{event_qna_path(event)}/api/questions/",
                },
            }
        )
    if include_questions:
        items, counts, etag, _ = list_questions(
            event.id,
            moderator=moderator,
            sort=session.default_sort,
            expected_session=str(session.pk),
            using=using,
            session=session,
        )
        result.update({"items": items, "counts": counts, "etag": etag})
    return result


def admin_event_qna(
    event_id: uuid.UUID | str | int, *, using: str = DEFAULT_DB_ALIAS
) -> dict[str, Any]:
    event = _event_row(event_id, using=using)
    session = qna_session_for(event, using=using)
    return serialize_session(
        session, event=event, moderator=True, include_questions=True, using=using
    )


def _audit(
    action: str,
    session: EventQnaSession,
    *,
    audit_context: AuditWriteContext,
    metadata: dict[str, Any],
    using: str,
) -> None:
    # This allowlist intentionally excludes question text, names, participant
    # digests, passcodes, co-host cookies, and share tokens.
    record_audit_event(
        action=action,
        target_type="events.qna_session",
        target_id=session.id,
        target_label="event-qna",
        outcome="succeeded",
        context=audit_context,
        metadata=metadata,
        using=using,
    )
