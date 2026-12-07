"""Lay out a :class:`~.cards.SocialCard`, write it as SVG and rasterize it with resvg.

The composition is the site's event art (``core/static/core/css/event-art.css``)
on a 1200 x 630 canvas: the kind's ground and blob on the left with the round
portraits (ink ring, hard offset shadow; initials when there is no photo), and
on the right the kind pill, the DataTalks.Club wordmark, the title, then the
speaker names and the date in the kind's accent.  Lengths are canvas pixels;
the portrait sizes are the event art's own (its 1000-wide units at 1:1).

SVG has no line wrapping, so the title and the names are wrapped here with the
bundled font's real advance widths (Pillow's FreeType), the same font resvg
draws with.  Portraits are cropped to a circle by Pillow at their final pixel
size, so resvg only composites them (no clip path, no resampling): the two
costliest steps in a resvg render.
"""

from __future__ import annotations

import base64
import functools
import io
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import resvg_py
from django.template.loader import render_to_string
from django.utils.safestring import SafeString, mark_safe
from PIL import Image, ImageDraw, ImageFont, ImageOps

from .cards import HEIGHT, INK, WIDTH, SocialCard

FONT_DIR = Path(__file__).resolve().parent / "fonts"
TITLE_FONT = FONT_DIR / "Quicksand-Bold.ttf"
#: Bundled for the glyphs Quicksand lacks (Cyrillic, Greek): resvg falls back to
#: it per glyph.  The release image has no system fonts, and none are loaded,
#: so a render is identical on every host.
FALLBACK_FONT = FONT_DIR / "SourceSans3-Bold.ttf"
FONT_FILES = [str(TITLE_FONT), str(FALLBACK_FONT)]
FONT_FAMILY = "Quicksand, 'Source Sans 3', sans-serif"

_BRAND_DIR = (
    Path(__file__).resolve().parent.parent / "docs_assets" / "images" / "brand-assets" / "svg"
)
LOGO_SVG = _BRAND_DIR / "logo_main.svg"
MARK_SVG = _BRAND_DIR / "favicon_main.svg"
#: The wordmark's own aspect ratio (its viewBox is 636.26 x 222.14).
_LOGO_RATIO = 636.26 / 222.14

# Geometry, in canvas pixels.
MARGIN = 60
FACES_X, FACES_Y = 60, 80  # the portrait box (450 x 470), as in the event art
FACES_W, FACES_H = 450, 470
COLUMN_X = 590
COLUMN_W = WIDTH - MARGIN - COLUMN_X
PILL_Y, PILL_H, PILL_FONT, PILL_PAD = 60, 56, 28, 28
PILL_TRACKING = 0.06  # em, as .event-art-pill
LOGO_H = 56
TITLE_TOP = PILL_Y + PILL_H + 44
TITLE_SIZES = (68, 60, 52, 46, 40)
TITLE_LEADING = 1.1
TITLE_MAX_LINES = 4
NAMES_FONT, NAMES_LEADING, NAMES_MAX_LINES = 32, 40, 2
DATE_FONT = 28
BOTTOM_BASELINE = HEIGHT - MARGIN
META_GAP = 30


@functools.cache
def _font(size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(TITLE_FONT), size=size)


def text_width(text: str, size: int, tracking: float = 0.0) -> float:
    """The drawn width of ``text`` in the title font at ``size`` px."""

    return _font(size).getlength(text) + tracking * size * len(text)


def wrap(text: str, size: int, max_width: float, max_lines: int) -> tuple[list[str], bool]:
    """Greedy word wrap; returns the lines and whether everything fit.

    When the text needs more than ``max_lines`` the last kept line ends in an
    ellipsis.  A single word wider than the line is kept whole (it is clipped
    only if a title is one enormous word, which no real title is).
    """

    words = text.split()
    if not words:
        return [], True
    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        trial = f"{current} {word}"
        if text_width(trial, size) <= max_width:
            current = trial
        else:
            lines.append(current)
            current = word
    lines.append(current)
    if len(lines) <= max_lines:
        return lines, True
    kept = lines[:max_lines]
    last = kept[-1]
    while last and text_width(last + "…", size) > max_width:
        last = last.rsplit(" ", 1)[0] if " " in last else last[:-1]
    kept[-1] = last.rstrip(" ,:;-–—") + "…"
    return kept, False


def ellipsize(text: str, size: int, max_width: float, tracking: float = 0.0) -> str:
    if text_width(text, size, tracking) <= max_width:
        return text
    while text and text_width(text + "…", size, tracking) > max_width:
        text = text[:-1]
    return text.rstrip() + "…"


@dataclass(frozen=True, slots=True)
class _Face:
    x: int
    y: int
    d: int
    shadow: int
    border: int
    initials: str
    font_size: int
    photo_uri: str
    mark: bool = False

    @property
    def r(self) -> float:
        return self.d / 2

    @property
    def cx(self) -> float:
        return self.x + self.d / 2

    @property
    def cy(self) -> float:
        return self.y + self.d / 2

    @property
    def inner_r(self) -> float:
        return self.d / 2 - self.border

    @property
    def inner_x(self) -> int:
        return self.x + self.border

    @property
    def inner_y(self) -> int:
        return self.y + self.border

    @property
    def inner_d(self) -> int:
        return self.d - 2 * self.border

    @property
    def shadow_cx(self) -> float:
        return self.cx + self.shadow

    @property
    def shadow_cy(self) -> float:
        return self.cy + self.shadow

    @property
    def text_y(self) -> float:
        # The initials' visual centre: half a cap height below the circle's.
        return self.cy + self.font_size * 0.35

    @property
    def mark_svg(self) -> SafeString:
        """The DataTalks.Club mark centred in the disc (a card with no people)."""

        size = round(self.d * 0.62)
        return _inline_svg(
            MARK_SVG, "m", x=self.cx - size / 2, y=self.cy - size / 2, w=size, h=size
        )


# (x, y, diameter) of each portrait within the faces box, by count; with the
# event art's border, shadow and initials size per count.
_FACE_SLOTS: dict[int, tuple[tuple[int, int, int], ...]] = {
    1: ((5, 15, 440),),
    2: ((0, 0, 320), (130, 150, 320)),
    3: ((0, 0, 222), (220, 0, 222), (124, 240, 222)),
    4: ((0, 0, 222), (220, 0, 222), (0, 240, 222), (220, 240, 222)),
}
_FACE_STYLE = {1: (12, 6, 170), 2: (12, 6, 112), 3: (8, 6, 80), 4: (8, 6, 80)}


def _data_uri(payload: bytes, content_type: str) -> str:
    return f"data:{content_type};base64,{base64.b64encode(payload).decode('ascii')}"


@functools.cache
def _inline_svg_body(path: Path, prefix: str) -> tuple[str, str]:
    """A brand SVG's viewBox and inner markup, its ids and classes prefixed.

    The marks are inlined as nested ``<svg>`` elements rather than referenced
    as ``<image>``: resvg parses an image SVG as a separate document with its
    own font database, which cost ~75 ms a card.  Prefixing keeps the two
    files' ``cls-1`` and gradient ids from colliding in one document.
    """

    text = path.read_text(encoding="utf-8")
    text = (
        text.replace("cls-", f"{prefix}cls-")
        .replace('id="', f'id="{prefix}')
        .replace("url(#", f"url(#{prefix}")
        .replace('href="#', f'href="#{prefix}')
    )
    head, _, rest = text.partition(">")
    view_box = re.search(r'viewBox="([^"]+)"', head)
    body = rest.rsplit("</svg>", 1)[0]
    return (view_box.group(1) if view_box else "0 0 100 100"), body


def _inline_svg(path: Path, prefix: str, *, x: float, y: float, w: float, h: float) -> SafeString:
    view_box, body = _inline_svg_body(path, prefix)
    return mark_safe(  # noqa: S308 -- a checked-in brand asset, never user input
        f'<svg x="{x}" y="{y}" width="{w}" height="{h}" viewBox="{view_box}">{body}</svg>'
    )


@functools.cache
def _circle_mask(diameter: int) -> Image.Image:
    """An anti-aliased disc (drawn at 4x, reduced); one per portrait size."""

    scale = 4
    mask = Image.new("L", (diameter * scale, diameter * scale), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, diameter * scale - 1, diameter * scale - 1), fill=255)
    return mask.resize((diameter, diameter), Image.Resampling.LANCZOS)


def circle_photo(payload: bytes, diameter: int) -> bytes | None:
    """``payload`` cropped to a ``diameter``-px anti-aliased circle, as PNG."""

    try:
        with Image.open(io.BytesIO(payload)) as source:
            # Let the JPEG decoder scale down by a power of two (never below
            # ``diameter``): decoding an 800 px portrait at 400 px is most of
            # the crop's cost saved, and LANCZOS still does the final fit.
            source.draft("RGB", (diameter, diameter))
            photo = ImageOps.fit(
                ImageOps.exif_transpose(source).convert("RGB"),
                (diameter, diameter),
                Image.Resampling.LANCZOS,
            )
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    photo.putalpha(_circle_mask(diameter))
    out = io.BytesIO()
    photo.save(out, format="PNG", compress_level=1)
    return out.getvalue()


def _faces(card: SocialCard) -> list[_Face]:
    people = card.people[:4]
    if not people:
        x, y, d = _FACE_SLOTS[1][0]
        shadow, border, _ = _FACE_STYLE[1]
        return [
            _Face(
                FACES_X + x,
                FACES_Y + y,
                d,
                shadow,
                border,
                "",
                0,
                "",
                mark=True,
            )
        ]
    shadow, border, font_size = _FACE_STYLE[len(people)]
    faces = []
    for person, (x, y, d) in zip(people, _FACE_SLOTS[len(people)], strict=True):
        uri = ""
        if person.load_photo is not None:
            payload = person.load_photo()
            circle = circle_photo(payload, d - 2 * border) if payload else None
            if circle:
                uri = _data_uri(circle, "image/png")
        faces.append(
            _Face(
                FACES_X + x,
                FACES_Y + y,
                d,
                shadow,
                border,
                person.initials,
                font_size,
                uri,
            )
        )
    return faces


def layout(card: SocialCard) -> dict:
    """The template context of ``card``: every position and line, precomputed."""

    palette = card.palette
    chip = card.chip.upper()
    tracking = PILL_TRACKING * PILL_FONT
    logo_w = round(LOGO_H * _LOGO_RATIO)
    chip_max = COLUMN_W - logo_w - 40 - 2 * PILL_PAD
    chip = ellipsize(chip, PILL_FONT, chip_max, PILL_TRACKING)
    pill_w = round(text_width(chip, PILL_FONT, PILL_TRACKING) - tracking + 2 * PILL_PAD)

    # The bottom block (names, then date) sits on the bottom margin; the title
    # takes what is left above it.
    baseline = BOTTOM_BASELINE
    date_line: dict[str, Any] | None = None
    if card.date_line:
        date_line = {
            "y": baseline,
            "text": ellipsize(card.date_line, DATE_FONT, COLUMN_W),
        }
        baseline -= DATE_FONT + 16
    names, _ = wrap(card.names_line, NAMES_FONT, COLUMN_W, NAMES_MAX_LINES)
    name_lines: list[dict[str, Any]] = []
    for index, line in enumerate(reversed(names)):
        name_lines.insert(0, {"y": baseline - index * NAMES_LEADING, "text": line})
    block_top = baseline - (len(names) - 1) * NAMES_LEADING - NAMES_FONT if names else baseline
    if not names and date_line:
        block_top = date_line["y"] - DATE_FONT
    title_bottom = block_top - META_GAP

    title = card.title.strip() or "DataTalks.Club"
    chosen: tuple[int, list[str]] | None = None
    for size in TITLE_SIZES:
        lines, fits = wrap(title, size, COLUMN_W, TITLE_MAX_LINES)
        height = size + (len(lines) - 1) * size * TITLE_LEADING
        if fits and TITLE_TOP + height <= title_bottom:
            chosen = (size, lines)
            break
    if chosen is None:
        size = TITLE_SIZES[-1]
        room = max(1, int((title_bottom - TITLE_TOP - size) // (size * TITLE_LEADING)) + 1)
        lines, _ = wrap(title, size, COLUMN_W, min(TITLE_MAX_LINES, room))
        chosen = (size, lines)
    size, lines = chosen
    first_baseline = TITLE_TOP + size * 0.78
    title_lines = [
        {"y": round(first_baseline + index * size * TITLE_LEADING, 1), "text": line}
        for index, line in enumerate(lines)
    ]

    return {
        "width": WIDTH,
        "height": HEIGHT,
        "ink": INK,
        "palette": palette,
        "font_family": FONT_FAMILY,
        "faces": _faces(card),
        "pill": {
            "x": COLUMN_X,
            "y": PILL_Y,
            "w": pill_w,
            "h": PILL_H,
            "r": PILL_H / 2,
            "shadow_x": COLUMN_X + 6,
            "shadow_y": PILL_Y + 6,
            "text_x": COLUMN_X + PILL_PAD,
            "text_y": PILL_Y + PILL_H / 2 + PILL_FONT * 0.36,
            "font": PILL_FONT,
            "tracking": round(tracking, 2),
            "text": chip,
        },
        "logo": _inline_svg(
            LOGO_SVG,
            "l",
            x=WIDTH - MARGIN - logo_w,
            y=PILL_Y + (PILL_H - LOGO_H) / 2,
            w=logo_w,
            h=LOGO_H,
        ),
        "title": {"x": COLUMN_X, "size": size, "lines": title_lines},
        "names": {"x": COLUMN_X, "size": NAMES_FONT, "lines": name_lines},
        "date": {"x": COLUMN_X, "size": DATE_FONT, "line": date_line},
        "label": title,
    }


def render_svg(card: SocialCard) -> str:
    return render_to_string("public/social_card.svg", layout(card))


@dataclass(frozen=True, slots=True)
class Rendered:
    png: bytes
    render_ms: int


def render_png(card: SocialCard) -> Rendered:
    """The card as a 1200 x 630 PNG, and how long the whole render took."""

    started = time.perf_counter()
    svg = render_svg(card)
    png = resvg_py.svg_to_bytes(
        svg_string=svg,
        font_files=FONT_FILES,
        skip_system_fonts=True,
        font_family="Quicksand",
        sans_serif_family="Quicksand",
        # Every raster in the SVG is already at its drawn pixel size (portraits
        # are cropped to size above; the two brand marks are vectors), so the
        # fast filter loses nothing and skips resvg's slowest step.
        image_rendering="optimize_speed",
        width=WIDTH,
        height=HEIGHT,
    )
    return Rendered(png=bytes(png), render_ms=round((time.perf_counter() - started) * 1000))
