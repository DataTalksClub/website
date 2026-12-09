"""Cut the small worksheet crop each /resources/<slug> page shows.

Every worksheet in a content checkout (``downloads/<slug>.yaml`` in
DataTalksClub/content) is checked by the sync parser and drawn by the very
code that serves the PDF (``content.download_documents``).  Its first page is
rasterised with ``pdftoppm`` and the first module card -- found by the card's
green left rule -- is cut out and saved as
``accounts/static/accounts/resources/<slug>.webp``.  Only that one card is
published, never the whole document (the PDF stays behind the form).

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
#: Raster resolution, and the published crop's width in pixels (about 1.5x
#: the reading column it is shown in).
DPI = 200
WIDTH = 1040
PADDING = 14
MIN_RULE_PX = 150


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
                ["pdftoppm", "-r", str(DPI), "-f", "1", "-l", "1", "-png", str(pdf), f"{scratch}/page"],
                check=True,
            )
            page = next(Path(scratch).glob("page*.png"))
            with Image.open(page) as image:
                crop = image.convert("RGB").crop(_first_card_box(image))
        if crop.width > WIDTH:
            crop = crop.resize((WIDTH, round(crop.height * WIDTH / crop.width)), Image.LANCZOS)
        target = output / f"{source.stem}.webp"
        crop.save(target, "WEBP", quality=82, method=6)
        written.append(target)
        print(f"{target.relative_to(ROOT)} {crop.width}x{crop.height}")
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--content", type=Path, required=True, help="a DataTalksClub/content checkout")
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
