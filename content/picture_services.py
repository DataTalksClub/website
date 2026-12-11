"""Download the off-site picture of a published podcast episode on demand (admin API).

The site draws an episode in HTML, so this is never needed for display.  It
renders the PNG that only off-site surfaces need -- the cover DataOps posts to
the podcast platforms, and the video poster for YouTube -- with
banner-generator's ``dtc-podcast-episode`` template, from the published
episode's own record (``content.speaker_pictures.episode_spec``): its exact
title, its guests and its season and episode.

A published episode is not a dated live podcast event.  The template has no
date or time slot, so no picture from here can carry a recording day.

Nothing is stored and nothing changes: the same episode and format always
render the same picture, and the stored ``PodcastEpisodePicture`` rows the
public routes serve are left as they are.
"""

from __future__ import annotations

import base64
import hashlib
from typing import Any

from community_base.kernel.services import ServiceContext

from core.audit import AuditWriteContext, record_audit_event
from core.banner_generator import BannerGeneratorError
from core.models import AuditEvent

from . import catalogue
from .speaker_pictures import EPISODE_TEMPLATE, EPISODE_VARIANTS, episode_spec, render

#: The platform a picture is posted to, and the episode canvas that fits it.
#: ``spotify`` is the square cover the podcast platforms take (1400 x 1400,
#: inside Spotify's 1400-3000 px range); ``youtube`` is the 1280 x 720 poster.
DOWNLOAD_FORMATS: dict[str, str] = {"spotify": "spotify", "youtube": "poster"}

EPISODE_AUDIT_TARGET_TYPE = "content.podcast_episode"


class EpisodePictureError(Exception):
    """A refused download; ``status`` and ``code`` are the API error's."""

    def __init__(self, message: str, *, status: int, code: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def download_episode_picture(
    slug: str,
    *,
    platform: object,
    context: ServiceContext | None = None,
) -> dict[str, Any]:
    """Render one published episode picture for download without storing or mutating."""

    name = str(platform).strip().lower() if isinstance(platform, str) else ""
    variant = DOWNLOAD_FORMATS.get(name)
    if variant is None:
        raise EpisodePictureError(
            "format must be spotify or youtube.", status=400, code="unknown_picture_format"
        )
    record = catalogue.podcast(slug)
    if record is None:
        raise EpisodePictureError(
            f"No published episode has slug {slug}.", status=404, code="episode_not_found"
        )
    spec = episode_spec(record)
    try:
        pictures = render(spec, [variant])
    except BannerGeneratorError as exc:
        raise EpisodePictureError(str(exc), status=502, code=exc.code) from exc
    image = pictures[variant]
    canvas = EPISODE_VARIANTS[variant]
    record_audit_event(
        action="podcast.episodes.pictures.downloaded",
        target_type=EPISODE_AUDIT_TARGET_TYPE,
        target_label=slug,
        outcome=AuditEvent.Outcome.SUCCEEDED,
        context=AuditWriteContext.for_actor_ref(context or ServiceContext.from_current()),
        changes={},
        metadata={"format": name, "variant": variant},
    )
    return {
        "slug": slug,
        "title": spec.title,
        "series": spec.series,
        "template": EPISODE_TEMPLATE,
        "format": name,
        "variant": variant,
        "stored": [],
        "pictures": {
            variant: {
                "width": canvas.width,
                "height": canvas.height,
                "content_type": "image/png",
                "size_bytes": len(image),
                "sha256": hashlib.sha256(image).hexdigest(),
                "image_base64": base64.b64encode(image).decode("ascii"),
            }
        },
    }
