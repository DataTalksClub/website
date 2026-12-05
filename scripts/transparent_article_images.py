"""List article images with a transparent background.

Article bodies are drawn on the dark band in the dark theme, so a transparent
PNG in dark ink (the data-roles stick figures) vanished there.  The article
template now puts every body image on a light plate; this report names the
images that depended on it, so an editor can decide whether any source file
should get its own background.

Read-only: it walks a DataTalksClub/content checkout's ``articles/**/*.md``,
resolves each image reference (Markdown ``![](...)`` or HTML ``<img src>``)
against the checkout, and reports raster images with a meaningful share of
transparent pixels, plus every SVG (a vector drawing has no ground of its own
unless it paints one).

    uv run --frozen python scripts/transparent_article_images.py ~/git/content
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

IMAGE_REFERENCE = re.compile(
    r"!\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)"
    r"|<img\b[^>]*?\bsrc=[\"']([^\"']+)[\"']",
    re.IGNORECASE,
)
RASTER_SUFFIXES = {".png", ".webp", ".gif"}
#: A pixel counts as transparent below this alpha (0-255).
ALPHA_THRESHOLD = 250
#: Share of transparent pixels that makes an image depend on the page ground.
MIN_TRANSPARENT_SHARE = 0.01


@dataclass(frozen=True)
class TransparentImage:
    article: str
    image: str
    transparent_share: float | None  # None for SVG


def image_references(markdown: str) -> list[str]:
    references = []
    for match in IMAGE_REFERENCE.finditer(markdown):
        reference = match.group(1) or match.group(2)
        if reference and reference not in references:
            references.append(reference)
    return references


def resolve(content_root: Path, article: Path, reference: str) -> Path | None:
    if re.match(r"^[a-z]+:", reference, re.IGNORECASE):
        return None  # external URL or data: URI
    reference = reference.split("#", 1)[0].split("?", 1)[0]
    if reference.startswith("/"):
        candidate = content_root / reference.lstrip("/")
    else:
        candidate = article.parent / reference
    return candidate if candidate.is_file() else None


def transparent_share(path: Path) -> float:
    with Image.open(path) as opened:
        image: Image.Image = opened
        if image.mode == "P" and "transparency" in image.info:
            image = image.convert("RGBA")
        if "A" not in image.getbands():
            return 0.0
        alpha = image.getchannel("A")
        histogram = alpha.histogram()
        transparent = sum(histogram[:ALPHA_THRESHOLD])
        return transparent / max(1, alpha.width * alpha.height)


def scan(content_root: Path) -> list[TransparentImage]:
    found: list[TransparentImage] = []
    seen: set[tuple[str, Path]] = set()
    for article in sorted((content_root / "articles").rglob("*.md")):
        slug = str(article.relative_to(content_root))
        for reference in image_references(article.read_text(encoding="utf-8")):
            path = resolve(content_root, article, reference)
            if path is None or (slug, path) in seen:
                continue
            seen.add((slug, path))
            suffix = path.suffix.lower()
            image = str(path.relative_to(content_root))
            if suffix == ".svg":
                found.append(TransparentImage(slug, image, None))
            elif suffix in RASTER_SUFFIXES:
                share = transparent_share(path)
                if share >= MIN_TRANSPARENT_SHARE:
                    found.append(TransparentImage(slug, image, share))
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("content_root", type=Path, help="DataTalksClub/content checkout")
    arguments = parser.parse_args(argv)
    root = arguments.content_root.expanduser().resolve()
    if not (root / "articles").is_dir():
        parser.error(f"{root} has no articles/ directory")
    results = scan(root)
    for item in results:
        share = "svg" if item.transparent_share is None else f"{item.transparent_share:.0%}"
        print(f"{share:>5}  {item.article}  {item.image}")
    print(f"{len(results)} transparent image reference(s)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
