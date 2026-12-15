"""The livestream state machine for one event occurrence.

Timeline for an ``auto`` row (all provider work goes through Dapier):

* before start − 60 min: ``waiting``;
* from start − 60 min: ``prepare`` creates or reconciles the YouTube broadcast
  and stream and points the Zoom meeting's custom livestream at them
  (``prepared``). The event's own 1280x720 poster is uploaded as the broadcast
  thumbnail first; only then do the event and its attendee calendar invites
  point at the YouTube link, so a thumbnail failure never blocks the link.
  A reschedule re-prepares against the same ids;
* from start − 10 min: when the row holds a real prepared watch URL, the
  existing launch path queues the one launch email batch. The row
  stays ``prepared``: the notice is tracked by ``published_ref``, never by the
  lifecycle, so it can neither end the row nor hold the start back;
* from the scheduled start: ``start`` asks Dapier to start Zoom's livestream,
  which Dapier refuses until Zoom reports the meeting as started by the host —
  so the stream never goes out early (``starting``);
* YouTube auto-starts on ingest; ``check`` confirms ``live``;
* the launch path runs once more: a link that already has its batch queues
  nothing, and only a stream that never got its notice is mailed here
  (``sent``).

``manual`` suspends every provider call: the operator's own Zoom "Stream on
YouTube" plus the Studio paste-and-save form keep working unchanged.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from community_base.events.models import Event
from community_base.kernel.services import ServiceContext
from django.conf import settings
from django.db import connections, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from core.mail_context import site_url
from events.lifecycle import PUBLISHED_STATUSES, has_ended, is_published

from . import dapier, recovery
from .dapier import DapierError
from .models import EventLivestream

PREPARE_LEAD = timedelta(minutes=60)
#: Attendees get the prepared link this long before the scheduled start.
NOTICE_LEAD = timedelta(minutes=10)
NOTICE_QUEUE_GRACE = timedelta(minutes=2)
MAX_ATTEMPTS = 6
#: A failed thumbnail upload is retried this often and alerted at most this often.
THUMBNAIL_RETRY = timedelta(minutes=3)
THUMBNAIL_ALERT_EVERY = timedelta(hours=1)
#: Look this far around now for rows the reconcile tick should advance.
HORIZON_PAST = timedelta(hours=6)
HORIZON_FUTURE = timedelta(days=30)
#: After this long without YouTube reporting live, record it for the operator.
LIVE_GRACE = timedelta(minutes=10)
HOST_START_ALERT_DELAY = timedelta(minutes=5)
_ZOOM_ID = re.compile(r"[0-9]{9,12}")
_SOURCE_REF = re.compile(r"[a-z0-9:._-]{0,120}")
_TITLE_UNSAFE = re.compile(r"[<>]")
#: Zoom invite links carry the meeting id in ``/j/<id>``; the Card's private
#: join URL is reused as the meeting id, never stored as a link here.
_ZOOM_JOIN_ID = re.compile(r"/j/(\d{9,12})")
#: Titles/slugs containing this token are treated as synthetic tests: they
#: never auto-opt into livestream and never land in the public Academy list.
_TEST_TOKEN = re.compile(r"test", re.IGNORECASE)
#: Where Academy broadcasts are filed once prepared (reversible env config).
ACADEMY_PLAYLIST_FALLBACK_ID = "PLNKHbOi5Bd1c"
AUTO_DEFAULT_SOURCE_REF = "auto-default:publish"
PLAYLIST_RETRY = timedelta(minutes=3)
PLAYLIST_ALERT_EVERY = timedelta(hours=1)

logger = logging.getLogger(__name__)

State = EventLivestream.State
Mode = EventLivestream.Mode


class LivestreamError(Exception):
    def __init__(self, message: str, *, status: int = 400, code: str = "invalid_livestream"):
        super().__init__(message)
        self.status = status
        self.code = code


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _resolve(event_id: uuid.UUID | str) -> Event:
    """The event by UUID, public id or slug, like every admin event route."""
    from events.admin_services import EventAdminError, _resolve_event

    try:
        return _resolve_event(event_id)
    except EventAdminError as exc:
        raise LivestreamError("Unknown event.", status=404, code="not_found") from exc


def event_ref(event: Event) -> str:
    return f"dtc-event-{event.content_id}"


def prepare_at(event: Event) -> datetime:
    return event.start_datetime - PREPARE_LEAD


def notice_at(event: Event) -> datetime:
    return event.start_datetime - NOTICE_LEAD


def academy_playlist_id() -> str:
    """The configured Academy playlist, or ``""`` when placement is disabled."""

    if not getattr(settings, "EVENT_LIVESTREAM_ACADEMY_PLAYLIST_ENABLED", True):
        return ""
    return str(
        getattr(
            settings,
            "EVENT_LIVESTREAM_ACADEMY_PLAYLIST_ID",
            ACADEMY_PLAYLIST_FALLBACK_ID,
        )
        or ""
    ).strip()


def auto_default_enabled() -> bool:
    return bool(getattr(settings, "EVENT_LIVESTREAM_AUTO_DEFAULT_ENABLED", False))


def zoom_meeting_id_from_join_url(join_url: str) -> str:
    """The 9–12 digit meeting id in a private Zoom invite URL, or ``""``."""

    match = _ZOOM_JOIN_ID.search(str(join_url or ""))
    return match.group(1) if match else ""


def is_academy_event(event: Any) -> bool:
    """Whether the event is an Academy session, via the canonical indicator."""

    try:
        from event_registrants.sender import is_academy_session_event
    except Exception:
        return False
    try:
        return bool(is_academy_session_event(event))
    except Exception:
        return False


def _looks_like_test(event: Any) -> bool:
    title = str(getattr(event, "title", "") or "")
    slug = str(getattr(event, "slug", "") or "")
    return bool(_TEST_TOKEN.search(title) or _TEST_TOKEN.search(slug))


def serialize(row: EventLivestream) -> dict[str, Any]:
    event = row.event
    error = None
    if row.last_error_code:
        error = {
            "code": row.last_error_code,
            "message": row.last_error_message,
            "at": _iso(row.last_error_at),
        }
    return {
        "event_id": str(event.content_id),
        "mode": row.mode,
        "zoom_meeting_id": row.zoom_meeting_id or None,
        "zoom_meeting_created": row.zoom_meeting_created,
        "source_ref": row.source_ref,
        "privacy": row.privacy,
        "state": row.state,
        "state_label": EventLivestream.State(row.state).label,
        "provider_ready": row.provider_ready,
        "zoom_livestream_configured": bool(
            row.provider_ready and row.prepared_for_start == event.start_datetime
        ),
        "watch_url": row.watch_url or None,
        "studio_url": row.studio_url or None,
        "prepare_at": _iso(prepare_at(event)),
        "notice_at": _iso(notice_at(event)),
        "notice_sent": notice_sent(row),
        "prepared_at": _iso(row.prepared_at),
        "started_at": _iso(row.started_at),
        "live_at": _iso(row.live_at),
        "sent_at": _iso(row.sent_at),
        "recovery": recovery.status(row),
        "last_error": error,
        "thumbnail": {
            "set": bool(
                row.broadcast_id
                and row.thumbnail_broadcast_id == row.broadcast_id
                and row.thumbnail_sha256
            ),
            "sha256": row.thumbnail_sha256 or None,
            "set_at": _iso(row.thumbnail_set_at),
            "error": row.thumbnail_error or None,
        },
        "academy_playlist": {
            "playlist_id": row.academy_playlist_id or None,
            "added": bool(
                row.broadcast_id
                and row.academy_playlist_broadcast_id == row.broadcast_id
                and row.academy_playlist_id
            ),
            "added_at": _iso(row.academy_playlist_added_at),
            "error": row.academy_playlist_error or None,
        },
        "attempts": row.attempts,
        "studio_page_url": site_url()
        + reverse("studio:event-identity-detail", kwargs={"event_id": event.content_id}),
        "updated_at": _iso(row.updated_at),
    }


def _row(event: Event, *, lock: bool = False) -> EventLivestream:
    manager = EventLivestream.objects.select_for_update() if lock else EventLivestream.objects
    row = manager.select_related("event").filter(event=event).first()
    if row is None:
        row, _ = EventLivestream.objects.get_or_create(event=event)
        if lock:
            row = EventLivestream.objects.select_for_update().select_related("event").get(pk=row.pk)
    return row


def _row_for_event_ref(event_id: uuid.UUID | str) -> EventLivestream | None:
    """The livestream row for ``event_id`` with its event, or ``None``.

    One statement where :func:`get_livestream` used two (resolve the event,
    then read its row): the row is what the read needs, and its event rides
    along through ``select_related``.  The reference formats mirror
    :func:`events.admin_services._resolve_event` (UUID, public id, slug); a
    missing row falls back to :func:`_resolve`, which raises for unknown ids.
    """

    rows = EventLivestream.objects.select_related("event")
    if isinstance(event_id, uuid.UUID):
        return rows.filter(event__content_id=event_id).first()
    if isinstance(event_id, int) or (isinstance(event_id, str) and event_id.isdigit()):
        return rows.filter(event__public_id=int(event_id)).first()
    if isinstance(event_id, str):
        try:
            parsed = uuid.UUID(event_id)
        except ValueError:
            return rows.filter(event__slug=event_id).first()
        return rows.filter(event__content_id=parsed).first()
    return None


def get_livestream(
    payload: dict[str, Any] | None = None,
    *,
    event_id: uuid.UUID | str,
    context: ServiceContext | None = None,
) -> dict[str, Any]:
    row = _row_for_event_ref(event_id)
    if row is None:
        event = _resolve(event_id)
        row = EventLivestream(event=event)
    return {"livestream": serialize(row)}


def _clean_config(payload: dict[str, Any], row: EventLivestream) -> dict[str, Any]:
    mode = payload.get("mode", row.mode)
    if mode not in Mode.values:
        raise LivestreamError("mode must be off, auto or manual.")
    zoom = payload.get("zoom_meeting_id", row.zoom_meeting_id)
    zoom = re.sub(r"[\s-]", "", str(zoom or ""))
    if zoom and not _ZOOM_ID.fullmatch(zoom):
        raise LivestreamError("zoom_meeting_id must be a 9–12 digit Zoom meeting id.")
    if not zoom and row.zoom_meeting_created:
        # The Card has no meeting of its own: keep the one automation created.
        zoom = row.zoom_meeting_id
    privacy = payload.get("privacy", row.privacy)
    if privacy not in EventLivestream.Privacy.values:
        raise LivestreamError("privacy must be public or unlisted.")
    source_ref = str(payload.get("source_ref", row.source_ref) or "").strip().lower()
    if not _SOURCE_REF.fullmatch(source_ref):
        raise LivestreamError("source_ref must be a short reference such as dataops:card:<id>.")
    return {"mode": mode, "zoom_meeting_id": zoom, "privacy": privacy, "source_ref": source_ref}


@transaction.atomic
def configure_livestream(
    payload: dict[str, Any],
    *,
    event_id: uuid.UUID | str,
    context: ServiceContext | None = None,
) -> dict[str, Any]:
    """Apply the Card's opt-in; the reconcile tick does every provider call."""

    event = _resolve(event_id)
    row = _row(event, lock=True)
    clean = _clean_config(dict(payload or {}), row)
    if clean["mode"] == Mode.AUTO and not is_published(event):
        raise LivestreamError("Publish the event before enabling automation.", status=409)
    resources_changed = (
        clean["zoom_meeting_id"] != row.zoom_meeting_id or clean["privacy"] != row.privacy
    )
    if row.managed_recovery and (row.started_at or row.live_at) and resources_changed:
        raise LivestreamError(
            "Finish the managed broadcast before changing its Zoom or YouTube settings.", status=409
        )
    if (row.finish_requested_at or row.finish_confirmed_at) and clean["mode"] == Mode.AUTO:
        raise LivestreamError("The original broadcast has a recorded finish request.", status=409)
    if clean["zoom_meeting_id"] != row.zoom_meeting_id:
        # A meeting the Card names is the Card's own, never ours to delete.
        row.zoom_meeting_created = False
    for name, value in clean.items():
        setattr(row, name, value)
    if resources_changed:
        row.prepared_for_start = None
    in_flight = row.state in {State.STARTING, State.LIVE, State.SENT}
    if row.mode == Mode.OFF and not in_flight:
        row.state = State.OFF
    elif row.mode == Mode.MANUAL and row.state != State.SENT:
        row.state = State.MANUAL
    elif row.mode == Mode.AUTO and row.state in {
        State.OFF,
        State.MANUAL,
        State.CANCELLED,
        State.FINISHED,
    }:
        row.state = State.WAITING
        row.next_attempt_at = None
    row.save()
    return {"livestream": serialize(row)}


def is_eligible_for_auto_default(event: Any, *, now: datetime | None = None) -> tuple[bool, str]:
    """Whether a newly published event should auto-opt into prepared livestream.

    The durable default is deliberately narrow: only Zoom-based, future,
    public-listing, non-test broadcasts with no livestream row yet. Everything
    else (in-person, custom/external, hidden-series private, test-titled,
    already-started, or already opted-out/manual) stays outside any implicit
    migration and needs an explicit Card opt-in.
    """

    if not is_published(event):
        return False, "unpublished"
    if str(getattr(event, "platform", "") or "") != "zoom":
        return False, "non-zoom-platform"
    current = now or timezone.now()
    start = getattr(event, "start_datetime", None)
    if start is None or start <= current:
        return False, "already-started"
    series = getattr(event, "event_series", None)
    try:
        if series is not None and bool(getattr(series, "is_hidden", False)):
            return False, "hidden-series"
    except Exception:
        return False, "hidden-series"
    if _looks_like_test(event):
        return False, "test-event"
    if EventLivestream.objects.filter(event=event).exists():
        return False, "livestream-row-exists"
    return True, "eligible"


def maybe_enable_auto_default(event: Any, *, now: datetime | None = None) -> bool:
    """Auto-opt one newly published eligible event into ``auto`` livestream.

    Reversible via ``EVENT_LIVESTREAM_AUTO_DEFAULT_ENABLED``:
    disabling the flag stops future opt-ins without touching existing rows.
    Never mails, never mutates provider state: it only creates the WAITING row
    so the reconcile tick prepares at T-60. Reuses the Card's private Zoom
    invite (``zoom_join_url`` → meeting id); with none, Dapier creates the
    meeting at prepare time (explicit fallback, unchanged).
    """

    if not auto_default_enabled():
        return False
    eligible, _reason = is_eligible_for_auto_default(event, now=now)
    if not eligible:
        return False
    zoom_meeting_id = zoom_meeting_id_from_join_url(str(getattr(event, "zoom_join_url", "") or ""))
    try:
        configure_livestream(
            {
                "mode": "auto",
                "zoom_meeting_id": zoom_meeting_id or "",
                "privacy": "public",
                "source_ref": AUTO_DEFAULT_SOURCE_REF,
            },
            event_id=event.content_id,
        )
    except LivestreamError:
        return False
    return True


@transaction.atomic
def retry_livestream(
    payload: dict[str, Any] | None = None,
    *,
    event_id: uuid.UUID | str,
    context: ServiceContext | None = None,
) -> dict[str, Any]:
    """Clear the failure and let the next tick reconcile from the stored ids."""

    event = _resolve(event_id)
    row = _row(event, lock=True)
    if row.mode != Mode.AUTO:
        raise LivestreamError("Only automatic livestreams can be retried.", status=409)
    if row.state == State.FAILED:
        if row.live_at:
            row.state = State.LIVE
        elif row.started_at:
            row.state = State.STARTING
        elif row.broadcast_id:
            row.state = State.PREPARED
            row.prepared_for_start = None
        else:
            row.state = State.WAITING
    row.attempts = 0
    row.next_attempt_at = None
    row.last_error_code = row.last_error_message = ""
    row.last_error_at = None
    # Also re-verify the thumbnail: the next tick renders and uploads it again.
    row.thumbnail_sha256 = ""
    row.thumbnail_attempted_at = None
    # A playlist failure is independent and retriable: clear it so the next
    # tick files the broadcast again instead of leaving it out silently.
    row.academy_playlist_error = ""
    row.academy_playlist_attempted_at = None
    if row.broadcast_id:
        # Now, not on a later tick: a stream that is already live is no longer reconciled.
        ensure_thumbnail(row, event, timezone.now())
        ensure_academy_playlist(row, event, timezone.now())
    row.save()
    return {"livestream": serialize(row)}


# --- reconcile -------------------------------------------------------------


_SECRET_LIKE = re.compile(r"https?://\S+|[A-Za-z0-9_\-]{32,}")


def _safe_error_text(message: str) -> str:
    """Provider text for the operator: no URLs and no long token-like strings."""
    return _SECRET_LIKE.sub("[redacted]", message)[:300]


def _record_error(row: EventLivestream, error: DapierError, now: datetime) -> None:
    row.attempts += 1
    row.last_error_code = error.code
    row.last_error_message = _safe_error_text(error.message)
    row.last_error_at = now
    if error.code == "missing_scopes":
        row.provider_ready = False
    if not error.retryable or row.attempts >= MAX_ATTEMPTS:
        row.state = State.FAILED
        row.next_attempt_at = None
    else:
        row.next_attempt_at = now + timedelta(minutes=min(row.attempts, 5))


def _clear_error(row: EventLivestream) -> None:
    row.attempts = 0
    row.next_attempt_at = None
    row.last_error_code = row.last_error_message = ""
    row.last_error_at = None


def _youtube_title(event: Event) -> str:
    return _TITLE_UNSAFE.sub("", event.title).strip()[:100] or "DataTalks.Club live"


def _zoom_create(event: Event) -> dict[str, Any]:
    """What Dapier needs to reuse or create this event's own Zoom meeting."""
    end = event.end_datetime or event.start_datetime + timedelta(hours=1)
    minutes = int((end - event.start_datetime).total_seconds() // 60)
    return {
        "topic": _youtube_title(event)[:200],
        "start_time": event.start_datetime.astimezone(UTC).isoformat(),
        "duration_minutes": max(15, min(480, minutes)),
        "timezone": event.timezone or "Europe/Berlin",
    }


def _prepare(row: EventLivestream, event: Event, now: datetime) -> None:
    from event_registrants.registrant_mail import event_page_url

    payload: dict[str, Any] = {
        "event_ref": event_ref(event),
        "title": _youtube_title(event),
        "description": f"{event.title}\n\n{event_page_url(event)}",
        "scheduled_start": event.start_datetime.isoformat(),
        "privacy": row.privacy,
        "zoom_meeting_id": row.zoom_meeting_id or None,
        "broadcast_id": row.broadcast_id or None,
        "stream_id": row.stream_id or None,
    }
    if not row.zoom_meeting_id or row.zoom_meeting_created:
        # No Card meeting: Dapier reuses the meeting carrying this event's
        # marker (also after a reschedule) or creates it, never a second one.
        payload["zoom_meeting_id"] = None
        payload["zoom_create"] = _zoom_create(event)
    if not row.broadcast_id or row.managed_recovery:
        payload["managed_recovery"] = True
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
        row.save(update_fields=("zoom_meeting_id", "zoom_meeting_created", "updated_at"))
    row.broadcast_id = str(result.get("broadcast_id") or "")[:64]
    row.stream_id = str(result.get("stream_id") or "")[:128]
    row.watch_url = str(result.get("watch_url") or "")[:300]
    row.studio_url = str(result.get("studio_url") or "")[:300]
    if not row.broadcast_id or not row.watch_url:
        raise DapierError("dapier_error", "Dapier prepared no broadcast.")
    if result.get("zoom_livestream_configured") is not True:
        raise DapierError("dapier_error", "Zoom did not confirm the custom streaming setup.")
    row.provider_ready = True
    row.prepared_for_start = event.start_datetime
    row.prepared_at = now
    row.state = State.PREPARED


def _poster(event: Event) -> tuple[bytes, str]:
    """The event's own 1280x720 YouTube poster (PNG) and its sha256."""

    from events.admin_services import EventAdminError
    from events.picture_services import download_event_picture

    try:
        result = download_event_picture({"format": "youtube"}, event_id=event.content_id)
        picture = result["pictures"]["poster"]
        if picture.get("width") != 1280 or picture.get("height") != 720:
            raise DapierError(
                "thumbnail_unavailable",
                f"The event poster is {picture.get('width')}x{picture.get('height')}, "
                "expected 1280x720.",
            )
        image = base64.b64decode(picture["image_base64"])
    except (EventAdminError, KeyError, ValueError) as error:
        raise DapierError(
            "thumbnail_unavailable", f"The event poster could not be rendered: {error}"
        ) from None
    return image, hashlib.sha256(image).hexdigest()


def _alert_thumbnail(row: EventLivestream, event: Event, now: datetime, message: str) -> None:
    """Page the ops mailbox about a thumbnail that is not on the broadcast; never raises."""

    if row.thumbnail_alerted_at and now - row.thumbnail_alerted_at < THUMBNAIL_ALERT_EVERY:
        return
    try:
        from accounts.services.newsletter_sync_health import send_ops_alert

        send_ops_alert(
            f"livestream thumbnail missing for event {event.public_id or event.slug}",
            {"thumbnail_not_set": 1},
            period=f"thumb-{event.content_id}-{now.strftime('%Y%m%d%H')}",
        )
        row.thumbnail_alerted_at = now
    except Exception:  # an alert problem must never break the livestream tick
        logger.exception("livestream_thumbnail_alert_failed")
    logger.error(
        "livestream_thumbnail_failed", extra={"event_ref": event_ref(event), "detail": message}
    )


def ensure_thumbnail(
    row: EventLivestream, event: Event, now: datetime, *, force: bool = False
) -> bool:
    """Put the event's own poster on the broadcast; True when it is there.

    Idempotent per broadcast and poster: nothing is uploaded again while the
    recorded poster hash matches the current one.  The Dapier answer is
    confirmed (``thumbnail_set`` must be true), otherwise the row keeps the
    failure.  A failure never blocks the stream: it is kept on the row
    (visible in the Studio panel and the API), retried every few minutes and
    emailed to the ops mailbox, so the channel default is never left behind
    silently.  Calendar/Join publishing stays independent: callers run this
    first, then publish the link even when this returns False.  Pass
    ``force=True`` right after a successful (re-)prepare: the reused
    broadcast keeps its old ``thumbnail_sha256``, so the current poster is
    rendered and compared instead of exiting early, and the retry back-off is
    bypassed once so the fresh date art goes out before the replacement link.
    """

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
        image, digest = _poster(event)
        if not (done and row.thumbnail_sha256 == digest):
            result = dapier.call(
                "thumbnail",
                {
                    "event_ref": event_ref(event),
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
    except DapierError as error:
        row.thumbnail_error = _safe_error_text(f"{error.code}: {error.message}")
        _alert_thumbnail(row, event, now, row.thumbnail_error)
        return False


def _alert_playlist(row: EventLivestream, event: Event, now: datetime, message: str) -> None:
    """Page ops about an Academy broadcast missing from its playlist; never raises."""

    if (
        row.academy_playlist_alerted_at
        and now - row.academy_playlist_alerted_at < PLAYLIST_ALERT_EVERY
    ):
        return
    try:
        from accounts.services.newsletter_sync_health import send_ops_alert

        send_ops_alert(
            f"livestream academy playlist missing for event {event.public_id or event.slug}",
            {"academy_playlist_not_set": 1},
            period=f"playlist-{event.content_id}-{now.strftime('%Y%m%d%H')}",
        )
        row.academy_playlist_alerted_at = now
    except Exception:
        logger.exception("livestream_playlist_alert_failed")
    logger.error(
        "livestream_playlist_failed", extra={"event_ref": event_ref(event), "detail": message}
    )


def should_file_in_academy_playlist(row: EventLivestream, event: Any) -> tuple[bool, str]:
    """Whether this prepared row belongs in the public Academy playlist."""

    playlist = academy_playlist_id()
    if not playlist:
        return False, "playlist-disabled"
    if row.mode != Mode.AUTO:
        return False, "non-auto-mode"
    if row.privacy != EventLivestream.Privacy.PUBLIC:
        return False, "non-public-broadcast"
    if not row.broadcast_id:
        return False, "no-broadcast"
    if row.prepared_for_start != event.start_datetime:
        return False, "stale-preparation"
    if not is_academy_event(event):
        return False, "non-academy-event"
    if _looks_like_test(event):
        return False, "test-event"
    return True, "eligible"


def ensure_academy_playlist(
    row: EventLivestream, event: Event, now: datetime, *, force: bool = False
) -> bool:
    """File a successfully prepared public Academy broadcast in its playlist.

    Idempotent per playlist and broadcast: a second tick with the same ids
    does nothing (no duplicates). Ordinary podcasts and any non-Academy event
    are never touched, test-titled events and unlisted broadcasts never enter
    the public list, and a failure never blocks the stream: it stays on the
    row, is retried with back-off, and pages ops at most hourly. Dapier owns
    the insert; this side only sends ids and the playlist id.
    """

    wanted, _reason = should_file_in_academy_playlist(row, event)
    if not wanted:
        return False
    playlist = academy_playlist_id()
    done = (
        row.academy_playlist_id == playlist
        and row.academy_playlist_broadcast_id == row.broadcast_id
        and bool(row.academy_playlist_added_at)
    )
    if done and not force:
        return True
    if not force:
        if (
            row.academy_playlist_attempted_at
            and now - row.academy_playlist_attempted_at < PLAYLIST_RETRY
        ):
            return done
    row.academy_playlist_attempted_at = now
    try:
        result = dapier.call(
            "playlist",
            {
                "event_ref": event_ref(event),
                "broadcast_id": row.broadcast_id,
                "playlist_id": playlist,
            },
        )
        if not isinstance(result, dict) or result.get("playlist_added") is not True:
            # Dapier confirms with ``playlist_added``; an already-present
            # video also answers true (idempotent on both sides).
            if not (isinstance(result, dict) and result.get("already_present") is True):
                raise DapierError(
                    "playlist_unexpected", "Dapier did not confirm the playlist insert."
                )
        row.academy_playlist_id = playlist
        row.academy_playlist_broadcast_id = row.broadcast_id
        row.academy_playlist_added_at = now
        row.academy_playlist_error = ""
        return True
    except DapierError as error:
        row.academy_playlist_error = _safe_error_text(f"{error.code}: {error.message}")
        _alert_playlist(row, event, now, row.academy_playlist_error)
        return False


def _record_waiting_for_host(row: EventLivestream, now: datetime) -> None:
    if row.last_error_code == "meeting_not_started" or now < (
        row.event.start_datetime + HOST_START_ALERT_DELAY
    ):
        return
    row.last_error_code = "meeting_not_started"
    row.last_error_message = "Zoom has not reported the host meeting as started."
    row.last_error_at = now
    logger.warning("livestream_waiting_for_zoom_host", extra={"event_ref": event_ref(row.event)})
    try:
        from accounts.services.newsletter_sync_health import send_ops_alert

        send_ops_alert(
            f"Zoom host meeting not started for event {row.event.public_id or row.event.slug}",
            {"livestream_waiting_for_zoom_host": 1},
            period=f"livestream-wait-{row.event.content_id}-{row.event.start_datetime.isoformat()}",
        )
    except Exception:
        logger.exception("livestream_host_start_alert_failed")


def _start(row: EventLivestream, now: datetime) -> bool:
    try:
        dapier.call(
            "start",
            {
                "zoom_meeting_id": row.zoom_meeting_id,
                "broadcast_id": row.broadcast_id,
                "stream_id": row.stream_id,
            },
        )
    except DapierError as error:
        # The host can start the preconfigured custom stream from Zoom before
        # the worker's request reaches it. Keep the existing broadcast in use.
        try:
            _check(row, now)
        except DapierError:
            pass
        if row.state in {State.LIVE, State.FINISHED}:
            return True
        if error.code in dapier.WAITING_CODES:
            _record_waiting_for_host(row, now)
            return False
        raise
    row.started_at = now
    row.state = State.STARTING
    return True


def _check(row: EventLivestream, now: datetime) -> None:
    result = dapier.call("check", {"broadcast_id": row.broadcast_id, "stream_id": row.stream_id})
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
        if row.live_at is not None:
            _clear_error(row)
    elif row.started_at and now - row.started_at > LIVE_GRACE:
        raise DapierError(
            "not_live",
            "Zoom started streaming but YouTube has not reported the broadcast as live.",
        )


def _link_ref(row: EventLivestream) -> str:
    """The launch-batch reference of the row's prepared watch URL, or ``""``."""
    from events.series_mail import _member_key
    from events.stream_location import youtube_stream_url

    canonical = youtube_stream_url(row.watch_url)
    return _member_key(canonical) if canonical else ""


def _studio_launch(row: EventLivestream, event: Event, ref: str) -> bool:
    """Whether Studio launched this occurrence with a link automation never published."""
    from events.launch_mail import _latest_launch

    latest = _latest_launch(event.pk)
    launched = latest.payload.get("stream_ref") if latest is not None else None
    return launched is not None and launched not in {ref, row.published_ref}


def _publish_prepared_calendar(row: EventLivestream, event: Event) -> Event:
    from events.admin_services import EventAdminError, publish_prepared_stream
    from events.stream_location import youtube_stream_url

    watch = youtube_stream_url(row.watch_url)
    if (
        not watch
        or row.prepared_for_start != event.start_datetime
        or (event.platform == "custom" and event.location == watch)
        or _studio_launch(row, event, _link_ref(row))
    ):
        return event
    try:
        return publish_prepared_stream(
            event.content_id,
            watch,
            expected_sequence=event.ics_sequence,
            context=ServiceContext.from_current(actor_ref="system:event-livestream"),
        )
    except EventAdminError:
        logger.warning("livestream_calendar_update_deferred", extra={"event_ref": event_ref(event)})
        return event


def _publish_link(row: EventLivestream, event: Event, ref: str) -> None:
    """Point the event's Join link at the prepared broadcast and queue its batch.

    ``launch_event`` is idempotent per link: one that already has its batch
    queues nothing more, another real link queues an update.
    """

    from events.admin_services import EventAdminError, launch_event

    try:
        launch_event(
            event.content_id,
            row.watch_url,
            expected_sequence=event.ics_sequence,
            context=ServiceContext.from_current(actor_ref="system:event-livestream"),
        )
    except EventAdminError as error:
        raise DapierError("launch_failed", str(error)[:300]) from None
    row.published_ref = ref


def notice_sent(row: EventLivestream) -> bool:
    """Whether attendees already hold the row's current prepared link."""
    ref = _link_ref(row)
    return bool(ref) and row.published_ref == ref


def _warn_late_notice(row: EventLivestream, event: Event, now: datetime) -> None:
    scheduled = notice_at(event)
    delay = now - scheduled
    if delay < NOTICE_QUEUE_GRACE:
        return
    logger.warning(
        "livestream_notice_queued_late",
        extra={
            "event_ref": event_ref(event),
            "notice_due_at": scheduled.isoformat(),
            "prepared_at": _iso(row.prepared_at),
            "previous_notice_failure": row.last_error_code == "notice_failed",
            "delay_seconds": int(delay.total_seconds()),
        },
    )


def _notice(row: EventLivestream, event: Event, now: datetime) -> bool:
    """From start − 10 min, publish the prepared link and queue its batch, once per link.

    Only a real watch URL prepared for the current start goes out; a launch
    made from Studio with another link is left alone.  A failure is recorded
    for the operator and retried next tick, but never fails the row: the
    host-gated start and the go-live send still run.
    """

    ref = _link_ref(row)
    if (
        not ref
        or row.published_ref == ref
        or row.prepared_for_start != event.start_datetime
        or _studio_launch(row, event, ref)
    ):
        return True
    try:
        with transaction.atomic():
            # The Join link and the batch land together or not at all.
            _publish_link(row, event, ref)
    except DapierError as error:
        message = _safe_error_text(f"The stream link was not emailed yet: {error.message}")
        if row.last_error_code != "notice_failed" or row.last_error_message != message:
            logger.warning(
                "livestream_notice_queue_failed",
                extra={"event_ref": event_ref(event), "detail": message},
            )
        row.last_error_code = "notice_failed"
        row.last_error_message = message
        row.last_error_at = now
        return False
    _warn_late_notice(row, event, now)
    if row.last_error_code == "notice_failed":
        _clear_error(row)
    return True


def _send(row: EventLivestream, event: Event, now: datetime) -> None:
    """The existing launch path: save the watch URL and queue one batch."""

    ref = _link_ref(row)
    if _studio_launch(row, event, ref):
        # Someone already launched this occurrence by hand: never email twice.
        row.state = State.MANUAL
        row.mode = Mode.MANUAL
        row.last_error_code = "manual_launch_exists"
        row.last_error_message = "A launch email was already sent from Studio; automation stopped."
        row.last_error_at = now
        return
    already_queued = row.published_ref == ref
    _publish_link(row, event, ref)
    if not already_queued:
        _warn_late_notice(row, event, now)
    row.sent_at = now
    row.state = State.SENT


def _cleanup(row: EventLivestream) -> None:
    """Delete this event's own not-yet-live broadcast and stream."""
    if not row.broadcast_id and not row.stream_id:
        return
    if row.live_at or row.state in {State.STARTING, State.LIVE, State.SENT}:
        return
    result = dapier.call(
        "delete",
        {
            "event_ref": event_ref(row.event),
            "broadcast_id": row.broadcast_id or None,
            "stream_id": row.stream_id or None,
            "zoom_meeting_id": row.zoom_meeting_id if row.zoom_meeting_created else None,
        },
    )
    if row.zoom_meeting_created and result.get("zoom_meeting_deleted"):
        row.zoom_meeting_id = ""
        row.zoom_meeting_created = False
    row.broadcast_id = row.stream_id = row.watch_url = row.studio_url = ""
    row.managed_recovery = False
    row.prepared_for_start = row.prepared_at = None


def _precheck_db() -> str:
    """Use the local standby for read-only prechecks outside a transaction.

    Inside ``POST /internal/jobs/run``, ``community_base.jobs.ingress`` has
    already written to ``cb_jobs_jobintent`` on ``default``, which sets
    ``core.db_router._wrote_in_request`` and makes ``replica_reads()`` inert.
    Explicitly routing read-only idle prechecks to ``replica`` when outside an
    atomic block keeps idle per-minute ticks at zero handler primary SQL.
    """

    if "replica" in settings.DATABASES and not connections["default"].in_atomic_block:
        return "replica"
    return "default"


def _row_snapshot(row: EventLivestream) -> tuple[Any, ...]:
    return (
        row.state,
        row.mode,
        row.managed_recovery,
        row.zoom_meeting_id,
        row.zoom_meeting_created,
        row.broadcast_id,
        row.stream_id,
        row.watch_url,
        row.studio_url,
        row.prepared_for_start,
        row.prepared_at,
        row.thumbnail_broadcast_id,
        row.thumbnail_sha256,
        row.thumbnail_set_at,
        row.thumbnail_attempted_at,
        row.thumbnail_alerted_at,
        row.thumbnail_error,
        row.academy_playlist_id,
        row.academy_playlist_broadcast_id,
        row.academy_playlist_added_at,
        row.academy_playlist_attempted_at,
        row.academy_playlist_alerted_at,
        row.academy_playlist_error,
        row.started_at,
        row.live_at,
        row.sent_at,
        row.published_ref,
        row.provider_ready,
        row.attempts,
        row.next_attempt_at,
        row.last_error_code,
        row.last_error_message,
        row.last_error_at,
    )


def advance(row: EventLivestream, now: datetime) -> None:
    """Move one row as far as the clock and the providers allow; persist ids each step."""

    event = row.event
    ended = has_ended(event.start_datetime, event.end_datetime, now)
    if row.finish_requested_at and row.state != State.FINISHED:
        recovery.finish(row, event_ref(event), now)
        return
    if row.managed_recovery and row.live_at and row.mode == Mode.AUTO:
        if row.state != State.FINISHED:
            recovery.monitor(row, event_ref(event), now)
            if (
                row.state != State.LIVE
                or ended
                or not is_published(event)
                or row.finish_requested_at
            ):
                return
    if row.next_attempt_at and now < row.next_attempt_at:
        return
    before = _row_snapshot(row)
    try:
        if row.mode == Mode.OFF or not is_published(event):
            target = State.OFF if row.mode == Mode.OFF else State.CANCELLED
            if row.state not in {State.LIVE, State.SENT, State.STARTING}:
                _cleanup(row)
                row.state = target
            _clear_error(row)
            return
        if row.mode == Mode.MANUAL or row.state in {State.SENT, State.FAILED}:
            return
        if ended and not (row.managed_recovery and row.state == State.STARTING):
            if row.broadcast_id and not row.live_at and row.state != State.FINISHED:
                try:
                    _check(row, now)
                except DapierError:
                    logger.warning(
                        "livestream_final_provider_check_failed",
                        extra={"event_ref": event_ref(event)},
                    )
            if row.state != State.FINISHED:
                row.state = State.FINISHED
            return
        if now < prepare_at(event):
            if row.state not in {State.STARTING, State.LIVE}:
                if row.broadcast_id and row.prepared_for_start != event.start_datetime:
                    # Rescheduled later than the prepare window: keep ids, refresh at T-60.
                    row.state = State.WAITING
                elif not row.broadcast_id:
                    row.state = State.WAITING
            return
        if row.state not in {State.STARTING, State.LIVE} and (
            not row.broadcast_id or row.prepared_for_start != event.start_datetime
        ):
            _prepare(row, event, now)
            row.save()
            just_prepared = True
        else:
            just_prepared = False
        if (
            row.state == State.WAITING
            and row.broadcast_id
            and row.prepared_for_start == event.start_datetime
        ):
            # Resumed from manual with resources still prepared for this start.
            row.state = State.PREPARED
        if row.state in {State.PREPARED, State.STARTING, State.LIVE} and row.broadcast_id:
            # The poster goes on first: the broadcast shows the right art before
            # any calendar/Join link goes out. A thumbnail failure never blocks
            # the publishing below; it stays visible on the row and is retried.
            # After a (re-)prepare the reused broadcast keeps its old hash, so
            # force one poster re-check: a rescheduled date renders new art and
            # uploads it once, an unchanged poster skips the duplicate upload.
            ensure_thumbnail(row, event, now, force=just_prepared)
            # Academy filing is independent like the poster: a prepared public
            # Academy broadcast is filed once in the Academy playlist, retried
            # on its own error, never duplicating and never blocking the send.
            ensure_academy_playlist(row, event, now, force=just_prepared)
        if row.state == State.PREPARED:
            event = _publish_prepared_calendar(row, event)
            row.event = event
        noticed = True
        if row.state == State.PREPARED and now >= notice_at(event):
            noticed = _notice(row, event, now)
        if row.state == State.PREPARED and now >= event.start_datetime:
            if not _start(row, now):
                return
            row.save()
        if row.state == State.STARTING:
            _check(row, now)
            row.save()
        if row.state == State.LIVE:
            _send(row, event, now)
        if row.state != State.MANUAL and (noticed or row.state != State.PREPARED):
            # A manual hand-over and a pending notice keep their reason visible.
            _clear_error(row)
    except DapierError as error:
        _record_error(row, error, now)
    finally:
        if _row_snapshot(row) != before:
            row.save()


def due_rows(now: datetime, *, using: str | None = None):
    qs = EventLivestream.objects.all()
    if using is not None:
        qs = qs.using(using)
    return (
        qs.select_related("event")
        .filter(
            Q(
                event__start_datetime__gte=now - HORIZON_PAST,
                event__start_datetime__lte=now + HORIZON_FUTURE,
            )
            | Q(managed_recovery=True, live_at__isnull=False, mode=Mode.AUTO)
            | Q(finish_requested_at__isnull=False)
        )
        .exclude(state=State.FINISHED)
        .exclude(
            Q(state=State.SENT)
            & ~Q(managed_recovery=True, mode=Mode.AUTO)
            & Q(finish_requested_at__isnull=True)
        )
        .exclude(mode=Mode.OFF, broadcast_id="", stream_id="", state=State.OFF)
        .exclude(mode=Mode.MANUAL, state=State.MANUAL, finish_requested_at__isnull=True)
        .exclude(
            mode=Mode.AUTO,
            state=State.WAITING,
            broadcast_id="",
            event__status__in=PUBLISHED_STATUSES,
            event__start_datetime__gt=now + PREPARE_LEAD,
        )
        .exclude(
            Q(next_attempt_at__gt=now)
            & Q(finish_requested_at__isnull=True)
            & ~Q(managed_recovery=True, live_at__isnull=False, mode=Mode.AUTO)
        )
        .order_by("event__start_datetime")
    )


def reconcile_due(now: datetime | None = None) -> int:
    """Advance every due row, each under its own row lock."""

    now = now or timezone.now()
    pks = list(due_rows(now, using=_precheck_db()).values_list("pk", flat=True)[:200])
    if not pks:
        return 0
    advanced = 0
    for pk in pks:
        with transaction.atomic():
            row = (
                EventLivestream.objects.select_for_update(skip_locked=True)
                .select_related("event")
                .filter(pk=pk)
                .first()
            )
            if row is None:
                continue
            advance(row, now)
            advanced += 1
    return advanced
