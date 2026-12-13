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
from .errors import QnaArchived, QnaError, QnaNotFound
from .ids import normalize_cohost_name, normalize_passcode, opaque_id
from .models import (
    EventQnaCohostInvite,
    EventQnaQuestion,
    EventQnaRateLimit,
    EventQnaSession,
    EventQnaVote,
)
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


def _question_digest(question: EventQnaQuestion) -> str:
    return (
        f"{question.question_id}:{question.text}:{question.status}:{question.score}:"
        f"{int(question.pinned)}:{question.answered_at or ''}"
    )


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


def submit_question(
    event_id: uuid.UUID | str | int,
    *,
    text: object,
    author_name: object = None,
    participant: str,
    expected_session: str | None = None,
    using: str = DEFAULT_DB_ALIAS,
) -> EventQnaQuestion:
    if not participant:
        raise QnaError(400, "participant_required", "A participant identity is required.")
    with transaction.atomic(using=using):
        session = _qna_session(event_id, using=using)
        session = EventQnaSession.objects.using(using).get(pk=session.pk)
        _check_session_identity(session, expected_session)
        _refresh_expiry(session)
        if session.state != EventQnaSession.State.OPEN:
            raise QnaError(409, "questions_closed", "This Q&A session is not accepting questions.")
        question = EventQnaQuestion.objects.using(using).create(
            question_id=opaque_id(),
            session=session,
            text=_validate_text(text),
            author_name=_validate_name(author_name, session),
            participant_digest=participant_digest(participant),
            status=EventQnaQuestion.Status.VISIBLE,
            score=0,
        )
        EventQnaVote.objects.using(using).create(
            question=question,
            participant_digest=question.participant_digest,
        )
        question.score = 1
        question.save(using=using, update_fields=("score",))
        session.q_total += 1
        _bump_session(session, fields=("q_total",))
        return question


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
) -> tuple[int, bool]:
    if not participant:
        raise QnaError(400, "participant_required", "A participant identity is required.")
    digest = participant_digest(participant)
    with transaction.atomic(using=using):
        session = _qna_session(event_id, using=using)
        session = EventQnaSession.objects.using(using).get(pk=session.pk)
        _check_session_identity(session, expected_session)
        _refresh_expiry(session)
        if session.state != EventQnaSession.State.OPEN:
            raise QnaError(409, "voting_closed", "Voting is closed for this Q&A session.")
        try:
            question = EventQnaQuestion.objects.using(using).get(
                question_id=question_id, session=session
            )
        except EventQnaQuestion.DoesNotExist as exc:
            raise QnaNotFound() from exc
        if question.status not in PUBLIC_STATUSES:
            raise QnaNotFound()
        existing = (
            EventQnaVote.objects.using(using)
            .filter(question=question, participant_digest=digest)
            .first()
        )
        changed = False
        if add and existing is None:
            try:
                with transaction.atomic(using=using):
                    EventQnaVote.objects.using(using).create(
                        question=question, participant_digest=digest
                    )
            except IntegrityError:
                pass
            else:
                question.score = F("score") + 1
                question.save(using=using, update_fields=("score",))
                changed = True
        elif not add and existing is not None:
            existing.delete()
            question.score = max(0, question.score - 1)
            question.save(using=using, update_fields=("score",))
            changed = True
        question.refresh_from_db(using=using)
        # A repeated identical vote is a true no-op: the session revision is
        # the concurrency resource every adapter preconditions on, so burning
        # it on nothing would invalidate other actors' forms and ETags for no
        # state change (audit EVT-08).
        if changed:
            _bump_session(session)
        voted = (
            EventQnaVote.objects.using(using)
            .filter(question=question, participant_digest=digest)
            .exists()
        )
        return question.score, voted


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
    read_db = session._state.db or using
    digest = participant_digest(participant) if participant else None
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
    digest_builder = hashlib.sha256()
    digest_builder.update(
        f"{session.state}:{session.revision}:{session.answered_placement}:"
        f"{effective_sort}:".encode()
    )
    for question in ordered:
        digest_builder.update(_question_digest(question).encode("utf-8"))
    etag = f'W/"{digest_builder.hexdigest()[:20]}"'
    if if_none_match is not None and if_none_match == etag:
        return [], counts, etag, session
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
    with transaction.atomic(using=using):
        try:
            row = EventQnaRateLimit.objects.using(using).get(
                scope_digest=scope_digest,
                window_seconds=window_seconds,
                window_started_at=bucket,
            )
        except EventQnaRateLimit.DoesNotExist:
            try:
                with transaction.atomic(using=using):
                    row = EventQnaRateLimit.objects.using(using).create(
                        scope_digest=scope_digest,
                        window_seconds=window_seconds,
                        window_started_at=bucket,
                        hits=0,
                    )
            except IntegrityError:
                row = EventQnaRateLimit.objects.using(using).get(
                    scope_digest=scope_digest,
                    window_seconds=window_seconds,
                    window_started_at=bucket,
                )
        if row.hits >= limit:
            return max(1, window_seconds - (epoch % window_seconds))
        updated = (
            EventQnaRateLimit.objects.using(using)
            .filter(pk=row.pk, hits__lt=limit)
            .update(hits=F("hits") + 1)
        )
        if updated == 0:
            return max(1, window_seconds - (epoch % window_seconds))
    return None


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
