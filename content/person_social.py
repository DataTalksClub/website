"""1200 x 630 social preview cards for public people pages.

The card follows the template of the site's existing link previews, the
podcast episode cards (``/images/podcast/<episode>.jpg``) and the Book of the
Week cards (``/images/books/<book>/preview.jpg``): a plain white canvas, black
Alegreya Sans set centred, a small "DataTalks.Club" line on top, the subject
as the large title in the middle, and a row with a round photo next to a line
of text at the bottom.  For a person the title is their name and the bottom
row is their photo and role.

The layout keeps the proportions of those 940 x 550 cards scaled to the
1200 x 630 Open Graph size, so a people page shares the same visual language
as the rest of the site.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

WIDTH = 1200
HEIGHT = 630
_WHITE = (255, 255, 255)
_BLACK = (0, 0, 0)
_PLACEHOLDER = (228, 228, 228)
_SITE_LINE = "DataTalks.Club"

# Sizes taken from the podcast episode card (header 44 px, title 69 px, name
# 44 px, avatar 56 px on a 940 x 550 canvas), scaled by 1.2 for 1200 x 630.
_HEADER_SIZE = 53
_TITLE_SIZE = 83
_ROW_SIZE = 53
_AVATAR = 72
_AVATAR_GAP = 22
# Vertical whitespace between the ink of consecutive lines, from the same card.
_HEADER_TO_TITLE = 112
_TITLE_LINE_GAP = 24
_TITLE_TO_ROW = 100
_SIDE_MARGIN = 60

_FONT_DIR = Path(__file__).resolve().parent / "docs_assets" / "fonts"
_FONT_CANDIDATES = (
    _FONT_DIR / "AlegreyaSans-Regular.ttf",
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    Path("/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf"),
)

_ROLE_LABELS = {"guest": "Podcast Guest"}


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
        return " · ".join(_role_label(role) for role in roles)
    return "Speaker"


def _role_label(role: str) -> str:
    key = role.strip().lower()
    if key in _ROLE_LABELS:
        return _ROLE_LABELS[key]
    return role.replace("-", " ").replace("_", " ").title()


def render_person_social_card(
    *,
    name: str,
    role: str,
    portrait: bytes | None = None,
) -> bytes:
    """Return a PNG social card (1200 x 630) for one person."""

    image = Image.new("RGB", (WIDTH, HEIGHT), _WHITE)
    draw = ImageDraw.Draw(image)
    header_font = _font(_HEADER_SIZE)
    row_font = _font(_ROW_SIZE)
    name = name.strip() or "Member"
    role = role.strip()

    title_font, title_lines = _fit_title(draw, name)
    header = _Line.measure(draw, _SITE_LINE, header_font)
    titles = [_Line.measure(draw, line, title_font) for line in title_lines]
    row_text = _Line.measure(draw, role, row_font) if role else None
    row_height = max(_AVATAR, row_text.height if row_text else 0)

    block = header.height + _HEADER_TO_TITLE
    block += sum(line.height for line in titles) + _TITLE_LINE_GAP * (len(titles) - 1)
    block += _TITLE_TO_ROW + row_height
    y = (HEIGHT - block) // 2

    header.draw_centered(draw, y)
    y += header.height + _HEADER_TO_TITLE
    for index, line in enumerate(titles):
        if index:
            y += _TITLE_LINE_GAP
        line.draw_centered(draw, y)
        y += line.height
    y += _TITLE_TO_ROW
    _draw_row(image, draw, y, row_height, row_text, portrait, name)

    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()


@dataclass
class _Line:
    text: str
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont
    left: int
    top: int
    width: int
    height: int

    @classmethod
    def measure(
        cls,
        draw: ImageDraw.ImageDraw,
        text: str,
        font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    ) -> _Line:
        # Measure against a cap-and-descender reference so lines without
        # descenders keep the same rhythm as the template cards.
        ref = draw.textbbox((0, 0), "Hg", font=font)
        box = draw.textbbox((0, 0), text, font=font)
        return cls(text, font, int(box[0]), int(ref[1]), int(box[2] - box[0]), int(ref[3] - ref[1]))

    def draw_at(self, draw: ImageDraw.ImageDraw, x: float, y: float) -> None:
        draw.text((x - self.left, y - self.top), self.text, font=self.font, fill=_BLACK)

    def draw_centered(self, draw: ImageDraw.ImageDraw, y: float) -> None:
        self.draw_at(draw, (WIDTH - self.width) / 2, y)


def _draw_row(
    image: Image.Image,
    draw: ImageDraw.ImageDraw,
    y: int,
    row_height: int,
    text: _Line | None,
    portrait: bytes | None,
    name: str,
) -> None:
    max_text = WIDTH - 2 * _SIDE_MARGIN - _AVATAR - _AVATAR_GAP
    if text is not None and text.width > max_text:
        text = _Line.measure(draw, _ellipsized(draw, text.text, text.font, max_text), text.font)
    total = _AVATAR + ((_AVATAR_GAP + text.width) if text else 0)
    x = (WIDTH - total) // 2
    avatar = _avatar(portrait, name, _AVATAR)
    image.paste(avatar, (x, y + (row_height - _AVATAR) // 2), avatar)
    if text is not None:
        text.draw_at(draw, x + _AVATAR + _AVATAR_GAP, y + (row_height - text.height) / 2)


def _fit_title(
    draw: ImageDraw.ImageDraw, name: str
) -> tuple[ImageFont.FreeTypeFont | ImageFont.ImageFont, list[str]]:
    """The title font and lines: one line when it fits, else two, else smaller."""

    max_width = WIDTH - 2 * _SIDE_MARGIN
    size = _TITLE_SIZE
    while True:
        font = _font(size)
        if draw.textlength(name, font=font) <= max_width:
            return font, [name]
        lines = _wrapped(draw, name, font, max_width)
        if len(lines) <= 2 and all(draw.textlength(line, font=font) <= max_width for line in lines):
            return font, lines
        if size <= 40:
            return font, [_ellipsized(draw, " ".join(lines[:2]), font, max_width)]
        size -= 4


def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in _FONT_CANDIDATES:
        if path.is_file():
            return ImageFont.truetype(str(path), size=size)
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _wrapped(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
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
    return lines


def _ellipsized(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
) -> str:
    if draw.textlength(text, font=font) <= max_width:
        return text
    while text and draw.textlength(text + "…", font=font) > max_width:
        text = text[:-1]
    return text.rstrip(" ,;:-·") + "…"


def _avatar(portrait: bytes | None, name: str, size: int) -> Image.Image:
    """A round photo with no ring, as on the podcast cards; initials otherwise."""

    # Draw at 4x and downsample for a smooth circle edge.
    big = size * 4
    face: Image.Image | None = None
    if portrait:
        try:
            face = _cover_square(Image.open(io.BytesIO(portrait)).convert("RGB"), big)
        except OSError:
            face = None
    if face is None:
        face = _initials_tile(name, big)
    mask = Image.new("L", (big, big), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, big - 1, big - 1), fill=255)
    circle = face.convert("RGBA")
    circle.putalpha(mask)
    return circle.resize((size, size), Image.Resampling.LANCZOS)


def _cover_square(photo: Image.Image, size: int) -> Image.Image:
    w, h = photo.size
    if w == 0 or h == 0:
        return Image.new("RGB", (size, size), _PLACEHOLDER)
    scale = max(size / w, size / h)
    resized = photo.resize(
        (max(1, round(w * scale)), max(1, round(h * scale))),
        Image.Resampling.LANCZOS,
    )
    left = (resized.width - size) // 2
    top = (resized.height - size) // 2
    return resized.crop((left, top, left + size, top + size))


def _initials_tile(name: str, size: int) -> Image.Image:
    tile = Image.new("RGB", (size, size), _PLACEHOLDER)
    draw = ImageDraw.Draw(tile)
    parts = [part for part in name.split() if part]
    initials = "".join(part[0] for part in parts[:2]).upper() or "?"
    font = _font(max(24, size * 2 // 5))
    bbox = draw.textbbox((0, 0), initials, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    draw.text(
        ((size - tw) / 2 - bbox[0], (size - th) / 2 - bbox[1]),
        initials,
        font=font,
        fill=_BLACK,
    )
    return tile
