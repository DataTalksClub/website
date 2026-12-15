"""Isolated livestream rehearsals for DataOps (no Event, no mail, no public listing).

Contract (coordinator v16):
  POST /api/v1/admin/livestream-rehearsals
    {idempotency_key, scheduled_start ISO8601, title?, zoom_meeting_id?}
  GET /api/v1/admin/livestream-rehearsals/<id>  (read-only)
  Response: {rehearsal: {id, state, privacy, scheduled_start, watch_url,
    zoom_join_url, zoom_livestream_configured, thumbnail_set, ...}}

Rules enforced here (acceptance criteria):
* privacy is hard-coded ``unlisted``; the request cannot set it;
* title must look like a test (contains ``test``, case-insensitive);
* before scheduled_start - 60 min there is no broadcast/watch link;
* preparation sends ``privacy="unlisted"`` as the very first Dapier write,
  confirms authoritative provider privacy via ``check`` readback only (the
  prepare response is never trusted for privacy), and fails closed otherwise;
* a caller-supplied Zoom meeting is marked untrusted and must be confirmed
  an isolated fixture by the provider before anything is bound or shared;
  automated meetings are created isolated by the provider itself;
* the 1280x720 poster is drawn and uploaded in the same prepare pass and
  ``prepared`` requires provider-confirmed thumbnail + authoritative Unlisted;
* finishing preserves the broadcast/watch URL; ``delete`` is never called.
"""

from __future__ import annotations

import base64
import hashlib
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from . import dapier, recovery
from .dapier import DapierError
from .models import LivestreamRehearsal

PREPARE_LEAD = timedelta(minutes=60)
REHEARSAL_DURATION = timedelta(hours=1)
RETRY_WINDOW = timedelta(minutes=15)
MAX_ATTEMPTS = 6
THUMBNAIL_RETRY = timedelta(minutes=3)

_ZOOM_ID = re.compile(r"[0-9]{9,12}")
_TEST_TOKEN = re.compile(r"test", re.IGNORECASE)
_TITLE_UNSAFE = re.compile(r"[<>]")

State = LivestreamRehearsal.State


class RehearsalError(Exception):
    def __init__(self, message: str, *, status: int = 400, code: str = "invalid_rehearsal"):
        super().__init__(message)
        self.status = status
        self.code = code


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _safe_error_text(message: str) -> str:
    return re.sub(r"https?://\S+|[A-Za-z0-9_\-]{32,}", "[redacted]", message)[:300]


def rehearsal_ref(row: LivestreamRehearsal) -> str:
    return f"dtc-rehearsal-{row.id}"


def zoom_join_url(meeting_id: str) -> str | None:
    meeting_id = re.sub(r"\D", "", str(meeting_id or ""))
    if not _ZOOM_ID.fullmatch(meeting_id):
        return None
    return f"https://zoom.us/j/{meeting_id}"


def _parse_scheduled_start(raw: Any) -> datetime:
    if not isinstance(raw, str) or not raw.strip():
        raise RehearsalError("scheduled_start is required (ISO8601).")
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        raise RehearsalError("scheduled_start must be ISO8601.") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _clean_title(raw: Any) -> str:
    title = str(raw or "Synthetic livestream rehearsal test").strip()
    title = _TITLE_UNSAFE.sub("", title).strip()[:200] or "Synthetic livestream rehearsal test"
    if not _TEST_TOKEN.search(title):
        raise RehearsalError("title must contain 'test' (rehearsals are tests only).")
    return title


def _clean_zoom(raw: Any) -> str:
    zoom = re.sub(r"[\s-]", "", str(raw or ""))
    if not zoom:
        return ""
    if not _ZOOM_ID.fullmatch(zoom):
        raise RehearsalError("zoom_meeting_id must be a 9–12 digit Zoom meeting id.")
    return zoom


def serialize(row: LivestreamRehearsal) -> dict[str, Any]:
    error = None
    if row.last_error_code:
        error = {
            "code": row.last_error_code,
            "message": row.last_error_message,
            "at": _iso(row.last_error_at),
        }
    thumbnail_set = bool(
        row.broadcast_id
        and row.thumbnail_broadcast_id == row.broadcast_id
        and row.thumbnail_sha256
        and not row.thumbnail_error
    )
    # Links are only shared while the provider has authoritatively confirmed
    # Unlisted privacy on a broadcast whose custom cover is in place. A stored
    # watch URL from a failed prepare (privacy mismatch/unconfirmed) or a
    # pending cover is never exposed, so no public or cover-less link can leak.
    links_visible = bool(
        row.provider_ready
        and row.provider_privacy == "unlisted"
        and thumbnail_set
        and row.broadcast_id
        and row.watch_url
    )
    ready = bool(
        row.state == State.PREPARED
        and not row.finish_requested_at
        and row.provider_ready
        and row.zoom_livestream_configured
        and thumbnail_set
        and row.provider_privacy == "unlisted"
        and row.watch_url
    )
    replay_verified = bool(
        row.state == State.FINISHED
        and (not row.managed_recovery or row.finish_confirmed_at is not None)
        and (not row.retry_until or row.live_at)
        and row.provider_privacy == "unlisted"
        and thumbnail_set
        and row.broadcast_id
        and row.watch_url
    )
    return {
        "id": str(row.id),
        "recovery": recovery.status(row),
        "idempotency_key": row.idempotency_key,
        "title": row.title,
        "scheduled_start": row.scheduled_start.isoformat(),
        "zoom_meeting_id": row.zoom_meeting_id or None,
        "zoom_join_url": zoom_join_url(row.zoom_meeting_id),
        "privacy": "unlisted",
        "provider_privacy": row.provider_privacy or None,
        "state": row.state,
        "provider_ready": bool(row.provider_ready),
        "ready": ready,
        "replay_verified": replay_verified,
        "zoom_livestream_configured": bool(row.zoom_livestream_configured),
        "watch_url": row.watch_url if links_visible else None,
        "studio_url": row.studio_url if links_visible else None,
        "thumbnail_set": thumbnail_set,
        "thumbnail": {
            "set": thumbnail_set,
            "sha256": row.thumbnail_sha256 or None,
            "set_at": _iso(row.thumbnail_set_at),
            "error": row.thumbnail_error or None,
        },
        "prepared_at": _iso(row.prepared_at),
        "started_at": _iso(row.started_at),
        "live_at": _iso(row.live_at),
        "finished_at": _iso(row.finished_at),
        "original_finished_at": _iso(row.original_finished_at),
        "retry_until": _iso(row.retry_until),
        "attempts": row.attempts,
        "last_error": error,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def _record_error(row: LivestreamRehearsal, error: DapierError, now: datetime) -> None:
    row.attempts += 1
    row.last_error_code = error.code
    row.last_error_message = _safe_error_text(error.message)
    row.last_error_at = now
    if error.code == "missing_scopes":
        row.provider_ready = False
    # Privacy and isolation violations fail closed at once: never share a
    # public or unverified link as ready, and never retry what retry cannot fix.
    if error.code in {"privacy_mismatch", "privacy_unconfirmed", "untrusted_meeting"}:
        row.state = State.FAILED
        row.next_attempt_at = None
        return
    if not error.retryable or row.attempts >= MAX_ATTEMPTS:
        row.state = State.FAILED
        row.next_attempt_at = None
    else:
        row.next_attempt_at = now + timedelta(minutes=min(row.attempts, 5))


def _clear_error(row: LivestreamRehearsal) -> None:
    row.attempts = 0
    row.next_attempt_at = None
    row.last_error_code = row.last_error_message = ""
    row.last_error_at = None


@transaction.atomic
def create_rehearsal(
    payload: dict[str, Any] | None, *, context: Any | None = None
) -> dict[str, Any]:
    """Create or reuse a rehearsal by idempotency key (body-based)."""
    del context
    data = dict(payload or {})
    key = str(data.get("idempotency_key") or "").strip()
    if not key or len(key) > 128:
        raise RehearsalError("idempotency_key is required (max 128).")
    if not re.fullmatch(r"[A-Za-z0-9:._-]{1,128}", key):
        raise RehearsalError("idempotency_key must be [A-Za-z0-9:._-]{1,128}.")
    existing = LivestreamRehearsal.objects.filter(idempotency_key=key).first()
    if existing is not None:
        return {"rehearsal": serialize(existing), "replayed": True}
    scheduled_start = _parse_scheduled_start(data.get("scheduled_start"))
    now = timezone.now()
    if scheduled_start <= now:
        raise RehearsalError("scheduled_start must be in the future.", status=409)
    title = _clean_title(data.get("title"))
    zoom_meeting_id = _clean_zoom(data.get("zoom_meeting_id"))
    try:
        # Inner savepoint: two simultaneous creates for the same key race
        # here; the loser reuses the winner instead of 500ing.
        with transaction.atomic():
            row = LivestreamRehearsal.objects.create(
                idempotency_key=key,
                title=title,
                scheduled_start=scheduled_start,
                zoom_meeting_id=zoom_meeting_id,
                state=State.WAITING,
                privacy="unlisted",
            )
    except IntegrityError:
        winner = LivestreamRehearsal.objects.filter(idempotency_key=key).first()
        if winner is None:
            raise RehearsalError(
                "Rehearsal is being created; retry with the same key.",
                status=409,
                code="conflict",
            ) from None
        return {"rehearsal": serialize(winner), "replayed": True}
    return {"rehearsal": serialize(row), "replayed": False}


def get_rehearsal(*, rehearsal_id: str | uuid.UUID) -> dict[str, Any]:
    try:
        parsed = uuid.UUID(str(rehearsal_id))
    except ValueError:
        raise RehearsalError("Unknown rehearsal.", status=404, code="not_found") from None
    row = LivestreamRehearsal.objects.filter(pk=parsed).first()
    if row is None:
        raise RehearsalError("Unknown rehearsal.", status=404, code="not_found")
    return {"rehearsal": serialize(row)}


def _prepare_payload(row: LivestreamRehearsal) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "event_ref": rehearsal_ref(row),
        "title": row.title[:100] or "Synthetic livestream rehearsal test",
        "description": f"{row.title}\nIsolated rehearsal; no public listing, no attendees.",
        "scheduled_start": row.scheduled_start.isoformat(),
        # Hard-coded: the very first provider write is Unlisted, never public.
        "privacy": "unlisted",
        "zoom_meeting_id": row.zoom_meeting_id or None,
        "broadcast_id": row.broadcast_id or None,
        "stream_id": row.stream_id or None,
    }
    if not row.broadcast_id or row.managed_recovery:
        payload["managed_recovery"] = True
    if not row.zoom_meeting_id or row.zoom_meeting_created:
        payload["zoom_meeting_id"] = None
        end = row.scheduled_start + REHEARSAL_DURATION
        minutes = int((end - row.scheduled_start).total_seconds() // 60)
        payload["zoom_create"] = {
            "topic": payload["title"][:200],
            "start_time": row.scheduled_start.astimezone(UTC).isoformat(),
            "duration_minutes": max(15, min(480, minutes)),
            "timezone": "Europe/Berlin",
        }
    else:
        # A caller-supplied meeting is never trusted: the payload marks it so
        # the provider must confirm it is an isolated fixture before the
        # website binds or shares anything (fail closed below).
        payload["zoom_meeting_untrusted"] = True
    return payload


def _authoritative_privacy(*results: dict[str, Any]) -> str:
    """Provider-confirmed privacy from Dapier readback; '' when unconfirmed."""
    for result in results:
        if not isinstance(result, dict):
            continue
        for key in ("privacy_status", "privacyStatus", "privacy"):
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                normalized = value.strip().lower()
                if normalized in {"unlisted", "public", "private"}:
                    return normalized
        nested = result.get("status")
        if isinstance(nested, dict):
            for key in ("privacy_status", "privacyStatus", "privacy"):
                value = nested.get(key)
                if isinstance(value, str) and value.strip().lower() in {
                    "unlisted",
                    "public",
                    "private",
                }:
                    return str(value).strip().lower()
        broadcast = result.get("broadcast")
        if isinstance(broadcast, dict):
            for key in ("privacy_status", "privacyStatus", "privacy"):
                value = broadcast.get(key)
                if isinstance(value, str) and value.strip().lower() in {
                    "unlisted",
                    "public",
                    "private",
                }:
                    return str(value).strip().lower()
    return ""


def _poster_bytes(row: LivestreamRehearsal) -> tuple[bytes, str]:
    """Draw the rehearsal's own 1280x720 PNG poster and its sha256.

    The poster goes through the same per-event design path as real events
    (``content.speaker_pictures`` ``poster`` canvas of the
    ``dtc-event-speaker`` template): a synthetic spec built from the
    rehearsal's own test title, since an isolated rehearsal has no Event and
    must never borrow a real one. A wrong-sized or missing render fails
    closed (visible thumbnail error, retried on the same broadcast id), so a
    rehearsal is never reported ready with the channel-default cover.
    """
    try:
        image = _render_poster_png(
            title=(row.title or "rehearsal")[:100],
            date_label=row.scheduled_start.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC"),
        )
    except DapierError:
        raise
    except Exception as error:
        raise DapierError(
            "thumbnail_unavailable", f"Poster renderer failed: {type(error).__name__}."
        ) from None
    if not image.startswith(b"\x89PNG"):
        raise DapierError("thumbnail_unavailable", "The poster renderer returned no PNG.")
    try:
        from PIL import Image
    except ImportError as error:
        raise DapierError("thumbnail_unavailable", "Poster renderer is unavailable.") from error
    import io

    try:
        with Image.open(io.BytesIO(image)) as poster:
            size = poster.size
    except Exception as error:
        raise DapierError(
            "thumbnail_unavailable", f"Poster renderer failed: {type(error).__name__}."
        ) from None
    if size != (1280, 720):
        raise DapierError(
            "thumbnail_unavailable",
            f"The rehearsal poster is {size[0]}x{size[1]}, expected 1280x720.",
        )
    return image, hashlib.sha256(image).hexdigest()


def _render_poster_png(*, title: str, date_label: str) -> bytes:
    """Render one 1280x720 poster through the per-event picture pipeline."""
    from content.speaker_pictures import PictureSpec, render

    spec = PictureSpec(
        kind="webinar",
        title=title or "rehearsal",
        speakers=(),
        landscape_date=date_label,
        landscape_time="Isolated rehearsal · test only",
    )
    rendered = render(spec, ["poster"])
    image = rendered.get("poster")
    if not image:
        raise DapierError("thumbnail_unavailable", "The poster renderer returned no poster.")
    return image


def ensure_rehearsal_thumbnail(
    row: LivestreamRehearsal, now: datetime, *, force: bool = False
) -> bool:
    if not row.broadcast_id:
        return False
    done = row.thumbnail_broadcast_id == row.broadcast_id and bool(row.thumbnail_sha256)
    if not force:
        if done and not row.thumbnail_error:
            return True
        if row.thumbnail_attempted_at and now - row.thumbnail_attempted_at < THUMBNAIL_RETRY:
            return done
    row.thumbnail_attempted_at = now
    try:
        image, digest = _poster_bytes(row)
        if not (done and row.thumbnail_sha256 == digest):
            result = dapier.call(
                "thumbnail",
                {
                    "event_ref": rehearsal_ref(row),
                    "broadcast_id": row.broadcast_id,
                    "content_type": "image/png",
                    "image_b64": base64.b64encode(image).decode("ascii"),
                },
            )
            if not isinstance(result, dict) or result.get("thumbnail_set") is not True:
                raise DapierError(
                    "thumbnail_unexpected", "Dapier did not confirm the thumbnail upload."
                )
        row.thumbnail_broadcast_id = row.broadcast_id
        row.thumbnail_sha256 = digest
        row.thumbnail_set_at = now
        row.thumbnail_error = ""
        return True
    except Exception as error:
        # Render and upload failures (including non-Dapier renderer errors)
        # stay visible and are retried on the same broadcast id; the row is
        # never reported ready with a missing or stale cover.
        if isinstance(error, DapierError):
            detail = f"{error.code}: {error.message}"
        else:
            detail = f"thumbnail_error: {type(error).__name__}."
        row.thumbnail_error = _safe_error_text(detail)
        return False


def _prepare(row: LivestreamRehearsal, now: datetime) -> None:
    payload = _prepare_payload(row)
    if payload.get("privacy") != "unlisted":
        raise DapierError("invalid_request", "Rehearsal prepare must stay unlisted.")
    result = dapier.call("prepare", payload)
    if payload.get("managed_recovery") and result.get("managed_recovery") is not True:
        raise DapierError(
            "recovery_ineligible", "Dapier did not confirm the managed stream settings."
        )
    row.managed_recovery = result.get("managed_recovery") is True
    if "zoom_create" in payload:
        meeting = re.sub(r"\D", "", str(result.get("zoom_meeting_id") or ""))
        if not _ZOOM_ID.fullmatch(meeting):
            raise DapierError("dapier_error", "Dapier prepared no Zoom meeting.")
        row.zoom_meeting_id = meeting
        row.zoom_meeting_created = bool(result.get("zoom_meeting_created", True))
    elif payload.get("zoom_meeting_untrusted"):
        # A caller-supplied meeting is never trusted on syntax alone: the
        # provider must confirm it is an isolated fixture before the website
        # binds the stream, configures Zoom, or shares any link.
        if result.get("zoom_meeting_isolated") is not True:
            raise DapierError(
                "untrusted_meeting",
                "The supplied Zoom meeting is not a verified isolated fixture.",
            )
    row.broadcast_id = str(result.get("broadcast_id") or "")[:64]
    row.stream_id = str(result.get("stream_id") or "")[:128]
    if not row.broadcast_id:
        raise DapierError("dapier_error", "Dapier prepared no broadcast.")
    if result.get("zoom_livestream_configured") is not True:
        raise DapierError("dapier_error", "Zoom did not confirm the custom streaming setup.")
    # Authoritative privacy comes ONLY from the check readback, never from the
    # prepare response: a readback failure fails closed, and no watch URL,
    # Zoom-configured flag or ready state is stored before confirmation.
    try:
        check_result = dapier.call(
            "check", {"broadcast_id": row.broadcast_id, "stream_id": row.stream_id}
        )
    except DapierError:
        _reset_unconfirmed_links(row)
        raise DapierError("privacy_unconfirmed", "Privacy readback failed.") from None
    authoritative = _authoritative_privacy(check_result)
    if not authoritative:
        _reset_unconfirmed_links(row)
        raise DapierError("privacy_unconfirmed", "Provider did not confirm broadcast privacy.")
    row.provider_privacy = authoritative
    if authoritative != "unlisted":
        _reset_unconfirmed_links(row)
        raise DapierError(
            "privacy_mismatch", f"Provider privacy is {authoritative}, expected unlisted."
        )
    row.watch_url = str(result.get("watch_url") or "")[:300]
    row.studio_url = str(result.get("studio_url") or "")[:300]
    if not row.watch_url:
        _reset_unconfirmed_links(row)
        raise DapierError("dapier_error", "Dapier prepared no watch URL.")
    row.zoom_livestream_configured = True
    row.provider_ready = True
    row.prepared_for_start = row.scheduled_start
    row.prepared_at = now


def _reset_unconfirmed_links(row: LivestreamRehearsal) -> None:
    """Drop anything shareable while provider privacy is unconfirmed."""
    row.watch_url = ""
    row.studio_url = ""
    row.zoom_livestream_configured = False
    row.provider_ready = False
    row.provider_privacy = ""


def _provider_ids(row: LivestreamRehearsal) -> dict[str, str]:
    return {
        "zoom_meeting_id": row.zoom_meeting_id,
        "broadcast_id": row.broadcast_id,
        "stream_id": row.stream_id,
    }


def _start(row: LivestreamRehearsal, now: datetime) -> bool:
    payload = _provider_ids(row)
    if row.retry_until:
        payload.update(event_ref=rehearsal_ref(row), start_before=row.retry_until.isoformat())
    operation = "retry-start" if row.retry_until else "start"
    try:
        result = dapier.call(operation, payload)
        if row.retry_until and result.get("started") is not True:
            raise DapierError("retry_ineligible", "Dapier did not confirm the retry start.")
    except DapierError as error:
        if not row.retry_until or (error.retryable and error.code not in dapier.WAITING_CODES):
            try:
                _check(row, now)
            except DapierError:
                pass
        if row.state in {State.LIVE, State.FINISHED}:
            return True
        if error.code in dapier.WAITING_CODES:
            if row.last_error_code != "meeting_not_started":
                row.last_error_code = "meeting_not_started"
                row.last_error_message = "Zoom has not reported the host meeting as started."
                row.last_error_at = now
            return False
        raise
    row.started_at = now
    row.state = State.STARTING
    return True


def _check(row: LivestreamRehearsal, now: datetime) -> None:
    result = dapier.call("check", {"broadcast_id": row.broadcast_id, "stream_id": row.stream_id})
    authoritative = _authoritative_privacy(result)
    if authoritative:
        row.provider_privacy = authoritative
        if authoritative != "unlisted":
            raise DapierError(
                "privacy_mismatch", f"Provider privacy is {authoritative}, expected unlisted."
            )
    provider_state = result.get("life_cycle_status")
    actual_start = result.get("actual_start_time")
    if isinstance(actual_start, str):
        try:
            observed = datetime.fromisoformat(actual_start)
        except ValueError:
            observed = None
        if observed is not None and observed.utcoffset() is not None:
            row.live_at = observed
    if provider_state == "live":
        row.live_at = row.live_at or now
        row.state = State.LIVE
    elif provider_state == "complete":
        row.state = State.FINISHED
        row.finished_at = row.finished_at or now


def _snapshot(row: LivestreamRehearsal) -> tuple[Any, ...]:
    return (
        row.state,
        row.zoom_meeting_id,
        row.broadcast_id,
        row.stream_id,
        row.watch_url,
        row.studio_url,
        row.provider_privacy,
        row.zoom_livestream_configured,
        row.provider_ready,
        row.prepared_for_start,
        row.prepared_at,
        row.thumbnail_broadcast_id,
        row.thumbnail_sha256,
        row.thumbnail_set_at,
        row.thumbnail_attempted_at,
        row.thumbnail_error,
        row.started_at,
        row.live_at,
        row.finished_at,
        row.attempts,
        row.next_attempt_at,
        row.last_error_code,
        row.last_error_message,
        row.last_error_at,
    )


def _finish_at_deadline(row: LivestreamRehearsal, now: datetime) -> None:
    if row.broadcast_id:
        try:
            _check(row, now)
        except DapierError:
            pass
        row.state = State.FINISHED
        row.finished_at = row.finished_at or now


def _advance_retry(row: LivestreamRehearsal, now: datetime, deadline: datetime) -> None:
    if now >= deadline:
        _finish_at_deadline(row, now)
        return
    if row.next_attempt_at and now < row.next_attempt_at:
        return
    if row.state == State.PREPARED and _start(row, now):
        row.save()
    if row.state == State.STARTING:
        _check(row, now)
    if row.state in {State.STARTING, State.LIVE} and row.last_error_code == "meeting_not_started":
        _clear_error(row)


def advance(row: LivestreamRehearsal, now: datetime) -> None:
    if row.state == State.FINISHED:
        return
    if row.finish_requested_at:
        recovery.finish(row, rehearsal_ref(row), now)
        return
    if row.state == State.FAILED:
        return
    deadline = row.scheduled_start + REHEARSAL_DURATION
    if row.managed_recovery and row.state == State.LIVE:
        recovery.monitor(row, rehearsal_ref(row), now)
        return
    before = _snapshot(row)
    try:
        if row.retry_until:
            _advance_retry(row, now, row.retry_until)
            return
        if row.next_attempt_at and now < row.next_attempt_at:
            return
        if now >= deadline and not (row.managed_recovery and row.state == State.STARTING):
            # Normal end: keep every provider id/URL; never call delete.
            _finish_at_deadline(row, now)
            return
        if now < row.scheduled_start - PREPARE_LEAD:
            if row.state not in {State.STARTING, State.LIVE}:
                if not row.broadcast_id:
                    row.state = State.WAITING
            return
        if row.state == State.WAITING and (
            not row.broadcast_id or row.prepared_for_start != row.scheduled_start
        ):
            _prepare(row, now)
            row.save()
            just_prepared = True
        else:
            just_prepared = False
        if row.broadcast_id and row.state == State.WAITING:
            # A reused broadcast still goes through the poster + authoritative
            # privacy gate below before it can become prepared.
            ensure_rehearsal_thumbnail(row, now, force=just_prepared)
            thumbnail_ok = bool(
                row.thumbnail_broadcast_id == row.broadcast_id and row.thumbnail_sha256
            )
            if (
                row.provider_privacy == "unlisted"
                and row.zoom_livestream_configured
                and row.watch_url
                and thumbnail_ok
                and not row.thumbnail_error
            ):
                row.state = State.PREPARED
                row.prepared_at = row.prepared_at or now
            else:
                # Visible, retried on the same broadcast id; never silently ready.
                if not row.last_error_code:
                    row.last_error_code = "not_ready"
                    row.last_error_message = "Rehearsal is not ready: thumbnail or privacy pending."
                    row.last_error_at = now
                row.save()
                return
        if row.state == State.PREPARED and now >= row.scheduled_start:
            if not _start(row, now):
                row.save()
                return
            row.save()
        if row.state == State.STARTING:
            _check(row, now)
            row.save()
        if row.state not in {State.PREPARED} or True:
            if row.state in {State.PREPARED, State.STARTING, State.LIVE}:
                if row.last_error_code in {"", "meeting_not_started", "not_ready"}:
                    _clear_error(row) if row.state != State.PREPARED or row.provider_ready else None
        if row.state == State.PREPARED and row.last_error_code == "not_ready":
            # Prepared rows that became ready clear the transient marker.
            if row.provider_ready and row.zoom_livestream_configured:
                pass
    except DapierError as error:
        if row.retry_until and error.code in {"privacy_mismatch", "retry_ineligible"}:
            row.provider_ready = False
        _record_error(row, error, now)
    finally:
        if _snapshot(row) != before:
            row.save()


def due_rows(now: datetime):
    return (
        LivestreamRehearsal.objects.filter(
            Q(
                scheduled_start__gte=now - timedelta(hours=6),
                scheduled_start__lte=now + timedelta(days=30),
            )
            | Q(retry_until__isnull=False)
            | Q(managed_recovery=True, state=State.LIVE)
            | Q(finish_requested_at__isnull=False)
        )
        .exclude(state=State.FINISHED)
        .exclude(state=State.FAILED, finish_requested_at__isnull=True)
        .exclude(
            Q(next_attempt_at__gt=now)
            & ~Q(retry_until__lte=now)
            & Q(finish_requested_at__isnull=True)
        )
        .order_by("scheduled_start")
    )


def reconcile_due(now: datetime | None = None) -> int:
    now = now or timezone.now()
    pks = list(due_rows(now).values_list("pk", flat=True)[:200])
    if not pks:
        return 0
    advanced = 0
    for pk in pks:
        with transaction.atomic():
            row = (
                LivestreamRehearsal.objects.select_for_update(skip_locked=True)
                .filter(pk=pk)
                .first()
            )
            if row is None:
                continue
            advance(row, now)
            advanced += 1
    return advanced


@transaction.atomic
def finish_rehearsal(*, rehearsal_id: str | uuid.UUID) -> dict[str, Any]:
    """Normal end: preserve the broadcast/replay under the same ID.

    Never calls provider ``delete``: the YouTube replay stays Unlisted.
    When a broadcast exists, the finish re-reads authoritative provider
    privacy first: a non-Unlisted replay fails closed instead of being
    reported as preserved, and an unreachable readback stays visible as
    ``replay_unconfirmed`` while the local row still finishes.
    """
    row = LivestreamRehearsal.objects.select_for_update().filter(pk=rehearsal_id).first()
    if row is None:
        raise RehearsalError("Unknown rehearsal.", status=404, code="not_found")
    if row.managed_recovery and row.state != State.FINISHED:
        now = timezone.now()
        recovery.request_finish(row, now)
        return {"rehearsal": serialize(row)}
    if row.state != State.FINISHED:
        now = timezone.now()
        if row.broadcast_id:
            try:
                verify = dapier.call(
                    "check",
                    {"broadcast_id": row.broadcast_id, "stream_id": row.stream_id},
                )
            except DapierError as error:
                row.last_error_code = "replay_unconfirmed"
                row.last_error_message = _safe_error_text(f"{error.code}: {error.message}")
                row.last_error_at = now
            else:
                authoritative = _authoritative_privacy(verify)
                if authoritative:
                    row.provider_privacy = authoritative
                    if authoritative != "unlisted":
                        raise RehearsalError(
                            f"Replay privacy is {authoritative}, expected unlisted.",
                            status=409,
                            code="privacy_mismatch",
                        )
                else:
                    row.last_error_code = "replay_unconfirmed"
                    row.last_error_message = _safe_error_text(
                        "replay_unconfirmed: Provider did not confirm replay privacy."
                    )
                    row.last_error_at = now
        row.state = State.FINISHED
        row.finished_at = now
        row.next_attempt_at = None
        row.save()
    return {"rehearsal": serialize(row)}


@transaction.atomic
def delete_rehearsal_local(*, rehearsal_id: str | uuid.UUID) -> dict[str, Any]:
    """Safe test cleanup: remove only the local row, never the provider replay."""
    row = LivestreamRehearsal.objects.select_for_update().filter(pk=rehearsal_id).first()
    if row is None:
        raise RehearsalError("Unknown rehearsal.", status=404, code="not_found")
    if row.managed_recovery and row.state not in {State.FINISHED, State.WAITING}:
        raise RehearsalError("Finish the managed broadcast before local cleanup.", status=409)
    watch_url = row.watch_url
    broadcast_id = row.broadcast_id
    row.delete()
    return {"deleted": True, "broadcast_id": broadcast_id, "watch_url": watch_url or None}
