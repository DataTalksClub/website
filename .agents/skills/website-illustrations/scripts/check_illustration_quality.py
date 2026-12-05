# /// script
# requires-python = ">=3.13"
# dependencies = ["pillow==12.3.0", "numpy>=2.0"]
# ///
"""Detect lossy WebP, chroma spill, compression-like fill noise, and green hue drift."""

import argparse
import sys
from pathlib import Path

import numpy as np
from PIL import Image


def inspect_webp(path: Path) -> list[str]:
    issues: list[str] = []
    raw = path.read_bytes()
    if len(raw) < 16 or raw[:4] != b"RIFF" or raw[8:12] != b"WEBP":
        return [f"{path.name}: not a valid WebP file"]
    chunk = raw[12:16].decode("ascii", "replace")
    if chunk != "VP8L":
        issues.append(f"{path.name}: expected lossless VP8L WebP, found {chunk!r}")

    with Image.open(path) as img:
        im = np.array(img.convert("RGBA"))

    r = im[:, :, 0].astype(int)
    g = im[:, :, 1].astype(int)
    b = im[:, :, 2].astype(int)
    a = im[:, :, 3]

    magenta_spill = int(((a > 10) & (r > 180) & (b > 180) & (g < 100)).sum())
    if magenta_spill > 0:
        issues.append(f"{path.name}: {magenta_spill} pixels with magenta chroma spill")

    green_mask = (a > 240) & ((g - r) > 25) & ((g - b) > 25)
    if green_mask.sum() > 200:
        eroded = (
            green_mask[2:-2, 2:-2]
            & green_mask[:-4, 2:-2]
            & green_mask[4:, 2:-2]
            & green_mask[2:-2, :-4]
            & green_mask[2:-2, 4:]
        )
        pts = im[2:-2, 2:-2][eroded][:, :3].astype(float)
        if len(pts) > 50:
            grn_std = float(np.mean(np.std(pts, axis=0)))
            rb_diff = pts[:, 0] - pts[:, 2]
            hue_range = float(np.percentile(rb_diff, 95) - np.percentile(rb_diff, 5))
            if grn_std > 13.0:
                issues.append(
                    f"{path.name}: noisy/blotchy green fill (interior RGB std={grn_std:.1f} > 13.0)"
                )
            if hue_range > 30.0:
                issues.append(
                    f"{path.name}: inconsistent green hue across elements (R-B p95-p5={hue_range:.1f} > 30.0)"
                )

    # Light-mode illustrations must use crisp neutral white (#ffffff) for heads,
    # whiteboards, and cards — never warm cream (#f4f1ea), which is dark-mode only.
    if not path.name.endswith("-dark.webp"):
        white_mask = (
            (a > 245)
            & (r > 230)
            & (g > 225)
            & (b > 205)
            & (np.abs(r - g) < 12)
            & ((r - b) > -8)
        )
        if white_mask.sum() > 200:
            eroded_w = (
                white_mask[2:-2, 2:-2]
                & white_mask[:-4, 2:-2]
                & white_mask[4:, 2:-2]
                & white_mask[2:-2, :-4]
                & white_mask[2:-2, 4:]
            )
            wpts = im[2:-2, 2:-2][eroded_w][:, :3].astype(float)
            if len(wpts) > 200:
                rb_w = wpts[:, 0] - wpts[:, 2]
                med_rb = float(np.median(rb_w))
                p90_rb = float(np.percentile(rb_w, 90))
                if med_rb > 4.0 or p90_rb > 6.0:
                    issues.append(
                        f"{path.name}: warm/yellowish tint on light-mode white fills "
                        f"(median R-B={med_rb:.1f}, p90 R-B={p90_rb:.1f}; expected crisp #ffffff)"
                    )

    return issues


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "target",
        nargs="?",
        type=Path,
        default=Path("core/static/core/illustrations"),
        help="Illustration directory or single .webp file to check",
    )
    args = parser.parse_args()
    paths = [args.target] if args.target.is_file() else sorted(args.target.glob("*.webp"))
    paths = [p for p in paths if not p.name.startswith("home-simple-")]
    if not paths:
        print(f"No .webp files found at {args.target}", file=sys.stderr)
        return 2

    all_issues: list[str] = []
    for path in paths:
        all_issues.extend(inspect_webp(path))

    if all_issues:
        for issue in all_issues:
            print(f"FAIL: {issue}")
        return 1

    print(f"OK: {len(paths)} illustration WebP files passed lossless, chroma-spill, fill-noise, and green-hue checks.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
