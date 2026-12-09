"""Cut the small worksheet crop each /resources/<slug> page shows.

Every worksheet in a content checkout (``downloads/<slug>.yaml`` in
DataTalksClub/content) is checked by the sync parser and drawn by the very
code that serves the PDF (``content.download_documents``).  Its first page is
rasterised with ``pdftoppm``, the first module card is found by the card's
green left rule, and one small detail of it -- the module's title and
subtitle, the "Ready when" label and its first check (:func:`detail_box`) --
is saved as ``accounts/static/accounts/resources/<slug>.webp``.  Only that
detail is published, never a whole module or the document (the PDF stays
behind the form).  The Data Engineering detail (its Workflow Orchestration
module) was cut by hand from the owner's refreshed PDF; regenerate it only
together with that document.

Run it again whenever a worksheet's first module changes::

    uv run python scripts/build_resource_samples.py --content ~/git/content

Needs ``pdftoppm`` (poppler-utils).
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "accounts" / "static" / "accounts" / "resources"
#: Raster resolution, and the width the module card is normalised to before
#: the detail is cut from it.
DPI = 200
WIDTH = 1040
PADDING = 14
MIN_RULE_PX = 150
#: The published detail's scale against the 1040px card: the type size of the
#: hand-cut Data Engineering detail, so every resource's crop reads alike.
DETAIL_SCALE = 0.8
#: The widest the detail may be, inside the card's left column (its right
#: column, the mini task, starts just past this).
DETAIL_MAX_RIGHT = 598
DETAIL_TOP_SPACE = 18
DARK = 150
#: A word gap: this many columns with no pixel darker than GAP_LIGHT.
GAP_PX = 4
GAP_LIGHT = 215


def _is_rule_green(pixel: tuple[int, ...]) -> bool:
    red, green, blue = pixel[:3]
    return green > 90 and green - red > 40 and green - blue > 25


def _right_edge(pixels, width: int, y: int) -> int:
    """The last non-white column on row ``y``: the card's right border."""

    for x in range(width - 1, -1, -1):
        if min(pixels[x, y][:3]) < 235:
            return x
    return width - 1


def _first_card_box(image) -> tuple[int, int, int, int]:
    """The first module card: from its green left rule to its right border."""

    rgb = image.convert("RGB")
    width, height = rgb.size
    pixels = rgb.load()
    for x in range(width // 4):
        run_start = None
        for y in range(height):
            if _is_rule_green(pixels[x, y]):
                if run_start is None:
                    run_start = y
            elif run_start is not None:
                if y - run_start >= MIN_RULE_PX:
                    left = max(0, x - PADDING)
                    edge = _right_edge(pixels, width, (run_start + y) // 2)
                    right = min(width, edge + 1 + PADDING)
                    return left, max(0, run_start - PADDING), right, min(height, y + PADDING)
                run_start = None
    raise SystemExit("no module card found on the first page")


def _text_rows(pixels, left: int, right: int, top: int, bottom: int) -> list[tuple[int, int]]:
    """The runs of rows holding dark (text) pixels between ``left`` and ``right``."""

    rows: list[tuple[int, int]] = []
    start = None
    for y in range(top, bottom):
        dark = any(min(pixels[x, y][:3]) < DARK for x in range(left, right))
        if dark and start is None:
            start = y
        elif not dark and start is not None:
            rows.append((start, y))
            start = None
    if start is not None:
        rows.append((start, bottom))
    return rows


def _word_gap(pixels, right: int, floor: int, top: int, bottom: int) -> int | None:
    """The rightmost x <= ``right`` ending a clear strip through rows top..bottom."""

    for x in range(right, floor, -1):
        if all(
            min(pixels[column, y][:3]) >= GAP_LIGHT
            for column in range(x - GAP_PX, x)
            for y in range(top, bottom)
        ):
            return x - 2
    return None


def detail_box(card) -> tuple[tuple[int, int, int, int], int, tuple[int, int, int, int] | None]:
    """One detail of a 1040px card: title, subtitle, "Ready when", first check.

    Returns the box, how many rows of the header band's colour to add above it
    (the "Module N" kicker is left out, so the title gets its own space), and
    the part of the subtitle line past its last whole word that the box would
    cut through (painted over with the band's colour), or ``None``.
    """

    rgb = card.convert("RGB")
    width, height = rgb.size
    pixels = rgb.load()
    left = next(x for x in range(width // 8) if _is_rule_green(pixels[x, height // 4]))
    rows = _text_rows(pixels, left + 14, DETAIL_MAX_RIGHT, 0, height)
    checkbox_rows = _text_rows(pixels, left + 16, left + 42, 0, height)
    # kicker, title, subtitle, "Ready when", then the first check's lines up to
    # the second check's box.
    kicker, title, subtitle, ready = rows[:4]
    later_boxes = [row for row in checkbox_rows if row[0] > ready[1]]
    next_box = later_boxes[1][0] if len(later_boxes) > 1 else height
    first_check_end = max(end for start, end in rows if ready[1] <= start < next_box)
    top = kicker[1] + 2
    bottom = min(height, first_check_end + 6)
    # The title and the check sit inside the left column; a long subtitle
    # runs on under the status boxes, so it ends at its last whole word.
    right = _word_gap(pixels, DETAIL_MAX_RIGHT, width // 3, title[0], title[1]) or DETAIL_MAX_RIGHT
    right = min(right, _word_gap(pixels, right, width // 3, ready[0], bottom) or right)
    mask = None
    if _word_gap(pixels, right, right - GAP_PX - 1, subtitle[0], subtitle[1]) is None:
        cut = _word_gap(pixels, right, width // 3, subtitle[0], subtitle[1])
        if cut is not None:
            mask = (cut, subtitle[0] - 2, right, subtitle[1] + 2)
    space = max(0, DETAIL_TOP_SPACE - (title[0] - top))
    return (left, top, right, bottom), space, mask


def detail_crop(card):
    """The published detail of a 1040px card, at :data:`DETAIL_SCALE`."""

    from PIL import Image, ImageDraw

    box, space, mask = detail_box(card)
    rgb = card.convert("RGB")
    band = rgb.getpixel(((box[0] + box[2]) // 2, box[1]))
    if mask is not None:
        ImageDraw.Draw(rgb).rectangle((mask[0], mask[1], mask[2], mask[3]), fill=band)
    piece = rgb.crop(box)
    if space:
        padded = Image.new("RGB", (piece.width, piece.height + space), band)
        padded.paste(piece, (0, space))
        # The green rule runs the full height, as on the card.
        padded.paste(piece.crop((0, 0, 8, 1)).resize((8, space)), (0, 0))
        piece = padded
    size = (round(piece.width * DETAIL_SCALE), round(piece.height * DETAIL_SCALE))
    return piece.resize(size, Image.Resampling.LANCZOS)


def build(content: Path, output: Path) -> list[Path]:
    import yaml
    from PIL import Image

    from content import download_documents
    from content.sync_parsers.downloads import worksheet_record

    output.mkdir(parents=True, exist_ok=True)
    written = []
    for source in sorted((content / "downloads").glob("*.yaml")):
        record = worksheet_record(
            yaml.safe_load(source.read_text(encoding="utf-8")),
            slug=source.stem,
            source_path=f"downloads/{source.name}",
        )
        with tempfile.TemporaryDirectory() as scratch:
            pdf = Path(scratch) / "sheet.pdf"
            pdf.write_bytes(download_documents.worksheet(record))
            subprocess.run(
                [
                    "pdftoppm",
                    "-r",
                    str(DPI),
                    "-f",
                    "1",
                    "-l",
                    "1",
                    "-png",
                    str(pdf),
                    f"{scratch}/page",
                ],
                check=True,
            )
            page = next(Path(scratch).glob("page*.png"))
            with Image.open(page) as image:
                crop = image.convert("RGB").crop(_first_card_box(image))
        if crop.width != WIDTH:
            crop = crop.resize(
                (WIDTH, round(crop.height * WIDTH / crop.width)), Image.Resampling.LANCZOS
            )
        crop = detail_crop(crop)
        target = output / f"{source.stem}.webp"
        crop.save(target, "WEBP", quality=82, method=6)
        written.append(target)
        print(f"{target.relative_to(ROOT)} {crop.width}x{crop.height}")
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--content", type=Path, required=True, help="a DataTalksClub/content checkout"
    )
    parser.add_argument("--output", type=Path, default=OUTPUT)
    args = parser.parse_args(argv)
    sys.path.insert(0, str(ROOT))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "website.settings.test")
    import django

    django.setup()
    build(args.content.expanduser(), args.output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
