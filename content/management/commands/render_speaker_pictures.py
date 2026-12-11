"""Render the off-site picture of events or podcast episodes, on demand.

The site draws events and episodes in HTML; this renders the PNG that only
off-site surfaces need (``og:image``, Meetup, YouTube, the podcast platforms)
through banner-generator (``content.speaker_pictures``): a dated event with its
``dtc-event-speaker`` template, an episode with its own date-free
``dtc-podcast-episode`` template:

    manage.py render_speaker_pictures event 470 471 --output-dir .tmp/pictures
    manage.py render_speaker_pictures episode s26e01-the-real-cost-of-a-useful-ai-feature --store
    manage.py render_speaker_pictures event --upcoming --variants card --store
    manage.py render_speaker_pictures episode s26e01-the-real-cost-of-a-useful-ai-feature \\
        --variants spotify --output-dir .tmp/pictures

``--store`` keeps what the site serves off-site: an event's ``card`` becomes the
picture its page names as ``og:image`` (through the ``upload_event_banner``
application service), an episode's ``card``, ``poster`` and ``social`` replace
its stored ``PodcastEpisodePicture`` rows (``/podcast/<slug>/picture|poster|social``).
An episode also has the ``spotify`` canvas (the 1400 x 1400 podcast-platform
cover), which ``--variants spotify`` renders to ``--output-dir``; the site stores
none of it.  Without ``--store`` and ``--output-dir`` it renders and reports
sizes only.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import transaction

from content import catalogue
from content.event_content import event_groups
from content.models import PodcastEpisodePicture
from content.speaker_pictures import (
    EPISODE_VARIANTS,
    VARIANTS,
    Canvas,
    episode_spec,
    event_spec,
    render,
)
from core.banner_generator import BannerGeneratorError


class Command(BaseCommand):
    help = "Render the off-site picture of events or podcast episodes."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("target", choices=("event", "episode"))
        parser.add_argument("keys", nargs="*", help="Event public ids, or episode source slugs.")
        parser.add_argument(
            "--upcoming", action="store_true", help="Every upcoming published event."
        )
        parser.add_argument(
            "--variants",
            default=None,
            help=f"Comma-separated, from {', '.join(EPISODE_VARIANTS)} (default: "
            f"{','.join(VARIANTS)}; only an episode has spotify).",
        )
        parser.add_argument("--output-dir", type=Path, default=None)
        parser.add_argument("--store", action="store_true")

    def handle(self, *args: Any, **options: Any) -> None:
        episode = options["target"] == "episode"
        if episode and options["upcoming"]:
            raise CommandError("--upcoming applies to events only.")
        allowed = EPISODE_VARIANTS if episode else VARIANTS
        variants = _variants(options["variants"], allowed, VARIANTS)
        if episode:
            items = self._episodes(options["keys"])
        else:
            items = self._events(options["keys"], upcoming=options["upcoming"])
        if not items:
            raise CommandError("Nothing to render: name event ids / episode slugs, or --upcoming.")
        output_dir = options["output_dir"]
        if output_dir is not None:
            output_dir.mkdir(parents=True, exist_ok=True)
        report = []
        for key, spec, store in items:
            try:
                pictures = render(spec, variants)
            except BannerGeneratorError as error:
                report.append({"key": key, "error": error.code, "message": str(error)})
                continue
            entry: dict[str, Any] = {
                "key": key,
                "bytes": {name: len(data) for name, data in pictures.items()},
            }
            if output_dir is not None:
                for name, data in pictures.items():
                    (output_dir / f"{key}-{name}.png").write_bytes(data)
            if options["store"]:
                entry["stored"] = store(pictures)
            report.append(entry)
        self.stdout.write(json.dumps(report, indent=2))
        if any("error" in entry for entry in report):
            raise CommandError("Some pictures could not be rendered (see the report).")

    def _events(self, keys: list[str], *, upcoming: bool) -> list[tuple[str, Any, Any]]:
        groups = event_groups()
        records = [*groups.upcoming, *groups.recent]
        by_id = {str(event["public_id"]): event for event in records}
        chosen = list(groups.upcoming) if upcoming else []
        for key in keys:
            if key not in by_id:
                raise CommandError(f"No published event has public id {key}.")
            chosen.append(by_id[key])
        unique = {str(event["public_id"]): event for event in chosen}
        return [
            (f"event-{key}", event_spec(event), _event_store(event))
            for key, event in unique.items()
        ]

    def _episodes(self, slugs: list[str]) -> list[tuple[str, Any, Any]]:
        items = []
        for slug in slugs:
            record = catalogue.podcast(slug)
            if record is None:
                raise CommandError(f"No published episode has slug {slug}.")
            items.append((slug, episode_spec(record), _episode_store(slug)))
        return items


def _variants(raw: str | None, allowed: dict[str, Canvas], default: dict[str, Canvas]) -> list[str]:
    names = [name.strip() for name in raw.split(",") if name.strip()] if raw else list(default)
    unknown = [name for name in names if name not in allowed]
    if unknown:
        raise CommandError(f"Unknown variant: {', '.join(unknown)}")
    return names


def _event_store(event: dict[str, Any]) -> Any:
    def store(pictures: dict[str, bytes]) -> list[str]:
        if "card" not in pictures:
            return []
        from events.admin_services import upload_event_banner

        upload_event_banner(
            {
                "image_base64": base64.b64encode(pictures["card"]).decode("ascii"),
                "content_type": "image/png",
            },
            event_id=event["identity_id"],
        )
        return ["card"]

    return store


def _episode_store(slug: str) -> Any:
    @transaction.atomic
    def store(pictures: dict[str, bytes]) -> list[str]:
        # Only the variants the site stores are kept: a requested ``spotify``
        # cover goes to --output-dir, never to the public routes.
        stored = [name for name in pictures if name in PodcastEpisodePicture.Variant.values]
        for name in stored:
            PodcastEpisodePicture.objects.update_or_create(
                episode_slug=slug,
                variant=name,
                defaults={"image": pictures[name], "content_type": "image/png"},
            )
        return sorted(stored)

    return store
