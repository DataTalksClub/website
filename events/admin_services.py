"""Application services for managing events, speakers, banners, and registrants."""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
import unicodedata
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import mistune
from community_base.events.models import Event, EventHost, EventRegistration, EventReminder, Host
from community_base.events.services import cancel_event, publish_event
from community_base.kernel.services import ServiceContext
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Exists, OuterRef, Prefetch, Q, QuerySet
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.text import slugify

from content.catalogue import people_by_slug, person_paths_by_slug
from content.models import EventMergedIdentity
from core.audit import AuditWriteContext, record_audit_event
from core.cyrillic import CYRILLIC_PATTERN
from core.models import AuditEvent, Sponsor, SponsorPlacementAssignment
from core.runtime_config import get_str_setting
from core.security import UnsafeInputError, validate_url
from core.sponsors import SPONSOR_PLACEMENT_PUBLIC_DIRECTORY
from event_registrants.models import (
    EventBannerUploadChunk,
    EventOperatorConfig,
    EventRegistrationMeta,
    EventSponsor,
    RegistrationRule,
)

from . import publication
from .cohorts import (
    QnaLink,
    UnknownEventCohort,
    cohort_entry,
    cohort_link,
    cohort_ref,
    set_event_cohort,
)
from .identity import (
    EventIdentityError,
    create_event_identity,
    decode_event_tags,
    encode_event_tags,
    host_profile_url,
    package_kind_for_type,
)
from .lifecycle import (
    ARCHIVED,
    CANCELLED,
    DRAFT,
    PAST,
    UPCOMING,
    derived_status,
    is_published,
    status_q,
)
from .pictures import (
    ALLOWED_PICTURE_TYPES,
    MAX_PICTURE_BYTES,
    PICTURE_REQUIRED,
    EventPicture,
    EventPictureInvalid,
    EventPictureRequired,
)
from .publication import EventNotPublishable, completeness_gaps, require_publishable
from .queries import admin_qna_link, admin_qna_links
from .sponsors import UnknownEventSponsor, set_event_sponsors, sponsor_entries, sponsor_entry
from .stream_location import effective_location

if TYPE_CHECKING:
    from .launch_mail import LaunchResult

DEFAULT_REMINDER_INTERVALS: tuple[str, ...] = ("24h", "20m")
ALLOWED_BANNER_TYPES: dict[str, str] = ALLOWED_PICTURE_TYPES
MAX_BANNER_BYTES = MAX_PICTURE_BYTES

_MARKDOWN = mistune.create_markdown(escape=False)


class EventAdminError(ValueError):
    """Domain validation or lookup error mapped to HTTP status codes."""

    def __init__(self, message: str, *, status: int = 400, code: str = "validation_error") -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _parse_dt(raw: Any, *, field: str) -> datetime:
    if isinstance(raw, datetime):
        dt = raw
    elif isinstance(raw, str) and raw.strip():
        parsed = parse_datetime(raw.strip())
        if parsed is None:
            raise EventAdminError(f"Invalid ISO 8601 datetime for {field}.")
        dt = parsed
    else:
        raise EventAdminError(f"{field} is required.")
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return dt


def _render_markdown(text: str) -> str:
    if not text:
        return ""
    return str(_MARKDOWN(text))


def _resolve_event(
    event_id: uuid.UUID | str | int, *, queryset: QuerySet[Event] | None = None
) -> Event:
    events = Event.objects.all() if queryset is None else queryset
    if isinstance(event_id, uuid.UUID):
        event = events.filter(content_id=event_id).first()
    elif isinstance(event_id, int) or (isinstance(event_id, str) and event_id.isdigit()):
        event = events.filter(public_id=int(event_id)).first()
    elif isinstance(event_id, str):
        try:
            parsed = uuid.UUID(event_id)
        except ValueError:
            event = events.filter(slug=event_id).first()
        else:
            event = events.filter(content_id=parsed).first()
    else:
        event = None
    if event is None:
        raise EventAdminError("Event was not found.", status=404, code="event_not_found")
    return event


def _get_config(event: Event) -> EventOperatorConfig | None:
    try:
        return event.operator_config
    except EventOperatorConfig.DoesNotExist:
        return None


def _public_url(event: Event, origin: str | None = None) -> str:
    if event.public_id is None or not is_published(event):
        return ""
    if origin is None:
        origin = get_str_setting("site.origin.canonical")
    return f"{origin}/events/{event.public_id}/{event.slug}"


def _banner_url(event: Event, config: EventOperatorConfig | None) -> str:
    del event
    if config is not None and config.banner_object_key:
        return f"/{config.banner_object_key.lstrip('/')}"
    return ""


#: Rows ``GET /api/v1/admin/events`` returns without a ``limit`` parameter, and its ceiling.
DEFAULT_EVENT_LIST_LIMIT = 20
MAX_EVENT_LIST_LIMIT = 200
_SPEAKER_LINKS_ATTR = "admin_speaker_links"


def _admin_event_base_queryset() -> QuerySet[Event]:
    """Events with core 1:1 relations and speakers prefetched, without sponsors."""

    return Event.objects.select_related(
        "event_series",
        "cohort_link__cohort__course",
        "operator_config__referral_campaign",
        "operator_config__referral_cohort",
        "qna_session",
    ).prefetch_related(
        Prefetch(
            "event_host_links",
            queryset=EventHost.objects.exclude(role="host")
            .select_related("host")
            .order_by("position", "pk"),
            to_attr=_SPEAKER_LINKS_ATTR,
        ),
    )


def _admin_sponsor_queryset() -> QuerySet[EventSponsor]:
    """Event sponsors with public-directory listing checked via EXISTS (no assignments query)."""

    return (
        EventSponsor.objects.select_related("sponsor")
        .annotate(
            _public_directory_listed=Exists(
                SponsorPlacementAssignment.objects.filter(
                    sponsor_id=OuterRef("sponsor_id"),
                    placement_key=SPONSOR_PLACEMENT_PUBLIC_DIRECTORY,
                    enabled=True,
                )
            )
        )
        .order_by("position", "id")
    )


def _sponsor_entry_from_link(link: EventSponsor) -> dict[str, Any]:
    if not hasattr(link, "_public_directory_listed"):
        return sponsor_entry(link.sponsor)
    sponsor = link.sponsor
    listed = sponsor.lifecycle == Sponsor.Lifecycle.ACTIVE and bool(link._public_directory_listed)
    page_url = f"/sponsors#{slugify(sponsor.name)}" if listed else sponsor.url
    return {
        "key": sponsor.key,
        "name": sponsor.name,
        "logo_url": sponsor.logo_url,
        "url": page_url,
        "external": bool(page_url) and not page_url.startswith("/"),
    }


def _admin_sponsor_entries(event: Event) -> list[dict[str, Any]]:
    prefetched = getattr(event, "_prefetched_objects_cache", {}).get("event_sponsors")
    if prefetched is not None:
        return [_sponsor_entry_from_link(link) for link in prefetched]
    return sponsor_entries(event)


def admin_event_queryset() -> QuerySet[Event]:
    """Events with everything :func:`serialize_admin_event` reads, in a fixed number of statements.

    Intake cc786590: the list serialised each event with ~4 statements of its
    own (operator config, speakers, sponsors, Q&A room); an unfiltered list
    of 200 events ran 810 statements.  Q&A links come from
    :func:`events.queries.admin_qna_links` (using the preloaded ``qna_session``
    for standalone rows and at most one read-router statement for series/cohort
    rooms), and sponsor directory visibility is folded into the sponsor
    prefetch via ``EXISTS`` so ``core_sponsorplacementassignment`` never costs
    an extra round trip.
    """

    return _admin_event_base_queryset().prefetch_related(
        Prefetch("event_sponsors", queryset=_admin_sponsor_queryset()),
    )


def _speaker_links(event: Event) -> list[EventHost]:
    prefetched = getattr(event, _SPEAKER_LINKS_ATTR, None)
    if prefetched is not None:
        return list(prefetched)
    return list(
        event.event_host_links.exclude(role="host")
        .select_related("host")
        .order_by("position", "pk")
    )


def _registration_counts(event: Event) -> dict[str, int]:
    """The five registration counts in one aggregate statement."""

    statuses = EventRegistration.Status
    counts = EventRegistration.objects.filter(event=event).aggregate(
        total=Count("pk"),
        confirmed=Count("pk", filter=Q(status=statuses.CONFIRMED)),
        attended=Count("pk", filter=Q(status=statuses.ATTENDED)),
        cancelled=Count("pk", filter=Q(status=statuses.CANCELLED)),
        pending_verification=Count("pk", filter=Q(status=statuses.PENDING_VERIFICATION)),
    )
    return {key: int(value or 0) for key, value in counts.items()}


_UNRESOLVED = object()


def serialize_admin_event(
    event: Event,
    *,
    include_registrations: bool = False,
    qna_link: QnaLink | None | object = _UNRESOLVED,
    origin: str | None = None,
    sponsors: list[dict[str, Any]] | None = None,
    person_paths: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    # ``origin`` is the ``site.origin.canonical`` setting the caller already
    # read: the list passes one value for every row instead of resolving the
    # setting per event (40 lookups for a full page, one stamp check each).
    if origin is None:
        origin = get_str_setting("site.origin.canonical")
    event_type, season, episode = decode_event_tags(event.tags)
    display_tags = [
        tag
        for tag in (event.tags or [])
        if isinstance(tag, str) and not tag.startswith(("dtc-type:", "dtc-season:", "dtc-episode:"))
    ]
    config = _get_config(event)
    links = [
        {"label": link.host.external_ref or link.host.slug, "host": link.host}
        for link in _speaker_links(event)
    ]
    speakers = [
        {
            "id": item["host"].pk,
            "short": item["host"].external_ref or item["host"].slug,
            "name": item["host"].name,
            "role": item["host"].kind,
            "public_path": host_profile_url(item["host"], person_paths=person_paths),
        }
        for item in links
    ]
    reminders_enabled = config.reminders_enabled if config is not None else True
    reminder_intervals = (
        list(config.reminder_intervals)
        if config is not None and config.reminder_intervals
        else (list(DEFAULT_REMINDER_INTERVALS) if reminders_enabled else [])
    )
    payload: dict[str, Any] = {
        "id": str(event.content_id) if event.content_id else "",
        "pk": event.pk,
        "public_id": event.public_id,
        "slug": event.slug,
        "title": event.title,
        "description": event.description,
        "type": event_type or "",
        "kind": event.kind,
        "platform": event.platform,
        # Derived: draft/cancelled/archived as stored, otherwise upcoming,
        # in_progress or past from the schedule (``events.lifecycle``).
        "status": derived_status(event),
        "start_datetime": _iso(event.start_datetime),
        "end_datetime": _iso(event.end_datetime),
        "timezone": event.timezone,
        "location": event.location,
        "zoom_join_url": event.zoom_join_url,
        "recording_url": event.recording_url,
        "season": season,
        "episode": episode,
        "tags": display_tags,
        "materials": list(event.materials or []),
        "speakers": speakers,
        "public_path": (
            f"/events/{event.public_id}/{event.slug}" if event.public_id is not None else ""
        ),
        "public_url": _public_url(event, origin),
        "banner_url": _banner_url(event, config),
        "reminders_enabled": reminders_enabled,
        "reminder_intervals": reminder_intervals,
        "sponsor_sharing_enabled": config.sponsor_sharing_enabled if config is not None else False,
        "collect_company": config.collect_company if config is not None else False,
        "sponsor_name": config.sponsor_name if config is not None else "",
        # Who may register (``events.registration_rules``).
        **_registration_rule_payload(config),
        # Directory sponsors of a sponsored event (``events.sponsors``), in order.
        "sponsors": _admin_sponsor_entries(event) if sponsors is None else sponsors,
        # The course cohort (``events.cohorts``): ref, title, page path and
        # whether this event hosts the cohort's shared Q&A room.
        "cohort": cohort_entry(event),
        # The website Q&A room the public page links (derived, read-only):
        # the cohort's shared room or the event's own, "" when none is public.
        **_qna_fields(event, qna_link, origin=origin),
        "published_at": _iso(event.published_at),
        "updated_at": _iso(event.updated_at),
    }
    if include_registrations:
        payload["registration_counts"] = _registration_counts(event)
    return payload


def _qna_fields(
    event: Event,
    resolved: QnaLink | None | object = _UNRESOLVED,
    *,
    origin: str | None = None,
) -> dict[str, Any]:
    link = admin_qna_link(event) if resolved is _UNRESOLVED else resolved
    if not isinstance(link, QnaLink):
        return {"qna_url": "", "qna_shared": False}
    if origin is None:
        origin = get_str_setting("site.origin.canonical")
    return {"qna_url": f"{origin.rstrip('/')}{link.path}", "qna_shared": link.shared}


def _apply_cohort(event: Event, data: Mapping[str, Any]) -> None:
    """Apply ``cohort`` ("<course>/<identifier>"; "" or None clears) and ``cohort_qna_host``."""

    has_cohort = "cohort" in data
    has_host = "cohort_qna_host" in data and data["cohort_qna_host"] is not None
    if not has_cohort and not has_host:
        return
    host = bool(data["cohort_qna_host"]) if has_host else None
    if has_cohort:
        raw = data["cohort"]
        if raw is not None and not isinstance(raw, str):
            raise EventAdminError("cohort must be '<course-slug>/<cohort-identifier>' or ''.")
        ref: str | None = raw
    else:
        current = cohort_link(event)
        ref = cohort_ref(current.cohort) if current is not None else None
    try:
        set_event_cohort(event, ref, hosts_qna=host)
    except UnknownEventCohort as exc:
        raise EventAdminError(str(exc), code="unknown_cohort") from exc


def _find_speaker(hosts: QuerySet[Host], short: str) -> Host | None:
    return hosts.filter(external_ref=short).first() or hosts.filter(slug=short).first()


def _resolve_or_create_speaker(short: str) -> Host:
    key = short.strip().lstrip("@")
    if not key:
        raise EventAdminError("Speaker short key cannot be blank.")
    existing = _find_speaker(Host.objects.all(), key)
    if existing is not None:
        return existing
    catalogue_people = people_by_slug()
    person = catalogue_people.get(key)
    if person is None:
        raise EventAdminError(
            f"Speaker '{key}' not found in people catalogue. Create a profile first or run "
            f"`dtc events speakers create --short {key} --name '...'`.",
            status=400,
            code="speaker_not_found",
        )
    name = str(person.get("title") or person.get("name") or key)[:200]
    slug = slugify(key)[:200] or f"speaker-{uuid.uuid4().hex[:8]}"
    host, _created = Host.objects.get_or_create(
        slug=slug,
        defaults={
            "name": name,
            "kind": "speaker",
            "external_ref": key,
            "is_active": True,
        },
    )
    return host


def _publish(event: Event) -> Event:
    """Publish through the package, but only an event with a type and a speaker.

    See :mod:`events.publication`: a published event without either draws a
    poorer row on the public pages, so it is refused here rather than shown.
    """

    try:
        require_publishable(event)
    except EventNotPublishable as exc:
        raise EventAdminError(exc.messages[0], code="event_not_publishable") from exc
    return publish_event(event)


def _maybe_enable_livestream_auto_default(event: Event) -> None:
    """Best-effort durable default: auto-opt a newly published eligible event.

    Never fails publication and never mails: a disabled rollout flag, an
    ineligible event, or an existing livestream row simply skips. Provider
    work still happens only on the reconcile tick.
    """

    import logging

    try:
        from event_livestream.services import maybe_enable_auto_default

        maybe_enable_auto_default(event)
    except Exception:
        logging.getLogger(__name__).exception("livestream_auto_default_skipped")


def _sync_event_speakers(event: Event, speaker_shorts: list[str]) -> None:
    hosts = [_resolve_or_create_speaker(short) for short in speaker_shorts]
    links = event.event_host_links
    links.exclude(role="host").delete()
    start = max(links.values_list("position", flat=True), default=-1) + 1
    for position, host in enumerate(hosts, start=start):
        EventHost.objects.create(event=event, host=host, position=position, role="speaker")


def _reject_cyrillic(fields: Mapping[str, Any]) -> None:
    """Refuse author-entered public text containing Cyrillic (the site is English-only).

    ``fields`` maps a field name to a string or a list of strings.  The first
    offending field raises a 400 naming it and the Cyrillic characters found,
    so a single homoglyph (Cyrillic U+0441 for Latin "c") is easy to locate.
    """

    for field, value in fields.items():
        values = value if isinstance(value, list | tuple) else [value]
        found = sorted(
            {
                char
                for item in values
                if isinstance(item, str)
                for char in CYRILLIC_PATTERN.findall(item)
            }
        )
        if found:
            characters = ", ".join(f"'{char}' (U+{ord(char):04X})" for char in found)
            raise EventAdminError(
                f"Event {field} must be English: it contains Cyrillic characters "
                f"{characters}. Translate the text or replace them with Latin letters."
            )


def _encode_all_tags(
    *,
    event_type: str | None,
    season: int | None,
    episode: int | None,
    display_tags: list[str],
) -> list[str]:
    base = encode_event_tags(event_type=event_type, season=season, episode=episode)
    extras = [str(tag).strip() for tag in display_tags if str(tag).strip()]
    _reject_cyrillic({"tags": extras})
    return [*base, *extras]


EVENT_AUDIT_TARGET_TYPE = "events.event"


def _audit_snapshot(event: Event) -> dict[str, Any]:
    """Return the operator-editable state of ``event`` for the audit trail.

    The description is recorded as a length and digest so a large body never
    bloats the trail, and the Zoom join URL (an access link) only as a short
    digest.
    No registrant or other personal data is read.
    """

    config = _get_config(event)
    description = event.description or ""
    return {
        "title": event.title,
        "slug": event.slug,
        "description": {
            "length": len(description),
            "sha256": hashlib.sha256(description.encode("utf-8")).hexdigest(),
        },
        "kind": event.kind,
        "platform": event.platform,
        "status": event.status,
        "start_datetime": _iso(event.start_datetime),
        "end_datetime": _iso(event.end_datetime),
        "timezone": event.timezone,
        "location": event.location,
        # A short digest, never the access link: a replaced URL is visible as a
        # changed digest without the trail holding a joinable link.
        "zoom_join_url_sha256_12": (
            hashlib.sha256(event.zoom_join_url.encode("utf-8")).hexdigest()[:12]
            if event.zoom_join_url
            else ""
        ),
        "recording_url": event.recording_url,
        "tags": list(event.tags or []),
        "materials": list(event.materials or []),
        # The same rows serialize_admin_event lists (prefetched by
        # admin_event_queryset), so a loaded event costs no statement here.
        "speakers": [link.host.slug for link in _speaker_links(event)],
        "reminders_enabled": config.reminders_enabled if config is not None else None,
        "reminder_intervals": list(config.reminder_intervals) if config is not None else None,
        "sponsor_sharing_enabled": (config.sponsor_sharing_enabled if config is not None else None),
        "collect_company": config.collect_company if config is not None else None,
        "sponsor_name": config.sponsor_name if config is not None else None,
        **_registration_rule_payload(config),
        "sponsors": [item["key"] for item in _admin_sponsor_entries(event)],
        "cohort": _cohort_audit(event),
        # A replaced picture shows as a changed digest; the bytes stay out of the trail.
        "picture_sha256_12": (
            config.banner_sha256[:12] if config is not None and config.banner_sha256 else ""
        ),
    }


def _cohort_audit(event: Event) -> str | None:
    entry = cohort_entry(event)
    if entry is None:
        return None
    return f"{entry['ref']} (qna host)" if entry["hosts_qna"] else str(entry["ref"])


def _audit_event_write(
    *,
    action: str,
    event: Event,
    before: Mapping[str, Any] | None,
    context: ServiceContext | None,
) -> None:
    """Record a successful event write with the fields it changed."""

    after = _audit_snapshot(event)
    base = before or {}
    changes = {
        field: {"before": base.get(field), "after": value}
        for field, value in after.items()
        if before is None or base.get(field) != value
    }
    record_audit_event(
        action=action,
        target_type=EVENT_AUDIT_TARGET_TYPE,
        target_id=event.content_id,
        target_label=event.slug,
        outcome=AuditEvent.Outcome.SUCCEEDED,
        context=AuditWriteContext.for_actor_ref(context or ServiceContext.from_current()),
        changes=changes,
        metadata={"public_id": event.public_id},
    )


def _apply_sponsors(event: Event, raw: Any) -> None:
    """Replace the event's directory sponsors with the keys in ``raw`` (a list)."""

    if not isinstance(raw, list):
        raise EventAdminError("sponsors must be a list of sponsor directory keys.")
    try:
        set_event_sponsors(event, [str(item) for item in raw])
    except UnknownEventSponsor as exc:
        raise EventAdminError(str(exc), code="unknown_sponsor") from exc


def _validate_materials(raw: Any) -> list[dict[str, str]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise EventAdminError("materials must be a list of {label, url} objects.")
    cleaned: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise EventAdminError("Each material must be an object with label and url.")
        label = str(item.get("label") or "").strip()
        url = str(item.get("url") or "").strip()
        if not label or not url:
            raise EventAdminError("Each material requires non-empty label and url.")
        if len(url) > 500:
            raise EventAdminError("Material url must be 500 characters or fewer.")
        try:
            url = validate_url(url)
        except UnsafeInputError as exc:
            raise EventAdminError(str(exc)) from exc
        cleaned.append({"label": label, "url": url})
    return cleaned


def _normalize_reminder_intervals(raw: Any) -> tuple[bool, list[str]]:
    if raw is None:
        return True, list(DEFAULT_REMINDER_INTERVALS)
    if isinstance(raw, str):
        parts = [item.strip() for item in raw.split(",") if item.strip()]
    elif isinstance(raw, list):
        parts = [str(item).strip() for item in raw if str(item).strip()]
    else:
        raise EventAdminError("reminder_intervals must be a list or comma-separated string.")
    if parts == ["none"] or parts == []:
        return False, []
    return True, parts


def _list_limit(raw: Any) -> int:
    if raw is None or not str(raw).strip():
        return DEFAULT_EVENT_LIST_LIMIT
    try:
        limit = int(str(raw).strip())
    except ValueError as exc:
        raise EventAdminError(
            f"limit must be a whole number from 1 to {MAX_EVENT_LIST_LIMIT}.",
            code="invalid_limit",
        ) from exc
    if not 1 <= limit <= MAX_EVENT_LIST_LIMIT:
        raise EventAdminError(
            f"limit must be a whole number from 1 to {MAX_EVENT_LIST_LIMIT}.",
            code="invalid_limit",
        )
    return limit


def list_events(
    payload: Mapping[str, Any] | None = None, *, context: ServiceContext | None = None
) -> dict[str, Any]:
    """Events for operators, newest first (``upcoming``: soonest first).

    Query parameters: ``status``, ``upcoming``, ``past``, ``public_id``,
    ``slug`` and ``limit`` (rows to return, default 20, at most 200).
    ``has_more`` says whether more rows matched than were returned.
    """

    del context
    params = dict(payload or {})
    limit = _list_limit(params.get("limit"))
    qs = (
        _admin_event_base_queryset()
        .annotate(_has_sponsors=Exists(EventSponsor.objects.filter(event_id=OuterRef("pk"))))
        .defer("description_html")
        .order_by("-start_datetime", "pk")
    )
    now = timezone.now()
    status = str(params.get("status") or "").strip()
    if status:
        try:
            qs = qs.filter(status_q(status, now))
        except ValueError as exc:
            raise EventAdminError(f"Unknown event status '{status}'.") from exc
    if str(params.get("upcoming") or "").lower() in {"1", "true", "yes"}:
        qs = qs.filter(status_q(UPCOMING, now)).order_by("start_datetime", "pk")
    if str(params.get("past") or "").lower() in {"1", "true", "yes"}:
        qs = qs.filter(status_q(PAST, now))
    public_id = params.get("public_id")
    if public_id is not None and str(public_id).strip():
        qs = qs.filter(public_id=int(public_id))
    slug = str(params.get("slug") or "").strip()
    if slug:
        qs = qs.filter(slug=slug)
    events = list(qs[: limit + 1])
    has_more = len(events) > limit
    events = events[:limit]
    # Fetch sponsors only when at least one row on this page actually has any
    # (0 queries when none are sponsored, 1 EXISTS-annotated query otherwise).
    sponsored_ids = [event.pk for event in events if getattr(event, "_has_sponsors", True)]
    sponsors_by_event: dict[int, list[dict[str, Any]]] = {}
    if sponsored_ids:
        for link in _admin_sponsor_queryset().filter(event_id__in=sponsored_ids):
            sponsors_by_event.setdefault(link.event_id, []).append(_sponsor_entry_from_link(link))
    # One origin for every row (not one setting resolution per event), and at
    # most one Q&A statement through the read router (0 for standalone pages).
    origin = get_str_setting("site.origin.canonical")
    qna_links = admin_qna_links(events)
    person_paths = (
        person_paths_by_slug()
        if any(link.host.external_ref for event in events for link in _speaker_links(event))
        else {}
    )
    items = [
        serialize_admin_event(
            event,
            qna_link=qna_links[event.pk],
            origin=origin,
            sponsors=sponsors_by_event.get(event.pk, []),
            person_paths=person_paths,
        )
        for event in events
    ]
    return {"items": items, "total_count": len(items), "limit": limit, "has_more": has_more}


def get_event_detail(
    payload: Mapping[str, Any] | None = None,
    *,
    event_id: uuid.UUID | str | int | None = None,
    context: ServiceContext | None = None,
) -> dict[str, Any]:
    del context
    target = event_id if event_id is not None else (payload or {}).get("event_id")
    if target is None:
        raise EventAdminError("event_id is required.")
    if (payload or {}).get("view") == "launch":
        from .launch_operations import read_launch_status

        return read_launch_status(target)
    event = _resolve_event(target, queryset=admin_event_queryset())
    return {"event": serialize_admin_event(event, include_registrations=True)}


# Private namespace for event identities derived from a DataOps Card UUID.
# Never change it: the derived ``Event.content_id`` is the retry key.
DATAOPS_CARD_EVENT_NAMESPACE = uuid.UUID("5d0d9a63-6f0b-5c77-9a52-1c3f6b1e7a42")


class DataOpsCardKey:
    """Marks a ``content_id`` derived from an authorised DataOps Card.

    Only ``management_api`` builds one, after checking the caller is a service
    principal; a JSON payload cannot carry this type, so Studio and other
    callers can never set it.
    """

    __slots__ = ("content_id", "include_details")

    def __init__(self, card_id: uuid.UUID, *, include_details: bool) -> None:
        self.content_id = uuid.uuid5(DATAOPS_CARD_EVENT_NAMESPACE, str(card_id))
        self.include_details = include_details


def _existing_card_event(key: DataOpsCardKey) -> dict[str, Any] | None:
    event = Event.objects.filter(content_id=key.content_id).first()
    if event is None:
        return None
    if key.include_details:
        return {"event": serialize_admin_event(event, include_registrations=True)}
    return {
        "event": {
            "id": str(event.content_id),
            "public_id": event.public_id,
            "public_url": _public_url(event),
            "status": derived_status(event),
        }
    }


def create_event(
    payload: Mapping[str, Any], *, context: ServiceContext | None = None
) -> dict[str, Any]:
    key = (payload or {}).get("_dataops_card_key")
    if not isinstance(key, DataOpsCardKey):
        return _create_event(payload, context=context)
    # Replay returns the current event before any other requirement.
    replay = _existing_card_event(key)
    if replay is not None:
        return replay
    _refuse_retired_card_identity(key.content_id)
    try:
        # The savepoint rolls back a lost duplicate race so the surrounding
        # transaction stays usable for the recovery read.
        with transaction.atomic():
            return _create_event(payload, context=context)
    except (IntegrityError, EventAdminError) as exc:
        # A concurrent client may have committed the deterministic event and
        # consumed the staged picture (picture_required) or hit the unique key.
        if isinstance(exc, EventAdminError) and exc.code != PICTURE_REQUIRED:
            raise
        replay = _existing_card_event(key)
        if replay is None:
            raise
        return replay


def _refuse_retired_card_identity(content_id: uuid.UUID) -> None:
    """A reviewed merge retired this UUID; never resurrect it silently."""
    if EventMergedIdentity.objects.filter(content_id=content_id).exists():
        raise EventAdminError(
            "This DataOps Card's event was merged into another event; "
            "explicit re-adoption is required.",
            status=409,
            code="dataops_card_identity_retired",
        )


@transaction.atomic
def _create_event(
    payload: Mapping[str, Any], *, context: ServiceContext | None = None
) -> dict[str, Any]:
    data = dict(payload or {})
    card_key = data.get("_dataops_card_key")
    card_event_id = card_key.content_id if isinstance(card_key, DataOpsCardKey) else None
    if "picture_chunk" in data:
        # A chunk of the picture this create call will name by upload_id.
        return stage_event_picture_chunk(
            data["picture_chunk"], is_continuation=bool(data.get("_is_continuation_chunk"))
        )
    title = str(data.get("title") or "").strip()
    if not title:
        raise EventAdminError("title is required.")
    start_dt = _parse_dt(data.get("start_datetime"), field="start_datetime")
    end_dt = (
        _parse_dt(data.get("end_datetime"), field="end_datetime")
        if data.get("end_datetime")
        else None
    )
    if end_dt is not None and end_dt < start_dt:
        raise EventAdminError("end_datetime must not precede start_datetime.")

    event_type = str(data.get("type") or "").strip() or None
    kind = str(data.get("kind") or "").strip() or (
        package_kind_for_type(event_type) if event_type else "standard"
    )
    platform = str(data.get("platform") or "custom").strip()
    tz_name = str(data.get("timezone") or "Europe/Berlin").strip()
    description = str(data.get("description") or "")
    # No location named: the event streams at the site's default stream URL.
    location = effective_location(str(data.get("location") or ""), platform=platform)
    zoom_join_url = str(data.get("zoom_join_url") or "").strip()
    recording_url = str(data.get("recording_url") or "").strip()
    slug = (
        str(data.get("slug") or "").strip()
        or slugify(title)[:70]
        or f"event-{uuid.uuid4().hex[:8]}"
    )
    season = int(data["season"]) if data.get("season") is not None else None
    episode = int(data["episode"]) if data.get("episode") is not None else None
    display_tags = list(data.get("tags") or [])
    materials = _validate_materials(data.get("materials"))
    publish_now = bool(data.get("publish", True))
    sponsor_name = str(data.get("sponsor_name") or "").strip()
    _reject_cyrillic(
        {
            "title": title,
            "slug": slug,
            "description": description,
            "location": location,
            "materials": [item["label"] for item in materials],
            "sponsor_name": sponsor_name,
        }
    )

    # Every event has a type and a speaker from the moment it exists, draft or
    # not (events.identity.create_event_identity is the only creation path).
    if event_type is None:
        raise EventAdminError(
            "type is required: every event needs a type.", code="event_type_required"
        )
    speaker_shorts = data.get("speakers")
    if not isinstance(speaker_shorts, list) or not [
        item for item in speaker_shorts if str(item).strip()
    ]:
        raise EventAdminError(
            "speakers is required: every event needs at least one speaker.",
            code="event_speakers_required",
        )
    hosts = [_resolve_or_create_speaker(str(item)) for item in speaker_shorts if str(item).strip()]
    _reject_cyrillic({"tags": [str(tag).strip() for tag in display_tags if str(tag).strip()]})
    if not description.strip():
        raise EventAdminError(
            "description is required: every event needs a description.",
            code="event_description_required",
        )
    # An uploaded banner is optional (the event's picture is its HTML/CSS
    # event-art); when sent it is written in the same transaction as the
    # event (events.pictures): inline base64, or an upload staged in chunks.
    picture = _picture_from_payload(data["picture"]) if data.get("picture") is not None else None

    reminders_enabled, reminder_intervals = _normalize_reminder_intervals(
        data.get("reminder_intervals")
    )
    try:
        event = create_event_identity(
            title=title,
            event_type=event_type,
            speakers=hosts,
            starts_at=start_dt,
            ends_at=end_dt,
            season=season,
            episode=episode,
            display_tags=display_tags,
            status="draft",
            event_id=card_event_id,
            description=description,
            picture=picture,
            operator_config={
                "reminders_enabled": reminders_enabled,
                "reminder_intervals": reminder_intervals,
                "sponsor_sharing_enabled": bool(data.get("sponsor_sharing_enabled", False)),
                "collect_company": bool(data.get("collect_company", False)),
                "sponsor_name": sponsor_name,
            },
            fields={
                "slug": slug,
                "description_html": _render_markdown(description),
                "kind": kind,
                "platform": platform,
                "timezone": tz_name,
                "location": location,
                "zoom_join_url": zoom_join_url,
                "recording_url": recording_url,
                "materials": materials,
            },
        )
    except EventIdentityError as exc:
        raise EventAdminError(str(exc), code=str(exc)) from exc
    if card_event_id is not None:
        # A concurrent merge can retire the ID while this insert is waiting.
        _refuse_retired_card_identity(card_event_id)
    _consume_staged_picture(data.get("picture"))
    if data.get("sponsors") is not None:
        _apply_sponsors(event, data["sponsors"])
    _apply_registration_rule(event, data)
    _apply_cohort(event, data)

    if publish_now:
        event = _publish(event)
        _maybe_enable_livestream_auto_default(event)

    _audit_event_write(action="events.admin.created", event=event, before=None, context=context)
    return {"event": serialize_admin_event(event, include_registrations=True)}


@transaction.atomic
def update_event(
    payload: Mapping[str, Any],
    *,
    event_id: uuid.UUID | str | int | None = None,
    context: ServiceContext | None = None,
) -> dict[str, Any]:
    data = dict(payload or {})
    target = event_id if event_id is not None else data.get("event_id")
    if target is None:
        raise EventAdminError("event_id is required.")
    # Loaded once with everything the audit snapshots and the response read
    # (intake 3d5da444: the edit ran 31 primary statements, re-reading the
    # config, speakers, sponsors and cohort for each snapshot and the reply).
    event = _resolve_event(target, queryset=admin_event_queryset())
    if data.get("publish") is False and is_published(event):
        return _unpublish_event(event, data, context=context)
    # An edit may carry an uploaded banner (as create does); it is optional.
    picture = _picture_from_payload(data["picture"]) if data.get("picture") is not None else None
    before = _audit_snapshot(event)
    stored_event = _field_values(event)

    event_type, season, episode = decode_event_tags(event.tags)
    display_tags = [
        tag
        for tag in (event.tags or [])
        if isinstance(tag, str) and not tag.startswith(("dtc-type:", "dtc-season:", "dtc-episode:"))
    ]
    schedule_changed = False

    if "title" in data and data["title"] is not None:
        title = str(data["title"]).strip()
        if not title:
            raise EventAdminError("title cannot be blank.")
        event.title = title
    if "slug" in data and data["slug"] is not None:
        event.slug = str(data["slug"]).strip() or event.slug
    if "description" in data and data["description"] is not None:
        event.description = str(data["description"])
        event.description_html = _render_markdown(event.description)
    if "type" in data:
        event_type = str(data["type"] or "").strip() or None
    if "kind" in data and data["kind"] is not None:
        event.kind = str(data["kind"]).strip()
    if "platform" in data and data["platform"] is not None:
        event.platform = str(data["platform"]).strip()
    # A schedule field sent with its current value is no reschedule: the
    # calendar sequence moves only when the time or place really changes.
    if "start_datetime" in data and data["start_datetime"] is not None:
        start = _parse_dt(data["start_datetime"], field="start_datetime")
        schedule_changed = schedule_changed or start != event.start_datetime
        event.start_datetime = start
    if "end_datetime" in data:
        end = (
            _parse_dt(data["end_datetime"], field="end_datetime") if data["end_datetime"] else None
        )
        schedule_changed = schedule_changed or end != event.end_datetime
        event.end_datetime = end
    if event.end_datetime is not None and event.end_datetime < event.start_datetime:
        raise EventAdminError("end_datetime must not precede start_datetime.")
    if "timezone" in data and data["timezone"] is not None:
        event.timezone = str(data["timezone"]).strip()
    if "location" in data and data["location"] is not None:
        location = str(data["location"]).strip()
        schedule_changed = schedule_changed or location != event.location
        event.location = location
    if "zoom_join_url" in data and data["zoom_join_url"] is not None:
        event.zoom_join_url = str(data["zoom_join_url"]).strip()
    if "recording_url" in data and data["recording_url"] is not None:
        event.recording_url = str(data["recording_url"]).strip()
    if "season" in data:
        season = int(data["season"]) if data["season"] is not None else None
    if "episode" in data:
        episode = int(data["episode"]) if data["episode"] is not None else None
    if "tags" in data and data["tags"] is not None:
        display_tags = list(data["tags"])
    if "materials" in data:
        event.materials = _validate_materials(data["materials"])

    event.tags = _encode_all_tags(
        event_type=event_type,
        season=season,
        episode=episode,
        display_tags=display_tags,
    )
    # The saved state must be English, so a legacy row with Cyrillic in a field
    # is editable once that field is fixed in the same request.
    existing_config = _get_config(event)
    sponsor_name = (
        str(data["sponsor_name"]).strip()
        if data.get("sponsor_name") is not None
        else (existing_config.sponsor_name if existing_config is not None else "")
    )
    _reject_cyrillic(
        {
            "title": event.title,
            "slug": event.slug,
            "description": event.description,
            "location": event.location,
            "materials": [
                str(item.get("label") or "")
                for item in (event.materials or [])
                if isinstance(item, dict)
            ],
            "sponsor_name": sponsor_name,
        }
    )
    # The rule create_event applies, held on every edit too: no save leaves
    # an event without a description (the database refuses it as well).
    if not (event.description or "").strip():
        raise EventAdminError(
            "description is required: every event needs a description.",
            code="event_description_required",
        )
    if schedule_changed:
        event.ics_sequence += 1
    if picture is not None:
        _store_event_picture(event, picture)
    # An edit that changes no column writes no row (and bumps no cache).
    changed_event = _field_values(event)
    changed_columns = tuple(
        name for name, value in changed_event.items() if value != stored_event.get(name)
    )
    if changed_columns:
        # Only the changed columns: a full save would also re-ensure the
        # series room on every edit (``event_qna.series_rooms``).
        event.save(update_fields=(*changed_columns, "updated_at"))

    if "speakers" in data and data["speakers"] is not None:
        _sync_event_speakers(event, [str(item) for item in data["speakers"]])
        _forget_loaded_relations(event, "speakers")
    if "sponsors" in data and data["sponsors"] is not None:
        _apply_sponsors(event, data["sponsors"])
        _forget_loaded_relations(event, "sponsors")
    config = _operator_config(event)
    stored_config = _field_values(config)
    if "reminder_intervals" in data:
        enabled, intervals = _normalize_reminder_intervals(data["reminder_intervals"])
        config.reminders_enabled = enabled
        config.reminder_intervals = intervals
    if "sponsor_sharing_enabled" in data and data["sponsor_sharing_enabled"] is not None:
        config.sponsor_sharing_enabled = bool(data["sponsor_sharing_enabled"])
    if "collect_company" in data and data["collect_company"] is not None:
        config.collect_company = bool(data["collect_company"])
    if "sponsor_name" in data and data["sponsor_name"] is not None:
        config.sponsor_name = str(data["sponsor_name"]).strip()
    if _field_values(config) != stored_config:
        config.save()
    _apply_registration_rule(event, data)
    if "cohort" in data or data.get("cohort_qna_host") is not None:
        _apply_cohort(event, data)
        _forget_loaded_relations(event, "cohort")

    if data.get("publish") is True and event.status == "draft":
        event = _publish(event)
        _maybe_enable_livestream_auto_default(event)
    else:
        # An edit may not strip the type or the last speaker from any event,
        # draft or published; the transaction rolls the whole edit back.  The
        # speakers are the loaded ones (re-read when this edit replaced them).
        gaps = [] if decode_event_tags(event.tags)[0] else [publication.TYPE]
        if not _speaker_links(event):
            gaps.append(publication.SPEAKERS)
        if gaps:
            raise EventAdminError(
                EventNotPublishable(tuple(gaps)).messages[0], code="event_not_publishable"
            )

    _consume_staged_picture(data.get("picture"))
    _audit_event_write(action="events.admin.updated", event=event, before=before, context=context)
    return {"event": serialize_admin_event(event, include_registrations=True)}


@transaction.atomic
def publish_prepared_stream(
    event_id: uuid.UUID, stream_url: str, *, expected_sequence: int, context: ServiceContext
) -> Event:
    """Publish the prepared watch link and update attendees' calendar entries."""
    event, canonical = _stream_target(event_id, stream_url)
    before = _save_stream_location(event, canonical, expected_sequence)
    if before is not None:
        _audit_event_write(
            action="events.admin.stream_prepared", event=event, before=before, context=context
        )
    return event


def lock_event_for_launch(event_id: uuid.UUID) -> Event:
    """Lock the exact occurrence inside the surrounding launch transaction."""
    return _resolve_event(event_id, queryset=Event.objects.select_for_update())


def _stream_target(event_id: uuid.UUID, stream_url: str) -> tuple[Event, str]:
    from events.launch_mail import launch_available
    from events.stream_location import youtube_stream_url

    canonical = youtube_stream_url(stream_url)
    if not canonical:
        raise EventAdminError("Enter an HTTPS YouTube watch, live, or youtu.be URL.")
    event = lock_event_for_launch(event_id)
    if not launch_available(event):
        raise EventAdminError("Only scheduled or live online events can be launched.", status=409)
    return event, canonical


def _save_stream_location(
    event: Event, canonical: str, expected_sequence: int
) -> dict[str, Any] | None:
    from event_registrants.registrant_mail import queue_stream_calendar_update

    if event.location == canonical and event.platform == "custom":
        return None
    if event.ics_sequence != expected_sequence:
        raise EventAdminError(
            "The event changed. Check its current link before trying again.", status=409
        )
    before = _audit_snapshot(event)
    event.location = canonical
    event.platform = "custom"
    event.ics_sequence += 1
    event.save(update_fields=("location", "platform", "ics_sequence", "updated_at"))
    queue_stream_calendar_update(event)
    return before


@transaction.atomic
def launch_event(
    event_id: uuid.UUID,
    stream_url: str,
    *,
    expected_sequence: int,
    context: ServiceContext,
) -> LaunchResult:
    """Save this occurrence's join location and enqueue its launch mail together."""
    from events.launch_mail import queue_launch_mail

    event, canonical = _stream_target(event_id, stream_url)
    if event.event_series_id is not None:
        from event_qna.series_rooms import ensure_series_room

        ensure_series_room(event.event_series_id)
    else:
        from event_qna.models import EventQnaSession
        from event_qna.services import ensure_event_qna

        if not EventQnaSession.objects.filter(event=event).exists():
            ensure_event_qna(event_id)
    before = _save_stream_location(event, canonical, expected_sequence)
    result = queue_launch_mail(event)
    if before is not None or not result.repeat:
        _audit_event_write(
            action="events.admin.launched",
            event=event,
            before=before if before is not None else _audit_snapshot(event),
            context=context,
        )
    return result


def _field_values(instance: Any) -> dict[str, Any]:
    """Every stored column of ``instance``, to tell whether an edit changed any."""

    return {
        field.attname: getattr(instance, field.attname)
        for field in instance._meta.concrete_fields
        if field.attname != "updated_at"
    }


def _forget_loaded_relations(event: Event, relation: str) -> None:
    """Drop what :func:`admin_event_queryset` loaded for a relation this edit rewrote."""

    if relation == "speakers":
        event.__dict__.pop(_SPEAKER_LINKS_ATTR, None)
        getattr(event, "_prefetched_objects_cache", {}).pop("event_host_links", None)
    elif relation == "sponsors":
        getattr(event, "_prefetched_objects_cache", {}).pop("event_sponsors", None)
    elif relation == "cohort":
        event._state.fields_cache.pop("cohort_link", None)
        event._state.fields_cache.pop("qna_session", None)


def _unpublish_event(
    event: Event, data: Mapping[str, Any], *, context: ServiceContext | None
) -> dict[str, Any]:
    """Take a published event off the public site: ``publish: false`` archives it.

    Works on a past event and on one that is missing its description, type or
    speakers (legacy rows): an archived event is exempt from the completeness
    rule, so the takedown never needs them first.  Nothing is mailed --
    unlike :func:`cancel_event_action`, registrants are not notified.
    """

    extra = sorted(set(data) - {"publish", "event_id"})
    if extra:
        raise EventAdminError(
            "publish=false unpublishes the event and cannot be combined with other "
            f"edits (got: {', '.join(extra)}).",
            code="unpublish_exclusive",
        )
    before = _audit_snapshot(event)
    event.status = ARCHIVED
    event.save(update_fields=("status", "updated_at"))
    # Dropping the QnA poll snapshot keeps an archived event from serving a
    # warm public 200/304 that still vouches the old published/access fields
    # until its short TTL lapses. The Event post_save hook in
    # event_qna.series_rooms covers this too; this is explicit and works even
    # when signals are muted. Best-effort and fail-open.
    try:
        from django.core.cache import cache as _django_cache

        if event.public_id is not None:
            _django_cache.delete(f"qna:poll-state:v1:{event.public_id}")
    except Exception:
        pass
    _audit_event_write(action="events.admin.updated", event=event, before=before, context=context)
    return {"event": serialize_admin_event(event, include_registrations=True)}


@transaction.atomic
def publish_event_action(
    payload: Mapping[str, Any] | None = None,
    *,
    event_id: uuid.UUID | str | int | None = None,
    context: ServiceContext | None = None,
) -> dict[str, Any]:
    del context
    target = event_id if event_id is not None else (payload or {}).get("event_id")
    if target is None:
        raise EventAdminError("event_id is required.")
    event = _resolve_event(target)
    try:
        event = _publish(event)
    except DjangoValidationError as exc:
        raise EventAdminError("; ".join(exc.messages)) from exc
    _maybe_enable_livestream_auto_default(event)
    return {"event": serialize_admin_event(event, include_registrations=True)}


@transaction.atomic
def cancel_event_action(
    payload: Mapping[str, Any] | None = None,
    *,
    event_id: uuid.UUID | str | int | None = None,
    context: ServiceContext | None = None,
) -> dict[str, Any]:
    del context
    data = dict(payload or {})
    target = event_id if event_id is not None else data.get("event_id")
    if target is None:
        raise EventAdminError("event_id is required.")
    event = _resolve_event(target)
    reason = str(data.get("reason") or "").strip()
    if derived_status(event) == PAST:
        # The package refuses only a stored ``completed``; a past event is past
        # whatever its stored status, and cancelling it would mail registrants.
        raise EventAdminError("A past event cannot be cancelled.")
    try:
        event = cancel_event(event, reason=reason)
    except DjangoValidationError as exc:
        raise EventAdminError("; ".join(exc.messages)) from exc
    return {"event": serialize_admin_event(event, include_registrations=True)}


@transaction.atomic
def complete_event_action(
    payload: Mapping[str, Any] | None = None,
    *,
    event_id: uuid.UUID | str | int | None = None,
    context: ServiceContext | None = None,
) -> dict[str, Any]:
    del context
    data = dict(payload or {})
    target = event_id if event_id is not None else data.get("event_id")
    if target is None:
        raise EventAdminError("event_id is required.")
    event = _resolve_event(target)
    # Completion is derived from the schedule, never stored: this action only
    # confirms the event is over and attaches its recording.
    state = derived_status(event)
    if state in {CANCELLED, ARCHIVED}:
        raise EventAdminError(f"Cannot complete an event in status '{state}'.")
    if state == DRAFT:
        raise EventAdminError("Publish the event before completing it.")
    if state != PAST:
        raise EventAdminError("The event has not ended yet; it becomes past when it ends.")
    recording_url = str(data.get("recording_url") or "").strip()
    if recording_url:
        event.recording_url = recording_url
        event.save(update_fields=("recording_url", "updated_at"))
    return {"event": serialize_admin_event(event, include_registrations=True)}


MAX_BANNER_CHUNKS = 2000
BANNER_UPLOAD_TTL = timedelta(hours=1)


def _validated_picture(raw_bytes: bytes, content_type: str) -> EventPicture:
    try:
        return EventPicture.from_bytes(raw_bytes, content_type)
    except EventPictureRequired as exc:
        raise EventAdminError(
            "The picture upload is empty: send a PNG, JPEG or WebP image.",
            code=PICTURE_REQUIRED,
        ) from exc
    except EventPictureInvalid as exc:
        raise EventAdminError(str(exc), code=exc.code) from exc


def _save_event_banner_bytes(event: Event, raw_bytes: bytes, content_type: str) -> dict[str, Any]:
    """Upload or replace the event's optional banner."""

    picture = _validated_picture(raw_bytes, content_type)
    # The database refuses to commit an event missing a type, speaker or
    # description; say so up front rather than failing the commit with an
    # opaque database_integrity_error.
    gaps = list(completeness_gaps(event))
    if gaps and event.status != ARCHIVED:
        raise EventAdminError(
            "This event cannot be saved with a picture yet: it is missing "
            f"{', '.join(gaps)}. Send them with the picture in one edit "
            "(dtc events update --picture FILE ...), or unpublish it "
            "(dtc events update --no-publish).",
            status=409,
            code="event_incomplete",
        )
    _store_event_picture(event, picture)
    event.save(update_fields=("updated_at",))
    return {
        "event": serialize_admin_event(event),
        "size_bytes": len(picture.data),
        "complete": True,
    }


def _store_event_picture(event: Event, picture: EventPicture) -> EventOperatorConfig:
    """Write ``picture`` to the media store; the caller saves the event after."""

    from events.pictures import store_event_banner_object

    object_key, sha256_hex, size_bytes = store_event_banner_object(event, picture)
    config = _get_config(event)
    if config is None:
        # An event written without an operator config row: this write adds one.
        config = EventOperatorConfig(event=event)
    config.banner_object_key = object_key
    config.banner_sha256 = sha256_hex
    config.banner_size_bytes = size_bytes
    config.banner_content_type = picture.content_type
    config.banner_updated_at = timezone.now()
    if config.pk is None:
        config.save()
    else:
        config.save(
            update_fields=(
                "banner_object_key",
                "banner_sha256",
                "banner_size_bytes",
                "banner_content_type",
                "banner_updated_at",
                "updated_at",
            )
        )
    return config


def _chunks_for(event: Event | None, upload_id: uuid.UUID) -> Any:
    """The chunks of one upload: bound to ``event``, or staged before creation."""

    if event is None:
        return EventBannerUploadChunk.objects.filter(event__isnull=True, upload_id=upload_id)
    return EventBannerUploadChunk.objects.filter(event=event, upload_id=upload_id)


def _receive_banner_chunk(
    event: Event | None,
    data: Mapping[str, Any],
    *,
    content_type: str,
) -> tuple[uuid.UUID, int, list[EventBannerUploadChunk]]:
    """Store one chunk; return the upload id, the chunk count and the chunks so far.

    ``event`` is ``None`` for a picture staged before the event exists
    (:func:`stage_event_picture_chunk`).
    """

    raw_upload_id = data.get("upload_id")
    try:
        upload_id = uuid.UUID(str(raw_upload_id))
    except (TypeError, ValueError) as exc:
        raise EventAdminError("upload_id must be a valid UUID.") from exc

    raw_index = data.get("chunk_index")
    raw_count = data.get("chunk_count")
    if (
        isinstance(raw_index, bool)
        or isinstance(raw_count, bool)
        or not isinstance(raw_index, int)
        or not isinstance(raw_count, int)
    ):
        raise EventAdminError("chunk_index and chunk_count must be integers.")
    if raw_count < 1 or raw_count > MAX_BANNER_CHUNKS:
        raise EventAdminError(f"chunk_count must be between 1 and {MAX_BANNER_CHUNKS}.")
    if raw_index < 0 or raw_index >= raw_count:
        raise EventAdminError("chunk_index must be between 0 and chunk_count - 1.")

    if data.get("_is_continuation_chunk"):
        if raw_index == 0:
            raise EventAdminError(
                "Continuation banner chunk header is not allowed on chunk_index 0."
            )
        if not _chunks_for(event, upload_id).filter(chunk_index=0).exists():
            raise EventAdminError(
                "Banner upload session was not initialized with chunk 0.",
                status=400,
                code="banner_upload_not_initialized",
            )

    encoded = data.get("chunk_base64")
    if not isinstance(encoded, str) or not encoded.strip():
        raise EventAdminError("chunk_base64 is required for chunked banner uploads.")
    try:
        chunk_bytes = base64.b64decode(encoded.strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise EventAdminError("Invalid base64 chunk payload.") from exc
    if not chunk_bytes or len(chunk_bytes) > MAX_BANNER_BYTES:
        raise EventAdminError(f"Banner chunk must be between 1 byte and {MAX_BANNER_BYTES} bytes.")

    cutoff = timezone.now() - BANNER_UPLOAD_TTL
    if event is None:
        EventBannerUploadChunk.objects.filter(event__isnull=True, created_at__lt=cutoff).delete()
    else:
        EventBannerUploadChunk.objects.filter(event=event, created_at__lt=cutoff).delete()

    existing = EventBannerUploadChunk.objects.filter(upload_id=upload_id).first()
    if existing is not None and existing.event_id != (event.pk if event is not None else None):
        raise EventAdminError("upload_id belongs to another upload; use a fresh one.")

    EventBannerUploadChunk.objects.update_or_create(
        upload_id=upload_id,
        chunk_index=raw_index,
        defaults={
            "event": event,
            "chunk_count": raw_count,
            "content_type": content_type,
            "data": chunk_bytes,
        },
    )

    chunks = list(_chunks_for(event, upload_id).order_by("chunk_index"))
    total_bytes = sum(len(bytes(item.data)) for item in chunks)
    if total_bytes > MAX_BANNER_BYTES:
        _chunks_for(event, upload_id).delete()
        raise EventAdminError(f"Banner image must be between 1 byte and {MAX_BANNER_BYTES} bytes.")
    return upload_id, raw_count, chunks


def _assembled(chunks: list[EventBannerUploadChunk], chunk_count: int) -> bytes:
    actual_indices = [item.chunk_index for item in chunks]
    if actual_indices != list(range(chunk_count)):
        raise EventAdminError("Banner upload chunks are inconsistent; restart the upload.")
    return b"".join(bytes(item.data) for item in chunks)


def _upload_event_banner_chunk(
    event: Event,
    data: dict[str, Any],
    *,
    content_type: str,
) -> dict[str, Any]:
    upload_id, chunk_count, chunks = _receive_banner_chunk(event, data, content_type=content_type)
    if len(chunks) < chunk_count:
        return {
            "upload_id": str(upload_id),
            "chunk_index": data.get("chunk_index"),
            "received_chunks": len(chunks),
            "chunk_count": chunk_count,
            "complete": False,
        }
    combined = _assembled(chunks, chunk_count)
    _chunks_for(event, upload_id).delete()
    return _save_event_banner_bytes(event, combined, content_type)


def _content_type_or_error(raw: Any) -> str:
    content_type = str(raw or "image/png").strip().lower()
    if content_type not in ALLOWED_BANNER_TYPES:
        allowed = ", ".join(ALLOWED_BANNER_TYPES)
        raise EventAdminError(
            f"Unsupported banner content_type '{content_type}'. Allowed: {allowed}."
        )
    return content_type


@transaction.atomic
def stage_event_picture_chunk(
    chunk: Mapping[str, Any], *, is_continuation: bool = False
) -> dict[str, Any]:
    """Stage one chunk of a picture for an event that is about to be created.

    The edge WAF caps a JSON request body at 8 KB, so ``dtc events create``
    sends the picture in chunks first and then the create call names the
    staged ``upload_id`` (``"picture": {"upload_id": ...}``).  Staged chunks
    belong to no event and expire after :data:`BANNER_UPLOAD_TTL`.
    """

    if not isinstance(chunk, Mapping):
        raise EventAdminError("picture_chunk must be an object.")
    data = dict(chunk)
    if is_continuation:
        data["_is_continuation_chunk"] = True
    content_type = _content_type_or_error(data.get("content_type"))
    upload_id, chunk_count, chunks = _receive_banner_chunk(None, data, content_type=content_type)
    return {
        "picture_upload": {
            "upload_id": str(upload_id),
            "received_chunks": len(chunks),
            "chunk_count": chunk_count,
            "complete": len(chunks) == chunk_count,
        }
    }


def _picture_from_payload(raw: Any) -> EventPicture:
    """A create or update picture: ``{"image_base64", "content_type"}`` or ``{"upload_id"}``.

    The picture is optional; a caller that sends the ``picture`` key must send
    an image in it.
    """

    if not isinstance(raw, Mapping) or not raw:
        raise EventAdminError(
            "picture, when sent, must be "
            '{"image_base64": ..., "content_type": ...} or the upload_id '
            "of a picture staged in chunks. Omit it to create the event without "
            "an uploaded banner (its picture is drawn from its type, speakers and date).",
            code=PICTURE_REQUIRED,
        )
    if raw.get("upload_id") is not None:
        try:
            upload_id = uuid.UUID(str(raw["upload_id"]))
        except (TypeError, ValueError) as exc:
            raise EventAdminError("picture.upload_id must be a valid UUID.") from exc
        chunks = list(_chunks_for(None, upload_id).order_by("chunk_index"))
        if not chunks:
            raise EventAdminError(
                "No staged picture has that upload_id (it may have expired); upload it again.",
                code=PICTURE_REQUIRED,
            )
        combined = _assembled(chunks, chunks[0].chunk_count)
        return _validated_picture(combined, chunks[0].content_type)
    encoded = raw.get("image_base64")
    if not isinstance(encoded, str) or not encoded.strip():
        raise EventAdminError(
            "picture.image_base64 or picture.upload_id is required.", code=PICTURE_REQUIRED
        )
    try:
        raw_bytes = base64.b64decode(encoded.strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise EventAdminError("Invalid base64 picture payload.") from exc
    content_type = str(raw.get("content_type") or "").strip().lower()
    if content_type:
        content_type = _content_type_or_error(content_type)
    return _validated_picture(raw_bytes, content_type)


def _consume_staged_picture(raw: Any) -> None:
    if isinstance(raw, Mapping) and raw.get("upload_id") is not None:
        _chunks_for(None, uuid.UUID(str(raw["upload_id"]))).delete()


def _operator_config(event: Event) -> EventOperatorConfig:
    """The event's operator config row, created with defaults when it is missing.

    An uploaded banner is optional, so a row without one -- or no row at all --
    does not block any edit.
    """

    config = _get_config(event)
    if config is None:
        config, _created = EventOperatorConfig.objects.get_or_create(event=event)
    return config


_REGISTRATION_RULE_FIELDS = (
    "registration_rule",
    "referral_campaign",
    "referral_cohort",
    "referral_threshold",
)


def _registration_rule_payload(config: EventOperatorConfig | None) -> dict[str, Any]:
    if config is None or config.registration_rule == RegistrationRule.OPEN:
        return {"registration_rule": RegistrationRule.OPEN.value}
    campaign = config.referral_campaign
    cohort = config.referral_cohort
    return {
        "registration_rule": config.registration_rule,
        "referral_campaign": campaign.slug if campaign is not None else "",
        "referral_cohort": cohort.slug if cohort is not None else "",
        "referral_threshold": config.referral_threshold,
    }


def _apply_registration_rule(event: Event, data: Mapping[str, Any]) -> None:
    """Set who may register: ``open``, or ``course_referrals`` with a campaign and threshold.

    ``registration_rule="course_referrals"`` needs ``referral_campaign`` (a
    registration campaign slug) and a positive ``referral_threshold``, sent
    together or already stored.  ``referral_cohort`` (a cohort slug) names the
    edition whose registrations count; it defaults to the edition the campaign
    promotes when the rule is set, and is stored so the rule never drifts to a
    later edition.  ``"open"`` clears all three.  The rule itself lives in
    ``events.registration_rules``; this only validates and stores it.
    """

    if not any(field in data for field in _REGISTRATION_RULE_FIELDS):
        return
    from courses.models import Cohort, RegistrationCampaign

    config = _operator_config(event)
    rule = str(data.get("registration_rule") or config.registration_rule).strip()
    if rule not in RegistrationRule.values:
        raise EventAdminError(
            f"registration_rule must be one of: {', '.join(RegistrationRule.values)}.",
            code="invalid_registration_rule",
        )
    if rule == RegistrationRule.OPEN:
        config.registration_rule = RegistrationRule.OPEN
        config.referral_campaign = None
        config.referral_cohort = None
        config.referral_threshold = None
        config.save(update_fields=[*_REGISTRATION_RULE_FIELDS, "updated_at"])
        return
    campaign = config.referral_campaign
    if data.get("referral_campaign") is not None:
        slug = str(data["referral_campaign"]).strip()
        campaign = RegistrationCampaign.objects.filter(slug=slug).first()
        if campaign is None:
            raise EventAdminError(
                f"Unknown registration campaign {slug!r}.", code="unknown_referral_campaign"
            )
    cohort = config.referral_cohort
    if data.get("referral_cohort") is not None:
        cohort_slug = str(data["referral_cohort"]).strip()
        cohort = Cohort.objects.filter(slug=cohort_slug).first()
        if cohort is None:
            raise EventAdminError(
                f"Unknown cohort {cohort_slug!r}.", code="unknown_referral_cohort"
            )
    elif campaign is not None and (cohort is None or data.get("referral_campaign") is not None):
        cohort = campaign.current_course
    threshold = config.referral_threshold
    if data.get("referral_threshold") is not None:
        try:
            threshold = int(data["referral_threshold"])
        except (TypeError, ValueError):
            threshold = 0
    if campaign is None:
        raise EventAdminError(
            "course_referrals needs referral_campaign (a registration campaign slug).",
            code="referral_campaign_required",
        )
    if cohort is None:
        raise EventAdminError(
            "course_referrals needs referral_cohort (a cohort slug): the campaign "
            "promotes no edition to default to.",
            code="referral_cohort_required",
        )
    if not threshold or threshold < 1:
        raise EventAdminError(
            "course_referrals needs a positive referral_threshold.",
            code="referral_threshold_required",
        )
    config.registration_rule = rule
    config.referral_campaign = campaign
    config.referral_cohort = cohort
    config.referral_threshold = threshold
    config.save(update_fields=[*_REGISTRATION_RULE_FIELDS, "updated_at"])


@transaction.atomic
def upload_event_banner(
    payload: Mapping[str, Any],
    *,
    event_id: uuid.UUID | str | int | None = None,
    context: ServiceContext | None = None,
) -> dict[str, Any]:
    del context
    data = dict(payload or {})
    target = event_id if event_id is not None else data.get("event_id")
    if target is None:
        raise EventAdminError("event_id is required.")
    event = _resolve_event(target)
    content_type = _content_type_or_error(data.get("content_type"))
    if data.get("upload_id") is not None:
        return _upload_event_banner_chunk(event, data, content_type=content_type)
    if data.get("_is_continuation_chunk"):
        raise EventAdminError("upload_id is required when using chunked banner upload.")

    encoded = data.get("image_base64")
    if not isinstance(encoded, str) or not encoded.strip():
        raise EventAdminError(
            "image_base64 is required: send the banner image to upload.",
            code=PICTURE_REQUIRED,
        )
    try:
        raw_bytes = base64.b64decode(encoded.strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise EventAdminError("Invalid base64 image payload.") from exc
    return _save_event_banner_bytes(event, raw_bytes, content_type)


def export_event_registrants(
    payload: Mapping[str, Any] | None = None,
    *,
    event_id: uuid.UUID | str | int | None = None,
    context: ServiceContext | None = None,
) -> dict[str, Any]:
    del context
    params = dict(payload or {})
    target = event_id if event_id is not None else params.get("event_id")
    if target is None:
        raise EventAdminError("event_id is required.")
    event = _resolve_event(target)
    newsletter_only = str(params.get("newsletter_only") or "").lower() in {"1", "true", "yes"}
    sponsor_only = str(params.get("sponsor_consented_only") or "").lower() in {"1", "true", "yes"}

    qs = (
        EventRegistration.objects.filter(event=event)
        .select_related("meta")
        .order_by("created_at", "id")
    )
    if newsletter_only:
        qs = qs.filter(newsletter_consent=True)

    rows: list[dict[str, Any]] = []
    for reg in qs:
        try:
            meta = reg.meta
        except EventRegistrationMeta.DoesNotExist:
            meta = None
        sponsor_consent = meta.sponsor_sharing_consent if meta is not None else None
        if sponsor_only and sponsor_consent is not True:
            continue
        rows.append(
            {
                "id": str(reg.pk),
                "email": reg.normalized_email,
                "display_name": reg.display_name,
                "status": reg.status,
                "newsletter_consent": reg.newsletter_consent,
                "company": meta.company if meta is not None else "",
                "sponsor_sharing_consent": sponsor_consent,
                "created_at": _iso(reg.created_at),
                "verified_at": _iso(reg.verified_at),
                "attended_at": _iso(reg.attended_at),
            }
        )
    return {
        "event_id": str(event.content_id) if event.content_id else "",
        "public_id": event.public_id,
        "title": event.title,
        "total_count": len(rows),
        "items": rows,
    }


@transaction.atomic
def import_event_attendance(
    payload: Mapping[str, Any],
    *,
    event_id: uuid.UUID | str | int | None = None,
    context: ServiceContext | None = None,
) -> dict[str, Any]:
    del context
    data = dict(payload or {})
    target = event_id if event_id is not None else data.get("event_id")
    if target is None:
        raise EventAdminError("event_id is required.")
    event = _resolve_event(target)
    raw_emails = data.get("emails")
    if not isinstance(raw_emails, list) or not raw_emails:
        raise EventAdminError("emails must be a non-empty list of email addresses.")
    target_status = str(data.get("status") or EventRegistration.Status.ATTENDED).strip()
    if target_status not in {
        EventRegistration.Status.ATTENDED,
        EventRegistration.Status.NO_SHOW,
    }:
        raise EventAdminError("status must be 'attended' or 'no_show'.")

    normalized = sorted({str(email).strip().lower() for email in raw_emails if str(email).strip()})
    now = timezone.now()
    matched = EventRegistration.objects.filter(event=event, normalized_email__in=normalized)
    matched_emails = set(matched.values_list("normalized_email", flat=True))
    update_fields: dict[str, Any] = {"status": target_status, "updated_at": now}
    if target_status == EventRegistration.Status.ATTENDED:
        update_fields["attended_at"] = now
    updated_count = matched.update(**update_fields)
    unknown = [email for email in normalized if email not in matched_emails]
    return {
        "event_id": str(event.content_id) if event.content_id else "",
        "status": target_status,
        "submitted": len(normalized),
        "updated": updated_count,
        "unknown_count": len(unknown),
    }


# A cutoff names one instant only as a calendar date and a time with a numeric
# UTC offset or ``Z`` (RFC 3339).  A wall-clock time without an offset, a bare
# date or a zone name could each mean more than one instant, and ``-00:00``
# says the offset is unknown, so none of them is accepted.
_AWARE_INSTANT = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?(Z|[+-]\d{2}:\d{2})"
)
REGISTERED_BEFORE_REQUIRED = (
    "registered_before must be an ISO 8601 datetime with an explicit UTC offset, such as "
    "2026-12-10T14:32:05Z or 2026-12-10T15:32:05+01:00; a time without an offset is ambiguous. "
    "Omit it to message the whole audience."
)


def _registered_before(data: Mapping[str, Any]) -> datetime | None:
    """``registered_before`` as an aware instant in UTC; absent leaves the audience whole.

    The cutoff is exclusive: a registration created exactly at it is not
    ``before`` it.  A key that is present but empty is a mistake, not the
    default, so it is refused instead of widening the audience.
    """
    if "registered_before" not in data:
        return None
    raw = data["registered_before"]
    text = raw.strip() if isinstance(raw, str) else ""
    if _AWARE_INSTANT.fullmatch(text) is None or text.endswith("-00:00"):
        raise EventAdminError(REGISTERED_BEFORE_REQUIRED)
    try:
        cutoff = datetime.fromisoformat(text)
    except ValueError as exc:
        raise EventAdminError(REGISTERED_BEFORE_REQUIRED) from exc
    return cutoff.astimezone(UTC)


def message_event_registrants(
    payload: Mapping[str, Any],
    *,
    event_id: uuid.UUID | str | int | None = None,
    context: ServiceContext | None = None,
) -> dict[str, Any]:
    data = dict(payload or {})
    target = event_id if event_id is not None else data.get("event_id")
    if target is None:
        raise EventAdminError("event_id is required.")
    event = _resolve_event(target)
    subject = str(data.get("subject") or "").strip()
    body = str(data.get("body") or "").strip()
    if not subject or not body:
        raise EventAdminError("subject and body are required.")
    _reject_cyrillic({"message subject": subject, "message body": body})
    audience = str(data.get("audience") or "confirmed").strip()
    if audience == "confirmed":
        statuses = [EventRegistration.Status.CONFIRMED, EventRegistration.Status.ATTENDED]
    elif audience == "attended":
        statuses = [EventRegistration.Status.ATTENDED]
    elif audience == "all_active":
        # Verified seats only, as in Studio's announcement audiences
        # (``studio.announcement_adapter``): a pending-verification address
        # never proved it belongs to the registrant, so no staff message
        # reaches it.  A no-show was confirmed before the event.
        statuses = [
            EventRegistration.Status.CONFIRMED,
            EventRegistration.Status.ATTENDED,
            EventRegistration.Status.NO_SHOW,
        ]
    else:
        raise EventAdminError("audience must be confirmed, attended, or all_active.")

    dry_run = bool(data.get("dry_run", False))
    registered_before = _registered_before(data)
    from community_base.mail.announcements import AnnouncementError, validate_announcement_fields

    try:
        subject, body = validate_announcement_fields(subject=subject, body=body)
    except AnnouncementError as exc:
        raise EventAdminError(str(exc)) from exc
    # The preview and the send read the same selection: the audience's current
    # statuses, narrowed to registrations created before the cutoff.
    registrations = EventRegistration.objects.filter(event=event, status__in=statuses)
    if registered_before is not None:
        registrations = registrations.filter(created_at__lt=registered_before)
    result: dict[str, Any] = {
        "event_id": str(event.content_id) if event.content_id else "",
        "dry_run": dry_run,
        "audience": audience,
        "registered_before": registered_before.isoformat() if registered_before else None,
        "recipient_count": registrations.count(),
        "queued": 0,
        "announcement_id": None,
    }
    if dry_run or not result["recipient_count"]:
        return result
    announcement = _queue_registrant_message(
        event,
        registrations,
        subject=subject,
        body=body,
        audience=audience,
        context=context,
    )
    result["recipient_count"] = announcement.recipient_count
    result["queued"] = announcement.recipient_count - announcement.suppressed_count
    result["announcement_id"] = str(announcement.pk)
    record_audit_event(
        action="events.admin.messaged",
        target_type=EVENT_AUDIT_TARGET_TYPE,
        target_id=event.content_id,
        target_label=event.slug,
        outcome=AuditEvent.Outcome.SUCCEEDED,
        context=AuditWriteContext.for_actor_ref(context or ServiceContext.from_current()),
        metadata={
            "public_id": event.public_id,
            "announcement_id": str(announcement.pk),
            "audience": audience,
            "registered_before": result["registered_before"],
            "recipient_count": announcement.recipient_count,
            "queued": result["queued"],
        },
    )
    return result


class _SelectedAudience:
    """Hands the announcement queue the registrants this action already selected."""

    def __init__(self, resolved: Any) -> None:
        self._resolved = resolved

    def resolve_audience(self, scope_type: str, scope_id: str, audience_mode: str | None = None):
        del scope_type, scope_id, audience_mode
        return self._resolved


def _queue_registrant_message(
    event: Event,
    registrations: QuerySet[EventRegistration],
    *,
    subject: str,
    body: str,
    audience: str,
    context: ServiceContext | None,
):
    """Queue the message as a service announcement: the site's durable operator mail.

    One ``ServiceAnnouncement`` row with a frozen recipient list and one
    ``EmailDelivery`` per address, submitted to Relay as one batch by the
    ``cb_mail.send_service_announcement`` job.  Studio's announcement list shows
    its progress and a batch that never reaches Relay is a dead job in the
    dead-work report.  Until 24 Dec 2026 this action called
    ``django.core.mail.send_mail``, which production routes to the console
    backend: the operator read "sent N" and nobody was mailed.
    """

    from community_base.mail.announcements import (
        AnnouncementError,
        AnnouncementRecipient,
        ResolvedAudience,
        queue_service_announcement,
        save_announcement_draft,
    )
    from django.contrib.auth import get_user_model

    from event_registrants.sender import mail_sender_kwargs

    scope_id = str(event.content_id or event.pk)
    selected = ResolvedAudience(
        scope_type="event",
        scope_id=scope_id,
        scope_label=event.title,
        audience_mode=audience,
        audience_label=audience,
        options=(),
        recipients=tuple(
            AnnouncementRecipient(
                email=registration.normalized_email,
                user=registration.user,
                context={"event_title": event.title},
            )
            for registration in registrations.select_related("user").order_by("normalized_email")
        ),
        mail_purpose="service_announcement",
        mail_category="events",
        sender_id=mail_sender_kwargs(event).get("sender", ""),
    )
    actor_id = AuditWriteContext.for_actor_ref(context or ServiceContext.from_current()).actor_id
    author = get_user_model().objects.filter(pk=actor_id).first() if actor_id else None
    try:
        with transaction.atomic():
            draft = save_announcement_draft(
                scope_type="event",
                scope_id=scope_id,
                scope_label=event.title,
                audience_mode=audience,
                subject=subject,
                body=body,
                author=author,
            )
            announcement, _queued = queue_service_announcement(
                draft.pk, adapter=_SelectedAudience(selected)
            )
    except AnnouncementError as exc:
        raise EventAdminError(str(exc)) from exc
    return announcement


@transaction.atomic
def manage_event_reminders(
    payload: Mapping[str, Any] | None = None,
    *,
    event_id: uuid.UUID | str | int | None = None,
    context: ServiceContext | None = None,
) -> dict[str, Any]:
    del context
    data = dict(payload or {})
    target = event_id if event_id is not None else data.get("event_id")
    if target is None:
        raise EventAdminError("event_id is required.")
    event = _resolve_event(target)
    config = _operator_config(event)
    if "reminder_intervals" in data:
        enabled, intervals = _normalize_reminder_intervals(data["reminder_intervals"])
        config.reminders_enabled = enabled
        config.reminder_intervals = intervals
        config.save(update_fields=("reminders_enabled", "reminder_intervals", "updated_at"))
        event.save(update_fields=("updated_at",))
    reminders_qs = EventReminder.objects.filter(registration__event=event)
    return {
        "event_id": str(event.content_id) if event.content_id else "",
        "reminders_enabled": config.reminders_enabled,
        "reminder_intervals": (
            list(config.reminder_intervals)
            if config.reminder_intervals
            else (list(DEFAULT_REMINDER_INTERVALS) if config.reminders_enabled else [])
        ),
        "counts": {
            "pending": reminders_qs.filter(status=EventReminder.Status.PENDING).count(),
            "sent": reminders_qs.filter(status=EventReminder.Status.SENT).count(),
            "skipped": reminders_qs.filter(status=EventReminder.Status.SKIPPED).count(),
            "failed": reminders_qs.filter(status=EventReminder.Status.FAILED).count(),
        },
    }


def _speaker_detail(host: Host) -> dict[str, Any]:
    return {
        "id": host.pk,
        "short": host.external_ref or host.slug,
        "name": host.name,
        "kind": host.kind,
        "title": host.title,
        "public_path": host_profile_url(host) or "",
    }


def list_speakers(
    payload: Mapping[str, Any] | None = None, *, context: ServiceContext | None = None
) -> dict[str, Any]:
    del context
    search = str((payload or {}).get("search") or "").strip().lower()
    qs = Host.objects.filter(is_active=True).order_by("name", "pk")
    items = []
    for host in qs:
        short = host.external_ref or host.slug
        if search and search not in short.lower() and search not in host.name.lower():
            continue
        items.append(_speaker_detail(host))
    return {"items": items[:200], "total_count": len(items)}


@transaction.atomic
def create_speaker(
    payload: Mapping[str, Any], *, context: ServiceContext | None = None
) -> dict[str, Any]:
    del context
    data = dict(payload or {})
    short = str(data.get("short") or "").strip().lstrip("@")
    name = str(data.get("name") or "").strip()
    if not short or not name:
        raise EventAdminError("short and name are required.")
    _reject_cyrillic(
        {
            "speaker short": short,
            "speaker name": name,
            "speaker title": str(data.get("title") or ""),
            "speaker bio": str(data.get("bio") or ""),
        }
    )
    slug = slugify(short)[:200] or f"speaker-{uuid.uuid4().hex[:8]}"
    host, _created = Host.objects.update_or_create(
        slug=slug,
        defaults={
            "name": name[:200],
            "kind": "speaker",
            "external_ref": short[:255],
            "title": str(data.get("title") or "").strip()[:200],
            "bio": str(data.get("bio") or "").strip(),
            "photo_url": str(data.get("photo_url") or "").strip()[:500],
            "is_active": True,
        },
    )
    return {"speaker": _speaker_detail(host)}


@transaction.atomic
def update_speaker_title(
    payload: Mapping[str, Any], *, short: str, context: ServiceContext | None = None
) -> dict[str, Any]:
    del context
    raw_title = payload.get("title")
    if set(payload) != {"title"} or not isinstance(raw_title, str):
        raise EventAdminError("The request must contain only a text title.")
    title = raw_title.strip()
    if not 1 <= len(title) <= 80 or any(
        char in "<>" or unicodedata.category(char) in {"Cc", "Cs"} for char in raw_title
    ):
        raise EventAdminError("Title must be 1–80 characters of plain text.")
    _reject_cyrillic({"speaker title": title})
    host = _find_speaker(Host.objects.select_for_update(), short)
    if host is None:
        raise EventAdminError("Speaker not found.", status=404, code="speaker_not_found")
    if title != host.title:
        host.title = title
        host.save(update_fields=("title",))
    return {"speaker": _speaker_detail(host)}


@transaction.atomic
def set_course_referral_rule(
    event: Event, *, campaign_slug: str, cohort_slug: str, threshold: int
) -> None:
    """Gate ``event`` on ``threshold`` verified invites to one campaign's exact cohort.

    The staff hook behind a cohort's event reward
    (``courses.models.referral_rewards``): the reward and the event's seat read
    the same rule, so the seat opens exactly when the reward unlocks.
    """

    _apply_registration_rule(
        event,
        {
            "registration_rule": RegistrationRule.COURSE_REFERRALS,
            "referral_campaign": campaign_slug,
            "referral_cohort": cohort_slug,
            "referral_threshold": threshold,
        },
    )
