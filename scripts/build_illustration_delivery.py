"""Generate responsive lossy WebP delivery variants from lossless illustration masters.

Canonical lossless VP8L masters live in ``core/static/core/illustrations/*.webp``
and are never modified by this script. Delivery variants are written to
``core/static/core/illustrations/delivery/<stem>-<width>w.webp`` using the
designer-approved encoding contract (AC1, intake 1116af4c):

- RGB quality >= 85 (default 85)
- Lossless alpha channel (alpha_quality=100)
- WebP encoder effort method=6
- Direct LANCZOS downscale from lossless RGBA master (never upscaled)
- Width ladder: 320, 480, 768, 1024 (clamped to <= native width, deduplicated)
"""

from __future__ import annotations

import argparse
from pathlib import Path

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[1]
ILLUSTRATION_DIR = REPO_ROOT / "core/static/core/illustrations"
DELIVERY_DIR = ILLUSTRATION_DIR / "delivery"

DELIVERY_WIDTHS: tuple[int, ...] = (320, 480, 768, 1024)
MIN_DELIVERY_QUALITY = 85
DEFAULT_DELIVERY_QUALITY = 85
DELIVERY_ALPHA_QUALITY = 100
DELIVERY_METHOD = 6


def target_widths_for(native_width: int) -> tuple[int, ...]:
    """Return sorted unique delivery widths for a master of ``native_width``."""
    return tuple(sorted({min(width, native_width) for width in DELIVERY_WIDTHS}))


def master_paths(illustration_dir: Path = ILLUSTRATION_DIR) -> list[Path]:
    """Return sorted canonical lossless WebP masters (non-recursive)."""
    return sorted(
        path for path in illustration_dir.glob("*.webp") if not path.name.startswith("home-simple-")
    )


def build_delivery_variants(
    illustration_dir: Path = ILLUSTRATION_DIR,
    delivery_dir: Path = DELIVERY_DIR,
    quality: int = DEFAULT_DELIVERY_QUALITY,
) -> tuple[int, int, int]:
    """Generate delivery variants for all masters.

    Returns ``(master_count, variant_count, total_delivery_bytes)``.
    """
    if quality < MIN_DELIVERY_QUALITY:
        raise ValueError(
            f"Delivery quality {quality} is below the designer floor of {MIN_DELIVERY_QUALITY}."
        )

    masters = master_paths(illustration_dir)
    if not masters:
        raise FileNotFoundError(f"No illustration masters found in {illustration_dir}")

    delivery_dir.mkdir(parents=True, exist_ok=True)
    expected_files: set[Path] = set()
    total_delivery_bytes = 0
    variant_count = 0

    for master in masters:
        with Image.open(master) as img:
            rgba = img.convert("RGBA")
            native_w, native_h = rgba.size

            for width in target_widths_for(native_w):
                if width == native_w:
                    resized = rgba
                else:
                    height = round(native_h * width / native_w)
                    resized = rgba.resize((width, height), Image.Resampling.LANCZOS)

                out_path = delivery_dir / f"{master.stem}-{width}w.webp"
                tmp_path = delivery_dir / f".{master.stem}-{width}w.webp.tmp"
                resized.save(
                    tmp_path,
                    format="WEBP",
                    lossless=False,
                    quality=quality,
                    alpha_quality=DELIVERY_ALPHA_QUALITY,
                    method=DELIVERY_METHOD,
                )
                tmp_path.replace(out_path)
                expected_files.add(out_path)
                total_delivery_bytes += out_path.stat().st_size
                variant_count += 1

    # Remove stale delivery files whose master no longer exists.
    for existing in delivery_dir.glob("*.webp"):
        if existing not in expected_files:
            existing.unlink()

    return len(masters), variant_count, total_delivery_bytes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--quality",
        type=int,
        default=DEFAULT_DELIVERY_QUALITY,
        help=(
            f"Lossy WebP RGB quality (minimum {MIN_DELIVERY_QUALITY}, "
            f"default {DEFAULT_DELIVERY_QUALITY})."
        ),
    )
    args = parser.parse_args()

    master_count, variant_count, total_bytes = build_delivery_variants(quality=args.quality)
    master_bytes = sum(p.stat().st_size for p in master_paths())
    print(
        f"Generated {variant_count} delivery variants from {master_count} lossless masters "
        f"(masters: {master_bytes / 1024 / 1024:.2f} MB; "
        f"all 4 delivery tiers combined: {total_bytes / 1024 / 1024:.2f} MB; "
        f"quality={args.quality}, alpha_quality={DELIVERY_ALPHA_QUALITY}, "
        f"method={DELIVERY_METHOD})."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
