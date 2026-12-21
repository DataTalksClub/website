"""Opt-in, revocable sharing of one member's Wrapped.

Three rules hold the feature together:

* Nothing is shared until the member asks; `create_share` is the only opt-in.
* A share is a random token on its own row.  Revoking it ends the link for good;
  sharing again mints a different token.
* Public requests read the primary so a revoked link stops serving immediately.
"""

import io

from django.db import DEFAULT_DB_ALIAS
from django.utils import timezone
from PIL import Image, ImageDraw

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
)
from courses.models.wrapped import UserWrappedStatistics, WrappedShare, WrappedStatistics


def sharing_open(stats: WrappedStatistics | None) -> bool:
    """Whether members may share this year's Wrapped at all."""

    return bool(stats and stats.is_visible and stats.sharing_enabled)


def active_share(user, year: int) -> WrappedShare | None:
    return (
        WrappedShare.objects.using(DEFAULT_DB_ALIAS)
        .filter(user=user, year=year, revoked_at__isnull=True)
        .first()
    )


def create_share(user, year: int) -> WrappedShare:
    """Get or create the member's active share, using the active-row constraint."""
    share, _ = WrappedShare.objects.get_or_create(user=user, year=year, revoked_at__isnull=True)
    return share


def revoke_share(user, year: int) -> None:
    WrappedShare.objects.filter(user=user, year=year, revoked_at__isnull=True).update(
        revoked_at=timezone.now()
    )


def resolve_share(year: int, token: str) -> tuple[WrappedShare, UserWrappedStatistics] | None:
    """Read the opaque link and its visible recap from the primary."""
    share = (
        WrappedShare.objects.using(DEFAULT_DB_ALIAS)
        .select_related("user")
        .filter(token=token, year=year, revoked_at__isnull=True)
        .first()
    )
    if share is None:
        return None
    user_wrapped = public_share_statistics(share)
    if user_wrapped is None:
        return None
    return share, user_wrapped


def public_share_statistics(share: WrappedShare) -> UserWrappedStatistics | None:
    """Read the shareable recap and campaign state from the primary."""
    return (
        UserWrappedStatistics.objects.using(DEFAULT_DB_ALIAS)
        .filter(
            user_id=share.user_id,
            wrapped__year=share.year,
            wrapped__is_visible=True,
            wrapped__sharing_enabled=True,
        )
        .first()
    )


def share_card_tiles(user_wrapped: UserWrappedStatistics) -> list[tuple[str, str]]:
    """Use the same headline figures and absent-value conventions as the recap."""
    hours = user_wrapped.total_hours
    return [
        (f"{hours:,.1f}".removesuffix(".0") if hours > 0 else "N/A", "Hours learning"),
        (f"{user_wrapped.total_points:,}", "Total points"),
        (f"{user_wrapped.certificates_earned:,}", "Certificates"),
        (f"#{user_wrapped.rank:,}" if user_wrapped.rank else "—", "Global rank"),
    ]


def _draw_fitted_text(draw, position, text, *, size, min_size, width, color):
    """Fit one line within the artboard, ellipsizing unusually long names."""
    for point_size in range(size, min_size - 1, -2):
        font = _font(point_size)
        if draw.textlength(text, font=font) <= width:
            break
    else:
        text = text.rstrip()
        while text and draw.textlength(f"{text}…", font=font) > width:
            text = text[:-1].rstrip()
        text = f"{text}…"
    draw.text(position, text, font=font, fill=color)


def render_share_card(year: int, display_name: str, user_wrapped: UserWrappedStatistics) -> bytes:
    """Render the Wrapped preview as a 1200 × 630 PNG."""
    image = Image.new("RGB", (WIDTH, HEIGHT), _CREAM)
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, WIDTH, 12), fill=_LAVENDER_STRONG)
    _paste_logo(image)

    draw.text((64, 148), f"Wrapped {year}", font=_font(32), fill=_INDIGO)
    _draw_fitted_text(
        draw,
        (64, 210),
        " ".join(display_name.split()),
        size=72,
        min_size=38,
        width=WIDTH - 128,
        color=_INK,
    )

    tile_width, tile_y = 255, 355
    for index, (figure, label) in enumerate(share_card_tiles(user_wrapped)):
        x = 64 + index * (tile_width + 16)
        draw.rounded_rectangle(
            (x, tile_y, x + tile_width, tile_y + 158),
            radius=16,
            fill=_LAVENDER,
        )
        _draw_fitted_text(
            draw,
            (x + 24, tile_y + 20),
            figure,
            size=62,
            min_size=26,
            width=tile_width - 48,
            color=_INK,
        )
        draw.text((x + 24, tile_y + 108), label, font=_font(24), fill=_MUTED)

    draw.text((64, HEIGHT - 64), "Your year of learning", font=_font(26), fill=_INDIGO)

    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()
