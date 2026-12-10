"""Render an event's off-site picture on demand (Studio button and admin API).

The site draws an event in HTML from its record (``public/_event_art.html``),
so this is never needed for display.  It renders the PNG variants that only
off-site surfaces need -- the page's ``og:image``, and the artwork DataOps
posts to Meetup, YouTube and the podcast platforms -- with banner-generator's
``dtc-event-speaker`` template, from the same record the HTML tile reads
(``content.speaker_pictures``).

``store`` (default true) keeps the ``card`` as the event's stored picture, the
one its page names as ``og:image``, through :func:`upload_event_banner`.  The
response carries every rendered variant inline, so a caller such as DataOps
takes the same pictures for the platforms it posts to.
"""

from __future__ import annotations

import base64
import hashlib
import uuid
from collections.abc import Mapping
from typing import Any

from community_base.kernel.services import ServiceContext

from content.event_content import event_groups
from content.speaker_pictures import VARIANTS, event_spec, render
from core.audit import AuditWriteContext, record_audit_event
from core.banner_generator import BannerGeneratorError
from core.models import AuditEvent

from .admin_services import (
    EVENT_AUDIT_TARGET_TYPE,
    EventAdminError,
    _resolve_event,
    upload_event_banner,
)

DOWNLOAD_FORMATS: dict[str, str] = {
    "meetup": "card",
    "youtube": "poster",
}


def published_picture_record(content_id: uuid.UUID) -> dict[str, Any] | None:
    """Find the authoritative public record used by the picture renderer."""

    groups = event_groups()
    for record in (*groups.upcoming, *groups.recent):
        if record.get("identity_id") == str(content_id):
            return record
    return None


def _variants(raw: Any) -> list[str]:
    if raw is None:
        return list(VARIANTS)
    names = raw if isinstance(raw, list) else str(raw).split(",")
    chosen = [str(name).strip() for name in names if str(name).strip()]
    unknown = [name for name in chosen if name not in VARIANTS]
    if unknown or not chosen:
        raise EventAdminError(
            f"variants must be some of {', '.join(VARIANTS)}.", code="unknown_picture_variant"
        )
    return chosen


def generate_event_pictures(
    payload: Mapping[str, Any],
    *,
    event_id: uuid.UUID | str | int | None = None,
    context: ServiceContext | None = None,
) -> dict[str, Any]:
    """Render the event's picture variants now; optionally store the card."""

    data = dict(payload or {})
    target = event_id if event_id is not None else data.get("event_id")
    if target is None:
        raise EventAdminError("event_id is required.")
    event = _resolve_event(target)
    record = published_picture_record(event.content_id)
    if record is None:
        raise EventAdminError(
            "Only a published event has a picture to render; publish it first.",
            status=409,
            code="event_not_published",
        )
    variants = _variants(data.get("variants"))
    store = data.get("store", True) not in (False, "false", "0", "")
    try:
        pictures = render(event_spec(record), variants)
    except BannerGeneratorError as exc:
        raise EventAdminError(str(exc), status=502, code=exc.code) from exc
    stored: list[str] = []
    if store and "card" in pictures:
        upload_event_banner(
            {
                "image_base64": base64.b64encode(pictures["card"]).decode("ascii"),
                "content_type": "image/png",
            },
            event_id=event.content_id,
            context=context,
        )
        stored.append("card")
    return {
        "event_id": str(event.content_id),
        "public_id": event.public_id,
        "template": "dtc-event-speaker",
        "stored": stored,
        "pictures": {
            name: {
                "width": VARIANTS[name].width,
                "height": VARIANTS[name].height,
                "content_type": "image/png",
                "size_bytes": len(image),
                "sha256": hashlib.sha256(image).hexdigest(),
                "image_base64": base64.b64encode(image).decode("ascii"),
            }
            for name, image in pictures.items()
        },
    }


def download_event_picture(
    payload: Mapping[str, Any],
    *,
    event_id: uuid.UUID | str | int | None = None,
    context: ServiceContext | None = None,
) -> dict[str, Any]:
    """Render one published event picture for download without storing or mutating."""

    data = dict(payload or {})
    target = event_id if event_id is not None else data.get("event_id")
    if target is None:
        raise EventAdminError("event_id is required.")
    raw_format = data.get("format")
    platform = str(raw_format).strip().lower() if isinstance(raw_format, str) else ""
    variant = DOWNLOAD_FORMATS.get(platform)
    if variant is None:
        raise EventAdminError(
            "format must be meetup or youtube.",
            status=400,
            code="unknown_picture_format",
        )
    event = _resolve_event(target)
    record = published_picture_record(event.content_id)
    if record is None:
        raise EventAdminError(
            "Only a published event has a picture to render; publish it first.",
            status=409,
            code="event_not_published",
        )
    try:
        pictures = render(event_spec(record), [variant])
    except BannerGeneratorError as exc:
        raise EventAdminError(str(exc), status=502, code=exc.code) from exc
    image = pictures[variant]
    record_audit_event(
        action="events.pictures.downloaded",
        target_type=EVENT_AUDIT_TARGET_TYPE,
        target_id=event.content_id,
        target_label=event.slug,
        outcome=AuditEvent.Outcome.SUCCEEDED,
        context=AuditWriteContext.for_actor_ref(context or ServiceContext.from_current()),
        changes={},
        metadata={
            "public_id": event.public_id,
            "format": platform,
            "variant": variant,
        },
    )
    return {
        "event_id": str(event.content_id),
        "public_id": event.public_id,
        "template": "dtc-event-speaker",
        "format": platform,
        "variant": variant,
        "stored": [],
        "pictures": {
            variant: {
                "width": VARIANTS[variant].width,
                "height": VARIANTS[variant].height,
                "content_type": "image/png",
                "size_bytes": len(image),
                "sha256": hashlib.sha256(image).hexdigest(),
                "image_base64": base64.b64encode(image).decode("ascii"),
            }
        },
    }
