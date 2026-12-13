"""Read and render only the inputs needed by an event-based picture download."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from community_base.events.models import VISIBILITY_HIDDEN, Event, EventHost
from django.conf import settings
from django.core.cache import cache
from django.db.models import QuerySet

from content.catalogue import person_paths_by_slug
from content.event_content import decorate_event_record
from content.speaker_pictures import EpisodeSpec, PictureSpec, render
from core.banner_generator import is_configured

from .identity import decode_event_tags
from .lifecycle import is_published

_RENDER_TTL_SECONDS = 600
_MAX_CACHED_PNG_BYTES = 1024 * 1024


def picture_events() -> QuerySet[Event]:
    """Resolve the requested event on the usual read alias, without its large text fields."""

    return Event.objects.select_related("event_series").only(
        "content_id",
        "public_id",
        "slug",
        "title",
        "status",
        "tags",
        "start_datetime",
        "event_series__is_active",
        "event_series__visibility",
    )


def download_picture_record(event: Event) -> dict[str, Any] | None:
    """The picture fields of the same visible, published event used by the event hub."""

    series = event.event_series
    if not is_published(event) or (
        series is not None and series.is_active and series.visibility == VISIBILITY_HIDDEN
    ):
        return None

    credits = list(
        EventHost.objects.filter(event=event)
        .exclude(role="host")
        .order_by("position", "pk")
        .values_list("host__external_ref", "host__name")
    )
    paths = person_paths_by_slug() if any(key for key, _ in credits) else {}
    event_type, _, _ = decode_event_tags(event.tags)
    return decorate_event_record(
        {
            "title": event.title,
            "type": event_type or "",
            "starts_at": event.start_datetime.isoformat(),
            "links": (),
            "speakers": [
                {"key": key, "name": name, "public_path": paths.get(key, "")}
                for key, name in credits
            ],
        }
    )


def render_download(spec: PictureSpec | EpisodeSpec, variant: str) -> bytes:
    """Reuse a successful PNG for identical renderer inputs, including portrait bytes."""

    if not is_configured():
        return render(spec, [variant])[variant]
    canvas = spec.variants[variant]
    inputs = (
        settings.SOURCE_SHA,
        settings.BANNER_GENERATOR_URL,
        spec.template,
        canvas.width,
        canvas.height,
        canvas.size,
        spec.data(canvas),
    )
    digest = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    key = f"picture-download:v1:{digest}"
    cached = cache.get(key)
    if isinstance(cached, bytes):
        return cached
    image = render(spec, [variant])[variant]
    if len(image) <= _MAX_CACHED_PNG_BYTES:
        cache.set(key, image, timeout=_RENDER_TTL_SECONDS)
    return image
