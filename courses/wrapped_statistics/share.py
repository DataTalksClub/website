"""Opt-in, revocable sharing of one member's Wrapped.

Three rules hold the feature together:

* Nothing is shared until the member asks; `create_share` is the only opt-in.
* A share is a random token on its own row.  Revoking it ends the link for good;
  sharing again mints a different token.
* What a share page and its card may show is `shared_wrapped_projection`, a
  whitelist.  The private page's figures are never passed through whole.
"""

import io

from django.db import transaction
from django.utils import timezone

from content.person_social import (
    _CREAM,
    _INDIGO,
    _INK,
    _LAVENDER,
    _LAVENDER_STRONG,
    _MUTED,
    HEIGHT,
    WIDTH,
    _font,
    _paste_logo,
    _wrapped,
)
from courses.models.wrapped import UserWrappedStatistics, WrappedShare, WrappedStatistics
from courses.views.wrapped_context import wrapped_page_display_name

from PIL import Image, ImageDraw


def sharing_open(stats: WrappedStatistics | None) -> bool:
    """Whether members may share this year's Wrapped at all."""

    return bool(stats and stats.is_visible and stats.sharing_enabled)


def active_share(user, year: int) -> WrappedShare | None:
    return WrappedShare.objects.filter(
        user=user, year=year, revoked_at__isnull=True
    ).first()


@transaction.atomic
def create_share(user, year: int) -> WrappedShare:
    """The member's active share for `year`, created on first request."""

    existing = active_share(user, year)
    if existing is not None:
        return existing
    return WrappedShare.objects.create(user=user, year=year)


def revoke_share(user, year: int) -> None:
    for share in WrappedShare.objects.filter(
        user=user, year=year, revoked_at__isnull=True
    ):
        share.revoke()


def resolve_share(year: int, token: str):
    """`(share, stats, user_wrapped)` for a live share link, else `None`.

    A revoked link, an unknown token, a year whose campaign is hidden or has
    sharing switched off, and a member whose Wrapped no longer exists all
    resolve to the same `None`.
    """

    share = (
        WrappedShare.objects.filter(token=token, year=year, revoked_at__isnull=True)
        .select_related("user")
        .first()
    )
    if share is None:
        return None
    stats = WrappedStatistics.objects.filter(year=year).first()
    if not sharing_open(stats):
        return None
    user_wrapped = UserWrappedStatistics.objects.filter(
        wrapped=stats, user=share.user
    ).first()
    if user_wrapped is None:
        return None
    return share, stats, user_wrapped


def wrapped_finality(stats: WrappedStatistics) -> dict:
    """How a page must describe the figures: final, or "so far"."""

    return {
        "is_final": stats.is_final,
        "data_through": stats.data_through,
    }


def shared_wrapped_projection(user, user_wrapped: UserWrappedStatistics, stats) -> dict:
    """The only data a signed-out recipient of a share link may see."""

    course_titles = []
    for record in user_wrapped.courses:
        title = str(record.get("title", "")).strip()
        if title and title not in course_titles:
            course_titles.append(title)
    hours = user_wrapped.total_hours
    return {
        "year": stats.year,
        "display_name": wrapped_page_display_name(user, user_wrapped.display_name),
        "hours": hours if hours and hours > 0 else None,
        "homework_count": user_wrapped.homework_count,
        "project_count": user_wrapped.project_count,
        "peer_reviews_given": user_wrapped.peer_reviews_given,
        "certificates_earned": user_wrapped.certificates_earned,
        "events_registered": user_wrapped.events_registered,
        "events_attended": user_wrapped.events_attended,
        "course_titles": course_titles,
        **wrapped_finality(stats),
    }


def share_headline(projection: dict) -> str:
    year = projection["year"]
    if projection["is_final"]:
        return f"{projection['display_name']}'s DataTalks.Club Wrapped {year}"
    return f"{projection['display_name']}'s DataTalks.Club Wrapped {year} so far"


def share_card_tiles(projection: dict) -> list[tuple[str, str]]:
    """Up to four `(figure, label)` pairs, skipping what the member did not do."""

    candidates = [
        (projection["hours"], "hours learning"),
        (projection["homework_count"], "homeworks"),
        (projection["project_count"], "projects"),
        (projection["certificates_earned"], "certificates"),
        (projection["events_attended"], "events attended"),
        (projection["events_registered"], "events registered"),
        (projection["peer_reviews_given"], "peer reviews"),
    ]
    tiles = [(f"{value:g}", label) for value, label in candidates if value]
    return tiles[:4]


def render_share_card(projection: dict) -> bytes:
    """A 1200 x 630 PNG for the share page's `og:image`."""

    image = Image.new("RGB", (WIDTH, HEIGHT), _CREAM)
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, WIDTH, 12), fill=_LAVENDER_STRONG)
    _paste_logo(image)

    title_font = _font(60)
    note_font = _font(26)
    figure_font = _font(64)
    label_font = _font(24)

    year = projection["year"]
    draw.text((64, 140), f"Wrapped {year}", font=_font(30), fill=_INDIGO)
    y = 190
    for line in _wrapped(draw, projection["display_name"], title_font, 1070, 2):
        draw.text((64, y), line, font=title_font, fill=_INK)
        y += 72

    tiles = share_card_tiles(projection)
    tile_w, tile_y = 255, 380
    for index, (figure, label) in enumerate(tiles):
        x = 64 + index * (tile_w + 16)
        draw.rounded_rectangle(
            (x, tile_y, x + tile_w, tile_y + 150), radius=16, fill=_LAVENDER
        )
        draw.text((x + 24, tile_y + 20), figure, font=figure_font, fill=_INK)
        draw.text((x + 24, tile_y + 104), label, font=label_font, fill=_MUTED)
    if not tiles:
        draw.text((64, tile_y + 20), "A year of learning with the community.", font=note_font, fill=_MUTED)

    footer = "DataTalks.Club"
    if not projection["is_final"] and projection["data_through"]:
        through = timezone.localtime(projection["data_through"]).strftime("%-d %b %Y")
        footer = f"So far in {year} · data through {through} · DataTalks.Club"
    elif not projection["is_final"]:
        footer = f"So far in {year} · DataTalks.Club"
    draw.text((64, HEIGHT - 64), footer, font=note_font, fill=_INDIGO)

    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()
