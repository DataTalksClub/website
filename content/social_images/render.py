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
from dataclasses import dataclass, replace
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
_STATIC_DIR = Path(__file__).resolve().parent.parent.parent / "core" / "static"
LOGO_SVG = _BRAND_DIR / "logo_main.svg"
MARK_SVG = _BRAND_DIR / "favicon_main.svg"
#: The wordmark's own aspect ratio (its viewBox is 636.26 x 222.14).
_LOGO_RATIO = 636.26 / 222.14

# Geometry, in canvas pixels.
MARGIN = 60
FACES_X, FACES_Y = 60, 80  # the portrait box (450 x 470), as in the event art
FACES_W, FACES_H = 450, 470
ILLUSTRATION_X, ILLUSTRATION_Y, ILLUSTRATION_SIZE = 45, 75, 480
COLUMN_X = 580
COLUMN_W = WIDTH - MARGIN - COLUMN_X
PILL_Y, PILL_H, PILL_FONT, PILL_PAD = 56, 54, 26, 26
PILL_TRACKING = 0.06  # em, as .event-art-pill
LOGO_H = 54
TITLE_TOP = PILL_Y + PILL_H + 38
TITLE_SIZES = (72, 64, 56, 48, 42)
TITLE_LEADING = 1.12
TITLE_MAX_LINES = 4
NAMES_FONT, NAMES_LEADING, NAMES_MAX_LINES = 34, 42, 2
DATE_FONT = 30
BOTTOM_BASELINE = HEIGHT - MARGIN
META_GAP = 28
INLINE_FACE_D, INLINE_FACE_BORDER, INLINE_FACE_SHADOW = 84, 3, 3
INLINE_FACE_STEP = 78
COURSE_TITLE_SIZES = (80, 76, 72, 68, 64, 60, 56, 52, 48, 44, 40, 36)
COURSE_READING_SIZE = 64
COURSE_PHOTO_GAP = 28
COURSE_DATE_GAP = 20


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


@functools.cache
def _illustration_payload(rel_path: str, max_size: int) -> tuple[str, int, int] | None:
    """Load and size a static watercolor illustration once per process."""

    asset_path = _STATIC_DIR / rel_path.lstrip("/")
    if not asset_path.is_file():
        return None
    try:
        with Image.open(asset_path) as source:
            fitted = ImageOps.contain(
                ImageOps.exif_transpose(source).convert("RGBA"),
                (max_size, max_size),
                Image.Resampling.LANCZOS,
            )
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    out = io.BytesIO()
    fitted.save(out, format="PNG", compress_level=1)
    return _data_uri(out.getvalue(), "image/png"), fitted.width, fitted.height


def _events_motif_svg() -> SafeString:
    """Crisp calendar + event-type pill stack in the event-art language."""

    ink = INK
    svg = f"""
    <g transform="translate(82, 118)">
      <rect x="12" y="12" width="336" height="300" rx="28" fill="{ink}"/>
      <rect x="0" y="0" width="336" height="300" rx="28"
            fill="#ffffff" stroke="{ink}" stroke-width="5"/>
      <path d="M 0 28 Q 0 0 28 0 L 308 0 Q 336 0 336 28 L 336 74 L 0 74 Z" fill="#5a62c4"/>
      <line x1="0" y1="74" x2="336" y2="74" stroke="{ink}" stroke-width="5"/>
      <rect x="78" y="-18" width="22" height="44" rx="11"
            fill="#fdfaf3" stroke="{ink}" stroke-width="5"/>
      <rect x="236" y="-18" width="22" height="44" rx="11"
            fill="#fdfaf3" stroke="{ink}" stroke-width="5"/>
      <circle cx="72" cy="128" r="18" fill="#dfe2f7" stroke="{ink}" stroke-width="3.5"/>
      <circle cx="136" cy="128" r="18" fill="#dfe2f7" stroke="{ink}" stroke-width="3.5"/>
      <circle cx="200" cy="128" r="18" fill="#e2c67a" stroke="{ink}" stroke-width="3.5"/>
      <circle cx="264" cy="128" r="18" fill="#dfe2f7" stroke="{ink}" stroke-width="3.5"/>
      <circle cx="72" cy="188" r="18" fill="#2b7a35" stroke="{ink}" stroke-width="3.5"/>
      <circle cx="136" cy="188" r="18" fill="#dfe2f7" stroke="{ink}" stroke-width="3.5"/>
      <circle cx="200" cy="188" r="18" fill="#dfe2f7" stroke="{ink}" stroke-width="3.5"/>
      <circle cx="264" cy="188" r="18" fill="#b9bff0" stroke="{ink}" stroke-width="3.5"/>
      <g transform="translate(-14, 246)">
        <rect x="5" y="5" width="144" height="44" rx="22" fill="{ink}"/>
        <rect x="0" y="0" width="144" height="44" rx="22"
              fill="#b9bff0" stroke="{ink}" stroke-width="3.5"/>
        <text x="72" y="29" font-size="19" text-anchor="middle"
              letter-spacing="1.1" fill="{ink}">WEBINAR</text>
      </g>
      <g transform="translate(114, 294)">
        <rect x="5" y="5" width="154" height="44" rx="22" fill="{ink}"/>
        <rect x="0" y="0" width="154" height="44" rx="22"
              fill="#2b7a35" stroke="{ink}" stroke-width="3.5"/>
        <text x="77" y="29" font-size="19" text-anchor="middle"
              letter-spacing="1.1" fill="#ffffff">WORKSHOP</text>
      </g>
      <g transform="translate(212, 232)">
        <rect x="5" y="5" width="144" height="44" rx="22" fill="{ink}"/>
        <rect x="0" y="0" width="144" height="44" rx="22"
              fill="#e2c67a" stroke="{ink}" stroke-width="3.5"/>
        <text x="72" y="29" font-size="19" text-anchor="middle"
              letter-spacing="1.1" fill="{ink}">PODCAST</text>
      </g>
    </g>
    """
    return mark_safe(svg)  # noqa: S308 -- static SVG motif, no user input


def _blog_motif_svg() -> SafeString:
    """Crisp editorial article card motif in the event-art language."""

    ink = INK
    svg = f"""
    <g transform="translate(88, 108)">
      <rect x="12" y="12" width="330" height="360" rx="28" fill="{ink}"/>
      <rect x="0" y="0" width="330" height="360" rx="28"
            fill="#ffffff" stroke="{ink}" stroke-width="5"/>
      <path d="M 0 28 Q 0 0 28 0 L 302 0 Q 330 0 330 28 L 330 68 L 0 68 Z" fill="#b9bff0"/>
      <line x1="0" y1="68" x2="330" y2="68" stroke="{ink}" stroke-width="5"/>
      <circle cx="42" cy="34" r="9" fill="{ink}"/>
      <circle cx="72" cy="34" r="9" fill="#fdfaf3" stroke="{ink}" stroke-width="3"/>
      <circle cx="102" cy="34" r="9" fill="#fdfaf3" stroke="{ink}" stroke-width="3"/>
      <rect x="36" y="102" width="180" height="22" rx="11" fill="{ink}"/>
      <rect x="36" y="138" width="248" height="22" rx="11" fill="{ink}"/>
      <rect x="36" y="188" width="258" height="14" rx="7" fill="#dfe2f7"/>
      <rect x="36" y="216" width="236" height="14" rx="7" fill="#dfe2f7"/>
      <rect x="36" y="244" width="204" height="14" rx="7" fill="#dfe2f7"/>
      <g transform="translate(36, 286)">
        <rect x="4" y="4" width="130" height="42" rx="21" fill="{ink}"/>
        <rect x="0" y="0" width="130" height="42" rx="21"
              fill="#2b7a35" stroke="{ink}" stroke-width="3.5"/>
        <text x="65" y="28" font-size="18" text-anchor="middle"
              letter-spacing="1.0" fill="#ffffff">ARTICLE</text>
      </g>
    </g>
    """
    return mark_safe(svg)  # noqa: S308 -- static SVG motif, no user input


def _motif_svg(name: str) -> SafeString:
    if name == "events":
        return _events_motif_svg()
    if name == "blog":
        return _blog_motif_svg()
    return SafeString("")


def inline_face_step(count: int) -> int:
    """The x step between ``count`` overlapping strip portraits.

    Every instructor is drawn (owner, 2026-12-11: "all the instructors should
    be there"), so the strip never drops a face. It uses a small overlap
    while the row fits and tightens the overlap for longer rosters.
    """

    if count < 2:
        return INLINE_FACE_STEP
    fit = (COLUMN_W - INLINE_FACE_D - INLINE_FACE_SHADOW) // (count - 1)
    return min(INLINE_FACE_STEP, fit)


def _inline_photo_faces(card: SocialCard) -> list[_Face]:
    """Ringed portraits of every instructor with a real photo."""

    circles: list[bytes] = []
    for person in card.people:
        if person.load_photo is None:
            continue
        payload = person.load_photo()
        circle = circle_photo(payload, INLINE_FACE_D - 2 * INLINE_FACE_BORDER) if payload else None
        if circle:
            circles.append(circle)
    step = inline_face_step(len(circles))
    return [
        _Face(
            COLUMN_X + idx * step,
            0,
            INLINE_FACE_D,
            INLINE_FACE_SHADOW,
            INLINE_FACE_BORDER,
            "",
            0,
            _data_uri(circle, "image/png"),
        )
        for idx, circle in enumerate(circles)
    ]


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


def _title_height(size: int, lines: list[str]) -> float:
    return size + (len(lines) - 1) * size * TITLE_LEADING


def _title_lines(size: int, lines: list[str], top: float) -> list[dict[str, Any]]:
    first_baseline = top + size * 0.78
    return [
        {"y": round(first_baseline + index * size * TITLE_LEADING, 1), "text": line}
        for index, line in enumerate(lines)
    ]


def _course_title(title: str, available_height: float) -> tuple[int, list[str]]:
    # Prefer the number of lines the title needs at a comfortable reading size.
    # This keeps short titles together and avoids splitting medium titles just
    # to gain a few pixels of type size.
    preferred_lines, _ = wrap(title, COURSE_READING_SIZE, COLUMN_W, TITLE_MAX_LINES)
    for size in COURSE_TITLE_SIZES:
        lines, fits = wrap(title, size, COLUMN_W, len(preferred_lines))
        if (
            fits
            and _title_height(size, lines) <= available_height
            and all(text_width(line, size) <= COLUMN_W for line in lines)
        ):
            return size, lines
    size = COURSE_TITLE_SIZES[-1]
    room = max(1, int((available_height - size) // (size * TITLE_LEADING)) + 1)
    lines, _ = wrap(title, size, COLUMN_W, min(TITLE_MAX_LINES, room))
    return size, [ellipsize(line, size, COLUMN_W) for line in lines]


def _course_text(card: SocialCard, title: str, portraits: list[_Face]) -> dict[str, Any]:
    """Center the title and its actual supporting rows opposite the artwork."""

    portrait_height = INLINE_FACE_D + INLINE_FACE_SHADOW if portraits else 0
    portrait_row = COURSE_PHOTO_GAP + portrait_height if portraits else 0
    date_row = COURSE_DATE_GAP + DATE_FONT if card.date_line else 0
    content_height = BOTTOM_BASELINE - TITLE_TOP
    size, lines = _course_title(title, content_height - portrait_row - date_row)
    headline_height = _title_height(size, lines)
    stack_height = headline_height + portrait_row + date_row
    artwork_center = ILLUSTRATION_Y + ILLUSTRATION_SIZE / 2
    top = max(TITLE_TOP, min(artwork_center - stack_height / 2, BOTTOM_BASELINE - stack_height))
    portrait_top = round(top + headline_height + COURSE_PHOTO_GAP)
    date_top = top + headline_height + portrait_row + COURSE_DATE_GAP
    return {
        "inline_faces": [replace(face, y=portrait_top) for face in portraits],
        "title": {"x": COLUMN_X, "size": size, "lines": _title_lines(size, lines, top)},
        "names": {"x": COLUMN_X, "size": NAMES_FONT, "lines": []},
        "date": {
            "x": COLUMN_X,
            "size": DATE_FONT,
            "line": {
                "y": round(date_top + DATE_FONT * 0.78, 1),
                "text": ellipsize(card.date_line, DATE_FONT, COLUMN_W),
            }
            if card.date_line
            else None,
        },
    }


def _standard_text(card: SocialCard, title: str) -> dict[str, Any]:
    # Other social cards keep their title above an anchored names/date block.
    baseline = BOTTOM_BASELINE
    date_line: dict[str, Any] | None = None
    if card.date_line:
        date_line = {"y": baseline, "text": ellipsize(card.date_line, DATE_FONT, COLUMN_W)}
        baseline -= DATE_FONT + 16
    names, _ = wrap(card.names_line, NAMES_FONT, COLUMN_W, NAMES_MAX_LINES)
    name_lines = [
        {"y": baseline - (len(names) - index - 1) * NAMES_LEADING, "text": line}
        for index, line in enumerate(names)
    ]
    block_top = baseline - (len(names) - 1) * NAMES_LEADING - NAMES_FONT if names else baseline
    if not names and date_line:
        block_top = date_line["y"] - DATE_FONT
    title_bottom = block_top - META_GAP
    for size in TITLE_SIZES:
        lines, fits = wrap(title, size, COLUMN_W, TITLE_MAX_LINES)
        if fits and TITLE_TOP + _title_height(size, lines) <= title_bottom:
            break
    else:
        size = TITLE_SIZES[-1]
        room = max(1, int((title_bottom - TITLE_TOP - size) // (size * TITLE_LEADING)) + 1)
        lines, _ = wrap(title, size, COLUMN_W, min(TITLE_MAX_LINES, room))
    return {
        "inline_faces": [],
        "title": {"x": COLUMN_X, "size": size, "lines": _title_lines(size, lines, TITLE_TOP)},
        "names": {"x": COLUMN_X, "size": NAMES_FONT, "lines": name_lines},
        "date": {"x": COLUMN_X, "size": DATE_FONT, "line": date_line},
    }


def layout(card: SocialCard) -> dict:
    """The template context of ``card``: every position and line, precomputed."""

    palette = card.palette
    chip = card.chip.upper()
    tracking = PILL_TRACKING * PILL_FONT
    logo_w = round(LOGO_H * _LOGO_RATIO)
    chip_max = COLUMN_W - logo_w - 40 - 2 * PILL_PAD
    chip = ellipsize(chip, PILL_FONT, chip_max, PILL_TRACKING)
    pill_w = round(text_width(chip, PILL_FONT, PILL_TRACKING) - tracking + 2 * PILL_PAD)

    illustration_ctx: dict[str, Any] | None = None
    motif_svg = SafeString("")
    faces: list[_Face] = []

    if card.illustration:
        loaded = _illustration_payload(card.illustration, ILLUSTRATION_SIZE)
        if loaded is not None:
            uri, w, h = loaded
            illustration_ctx = {
                "uri": uri,
                "x": round(ILLUSTRATION_X + (ILLUSTRATION_SIZE - w) / 2),
                "y": round(ILLUSTRATION_Y + (ILLUSTRATION_SIZE - h) / 2),
                "w": w,
                "h": h,
            }
    if illustration_ctx is None:
        if card.motif:
            motif_svg = _motif_svg(card.motif)
        elif card.kind == "article":
            # Articles use author portraits only when at least one real photo
            # exists; otherwise show the editorial motif instead of initials.
            candidate_faces = _faces(card) if card.people else []
            if any(face.photo_uri for face in candidate_faces):
                faces = [face for face in candidate_faces if face.photo_uri]
                if len(faces) != len(candidate_faces):
                    # Re-slot only the people with photos so there is no gap.
                    photo_people = tuple(
                        p
                        for p, f in zip(card.people[:4], candidate_faces, strict=True)
                        if f.photo_uri
                    )
                    faces = _faces(
                        SocialCard(
                            kind=card.kind,
                            chip=card.chip,
                            title=card.title,
                            people=photo_people,
                        )
                    )
            else:
                motif_svg = _blog_motif_svg()
        elif card.kind == "series" and not card.people:
            motif_svg = _events_motif_svg()
        elif not card.photos_only:
            # A photographs-only card has no stand-in faces to fall back on.
            faces = _faces(card)

    title = card.title.strip() or "DataTalks.Club"
    text = (
        _course_text(card, title, _inline_photo_faces(card))
        if card.photos_only
        else _standard_text(card, title)
    )

    return {
        "width": WIDTH,
        "height": HEIGHT,
        "ink": INK,
        "palette": palette,
        "font_family": FONT_FAMILY,
        "show_blob": illustration_ctx is None,
        "illustration": illustration_ctx,
        "motif_svg": motif_svg,
        "faces": faces,
        **text,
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
    if card.kind == "person":
        from content.person_social import render_person_social_card

        portrait = (
            card.people[0].load_photo()
            if card.people and card.people[0].load_photo is not None
            else None
        )
        png = render_person_social_card(
            name=card.title,
            role=card.people_line,
            portrait=portrait,
        )
        return Rendered(png=png, render_ms=round((time.perf_counter() - started) * 1000))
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
