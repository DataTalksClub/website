"""Designed 1200 x 630 social preview cards for public people pages.

Each profile's ``og:image`` is this card, not a generic site-wide fallback
and not the raw portrait alone.  The card shows the person's name, a role
line, and their photo when the media store can provide it.
"""

from __future__ import annotations

import functools
import io
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

WIDTH = 1200
HEIGHT = 630
_INK = (30, 33, 54)
_MUTED = (76, 80, 102)
_CREAM = (253, 250, 243)
_LAVENDER = (239, 241, 252)
_LAVENDER_STRONG = (201, 205, 242)
_INDIGO = (90, 98, 196)
_BAR = 12

_FONT_CANDIDATES = (
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
    Path("/usr/share/fonts/truetype/freefont/FreeSansBold.ttf"),
    Path("/usr/share/fonts/truetype/freefont/FreeSans.ttf"),
)
_LOGO_PATH = (
    Path(__file__).resolve().parent
    / "docs_assets"
    / "images"
    / "brand-assets"
    / "png"
    / "logo_main@3x.png"
)


def social_public_path(slug: str) -> str:
    """The public URL path of one person's designed social card."""

    return f"/people/{slug}/social.png"


def person_card_role(record: dict, roles: tuple[str, ...] = ()) -> str:
    """A short role line for the card, taken from the page title or roles."""

    name = str(record.get("title") or "").strip()
    seo_title = str(record.get("seo_title") or "").strip()
    if seo_title and name and seo_title.startswith(name) and "," in seo_title:
        return seo_title.split(",", 1)[1].strip()
    if roles:
        return " · ".join(role.replace("-", " ").replace("_", " ").title() for role in roles)
    return "Speaker"


def person_roles(record: dict[str, Any]) -> tuple[str, ...]:
    """Return a profile's role strings directly from its catalogue record."""

    return tuple(
        role.strip() for role in record.get("roles", ()) if isinstance(role, str) and role.strip()
    )


def _published_person_exists(slug: str) -> bool:
    """Fast indexed check so unknown slugs do not load the full people catalogue."""

    from content import catalogue
    from content.models import SyncedDocument

    return SyncedDocument.objects.filter(
        source__slug=catalogue.PEOPLE_SOURCE_SLUG,
        content_kind=catalogue.PEOPLE_KIND,
        slug=slug,
        is_published=True,
    ).exists()


def shared_person_social_card(
    slug: str,
    portrait_loader: Callable[[dict[str, Any]], bytes | None],
) -> bytes | None:
    """Return the person's PNG social card from digest cache or ``SocialImage``.

    Warm requests resolve the person's digest from ``CACHES["anonymous_pages"]``
    (under ``CONTENT_FAMILY``) and read the PNG bytes from the digest-keyed
    cache ``social-image:v1:<digest>`` with zero SQL, zero S3 portrait fetches,
    and zero Pillow rendering.

    Cold requests (after a content sync bumps ``CONTENT_FAMILY``) look up the
    pre-generated ``content.SocialImage`` row by ``(subject_kind="person",
    subject_key=slug)`` in a single indexed query and fall back to lazy
    rendering and persistence only when no stored card exists yet.
    """

    from content.social_images.cards import PERSON_TEMPLATE_VERSION
    from content.social_images.store import (
        get_or_render,
        get_stored_by_digest,
        get_stored_by_subject,
    )
    from content.social_images.subjects import person_card_from_record
    from core.page_cache import CONTENT_FAMILY
    from core.shared_public_cache import CONTENT_VALUE_TTL_SECONDS, shared_public_value

    resolved_png: bytes | None = None

    def _lazy_render() -> tuple[str, bytes] | None:
        from content import catalogue
        from content.public_prefetch import prefetch_public_stamps

        if not _published_person_exists(slug):
            return None
        prefetch_public_stamps()
        person = catalogue.person(slug)
        if person is None:
            return None
        card = person_card_from_record(person, portrait_loader=portrait_loader)
        stored = get_or_render("person", slug, card)
        return stored.digest, stored.png

    def build() -> str:
        nonlocal resolved_png
        stored = get_stored_by_subject(
            "person",
            slug,
            template_version=PERSON_TEMPLATE_VERSION,
        )
        if stored is not None:
            resolved_png = stored.png
            return stored.digest
        rendered = _lazy_render()
        if rendered is None:
            return ""
        digest, resolved_png = rendered
        return digest

    digest = shared_public_value(
        "person-social-digest",
        build,
        parts=(slug,),
        families=(CONTENT_FAMILY,),
        ttl=CONTENT_VALUE_TTL_SECONDS,
    )
    if not digest:
        return None
    if resolved_png is not None:
        return resolved_png
    stored = get_stored_by_digest(digest)
    if stored is not None:
        return stored.png
    # Self-heal if the worker replaced this person's card while the digest key
    # was still cached under the current CONTENT_FAMILY generation.
    stored = get_stored_by_subject(
        "person",
        slug,
        template_version=PERSON_TEMPLATE_VERSION,
    )
    if stored is not None:
        return stored.png
    rendered = _lazy_render()
    return rendered[1] if rendered is not None else None


def render_person_social_card(
    *,
    name: str,
    role: str,
    portrait: bytes | None = None,
) -> bytes:
    """Return a PNG social card (1200 x 630) for one person."""

    image = _base_canvas().copy()
    draw = ImageDraw.Draw(image)

    title_font = _font(64)
    role_font = _font(32)

    name_lines = _wrapped(draw, name.strip() or "Member", title_font, 620, 2)
    y = 230
    for line in name_lines:
        draw.text((64, y), line, font=title_font, fill=_INK)
        y += 76
    if role.strip():
        for line in _wrapped(draw, role.strip(), role_font, 620, 2):
            draw.text((64, y + 8), line, font=role_font, fill=_MUTED)
            y += 44

    _paste_portrait(image, portrait, name=name)

    buffer = io.BytesIO()
    image.save(buffer, format="PNG", compress_level=3)
    return buffer.getvalue()


@functools.cache
def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in _FONT_CANDIDATES:
        if path.is_file():
            return ImageFont.truetype(str(path), size=size)
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


@functools.cache
def _base_canvas() -> Image.Image:
    """Static card backdrop: bands, resized brand logo, badge, footer, and portrait ring."""

    image = Image.new("RGB", (WIDTH, HEIGHT), _CREAM)
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, WIDTH, _BAR), fill=_LAVENDER_STRONG)
    # Soft lavender panel on the right behind the portrait.
    draw.rectangle((720, _BAR, WIDTH, HEIGHT), fill=_LAVENDER)
    _paste_logo(image)
    badge_font = _font(22)
    footer_font = _font(24)
    draw.rounded_rectangle((64, 150, 260, 198), radius=18, fill=_INDIGO)
    draw.text((84, 160), "Speaker", font=badge_font, fill=(255, 255, 255))
    draw.text((64, HEIGHT - 64), "DataTalks.Club", font=footer_font, fill=_INDIGO)
    # Outer lavender ring behind the circular portrait.
    size = 360
    box_x, box_y = 790, 135
    draw.ellipse((box_x, box_y, box_x + size + 23, box_y + size + 23), fill=_LAVENDER_STRONG)
    return image


@functools.cache
def _circle_mask(size: int) -> Image.Image:
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    return mask


def _wrapped(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
    max_lines: int,
) -> list[str]:
    words = text.split()
    if not words:
        return [text]
    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        trial = f"{current} {word}"
        if draw.textlength(trial, font=font) <= max_width:
            current = trial
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines[:max_lines]


def _paste_logo(image: Image.Image) -> None:
    if not _LOGO_PATH.is_file():
        return
    logo = Image.open(_LOGO_PATH).convert("RGBA")
    target_h = 56
    ratio = target_h / logo.height
    logo = logo.resize((max(1, int(logo.width * ratio)), target_h), Image.Resampling.LANCZOS)
    image.paste(logo, (64, 44), logo)


def _paste_portrait(image: Image.Image, portrait: bytes | None, *, name: str) -> None:
    size = 360
    box_x, box_y = 790, 135
    if portrait:
        try:
            photo = Image.open(io.BytesIO(portrait)).convert("RGB")
            face = _cover_square(photo, size)
        except OSError:
            face = _initials_tile(name, size)
    else:
        face = _initials_tile(name, size)
    image.paste(face, (box_x + 12, box_y + 12), _circle_mask(size))


def _cover_square(photo: Image.Image, size: int) -> Image.Image:
    w, h = photo.size
    if w == 0 or h == 0:
        return Image.new("RGB", (size, size), _INDIGO)
    scale = max(size / w, size / h)
    resized = photo.resize(
        (max(1, int(w * scale)), max(1, int(h * scale))),
        Image.Resampling.LANCZOS,
    )
    left = (resized.width - size) // 2
    top = (resized.height - size) // 2
    return resized.crop((left, top, left + size, top + size))


def _initials_tile(name: str, size: int) -> Image.Image:
    tile = Image.new("RGBA", (size, size), (*_INDIGO, 255))
    draw = ImageDraw.Draw(tile)
    parts = [part for part in name.split() if part]
    initials = "".join(part[0] for part in parts[:2]).upper() or "?"
    font = _font(max(48, size // 3))
    bbox = draw.textbbox((0, 0), initials, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    draw.text(
        ((size - tw) / 2 - bbox[0], (size - th) / 2 - bbox[1]),
        initials,
        font=font,
        fill=(255, 255, 255),
    )
    return tile
