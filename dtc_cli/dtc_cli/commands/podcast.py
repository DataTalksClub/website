"""``dtc podcast`` -- the artwork of DataTalks.Club podcast episodes.

``download`` draws a published episode from its own record; ``draft`` draws a
recorded episode before it is published, from the podcast event that recorded
it.  Both are the same date-free episode artwork at the same exact sizes.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

import click

from dtc_cli.client import APIError, get_client
from dtc_cli.pictures import validated_png, write_new_file

API = "/api/v1/admin"

#: The platform a picture is posted to, and the exact PNG the site draws for it.
#: A published episode is not a dated event: neither picture carries a recording
#: day or time.
DOWNLOAD_FORMATS: dict[str, tuple[str, tuple[int, int]]] = {
    # Square cover art for the podcast platforms.  Spotify takes 1400 x 1400 to
    # 3000 x 3000; the site draws this at 1400 itself, never a stretched card.
    "spotify": ("spotify", (1400, 1400)),
    # Landscape: the video poster / YouTube thumbnail.
    "youtube": ("poster", (1280, 720)),
}


@click.group()
def podcast() -> None:
    """Manage DataTalks.Club podcast episodes."""


@podcast.group("pictures")
def podcast_pictures() -> None:
    """Download the site's date-free artwork for a podcast episode."""


def _episode_ref(source_slug: str) -> str:
    """The path segment naming an episode: its source slug, as in its content file."""

    ref = source_slug.strip()
    if not ref or "/" in ref:
        raise click.ClickException(f"Episode '{source_slug}' not found.")
    return quote(ref, safe="")


def _check_output(output: Path | None) -> None:
    if output is not None and output.suffix.lower() != ".png":
        raise click.UsageError("The picture is a PNG: pass an --output path ending in .png.")


def _save_picture(
    route: str, params: dict[str, str], source_slug: str, platform: str, output: Path | None
) -> dict[str, object]:
    """Fetch one rendered picture, check it, and write it to a new file."""

    variant, dimensions = DOWNLOAD_FORMATS[platform]
    # Allow for a cold renderer, which the server waits up to 90 seconds for.
    try:
        result = get_client(timeout=95.0).get(route, params=params)
    except APIError as exc:
        raise click.ClickException(str(exc)) from exc
    pictures = result.get("pictures")
    if (
        result.get("stored") != []
        or result.get("slug") != source_slug.strip()
        or result.get("format") != platform
        or not isinstance(pictures, dict)
    ):
        raise click.ClickException(
            "The episode pictures API returned an invalid download response."
        )
    image = validated_png(
        pictures.get(variant),
        dimensions,
        error="The episode pictures API returned an invalid PNG, size, or SHA-256.",
    )
    target = output if output is not None else Path(f"podcast-{source_slug.strip()}-{platform}.png")
    write_new_file(target, image, create_parent=True)
    click.echo(f"Saved {target}")
    return result


@podcast_pictures.command("download")
@click.argument("source_slug")
@click.option(
    "--format",
    "platform",
    type=click.Choice(tuple(DOWNLOAD_FORMATS)),
    required=True,
    help="Spotify square PNG (1400 × 1400) or YouTube landscape PNG (1280 × 720).",
)
@click.option(
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    help="New .png file path. Defaults to podcast-<source-slug>-<format>.png in this directory.",
)
def podcast_pictures_download(source_slug: str, platform: str, output: Path | None) -> None:
    """Download by source slug without changing the episode.

    The picture is the site's own artwork for the episode: its exact title,
    guests and season and episode, with no recording day or time. It is drawn
    at the format's size and written exactly as received.
    """

    _check_output(output)
    episode_ref = _episode_ref(source_slug)
    _save_picture(
        f"{API}/podcast/episodes/{episode_ref}/pictures/download",
        {"format": platform},
        source_slug,
        platform,
        output,
    )


@podcast_pictures.command("draft")
@click.argument("source_slug")
@click.option(
    "--event",
    "event_ref",
    required=True,
    help="Public id, slug, or UUID of the podcast event that recorded the episode.",
)
@click.option(
    "--format",
    "platform",
    type=click.Choice(tuple(DOWNLOAD_FORMATS)),
    required=True,
    help="Spotify square PNG (1400 × 1400) or YouTube landscape PNG (1280 × 720).",
)
@click.option(
    "--output",
    type=click.Path(dir_okay=False, path_type=Path),
    help="New .png file path. Defaults to podcast-<source-slug>-<format>.png in this directory.",
)
def podcast_pictures_draft(
    source_slug: str, event_ref: str, platform: str, output: Path | None
) -> None:
    """Download a recorded episode's artwork before it is published.

    SOURCE_SLUG is the slug the episode will be published under, starting with
    its season and episode (s26e03-<title>). The title and guests are the
    recording event's; the picture is the same date-free artwork the published
    episode gets, with no recording day or time. Nothing is published or
    stored. Once the episode is published, use `dtc podcast pictures download`.
    """

    _check_output(output)
    episode_ref = _episode_ref(source_slug)
    event = event_ref.strip()
    if not event:
        raise click.UsageError("Pass --event: the podcast event that recorded the episode.")
    result = _save_picture(
        f"{API}/podcast/episodes/{episode_ref}/pictures/draft",
        {"event": event, "format": platform},
        source_slug,
        platform,
        output,
    )
    click.echo(f"{result.get('series')} · {result.get('title')} (not published)")
