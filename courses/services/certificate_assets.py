"""Compact Banner Generator certificate files before they are served or stored."""

import io
import logging

from PIL import Image
from pypdf import PdfWriter
from pypdf.errors import PdfReadError

from courses.models.certificate import COHORT_BANNER_TEMPLATE

PDF_TARGET_BYTES = 250_000
PNG_TARGET_BYTES = 300_000
PREVIEW_WIDTH = 1200
PDF_TEXTURE_WIDTH = 1440
logger = logging.getLogger(__name__)


def compact_render(template_name: str, fmt: str, content: bytes) -> bytes:
    if template_name != COHORT_BANNER_TEMPLATE:
        return content
    try:
        if fmt == "pdf" and len(content) > PDF_TARGET_BYTES:
            return _compact_cohort_pdf(content)
        if fmt == "png" and len(content) > PNG_TARGET_BYTES:
            return _compact_png(content)
    except (OSError, ValueError, PdfReadError, NotImplementedError) as error:
        logger.warning("Could not compact certificate %s (%s)", fmt, type(error).__name__)
    return content


def _compact_cohort_pdf(content: bytes) -> bytes:
    writer = PdfWriter(clone_from=io.BytesIO(content))
    changed = False
    for page in writer.pages:
        for asset in page.images:
            image = asset.image
            if image is None or image.mode != "RGBA" or image.width <= PDF_TEXTURE_WIDTH:
                continue
            alpha_counts = image.getchannel("A").histogram()
            if image.width * image.height not in alpha_counts[:33]:
                continue
            # The cohort template paints its translucent paper texture over white.
            # Re-encode just that image stream. Text, links and the QR remain vector.
            paper = Image.new("RGBA", image.size, "white")
            texture = Image.alpha_composite(paper, image).convert("RGB")
            texture.thumbnail((PDF_TEXTURE_WIDTH, image.height), Image.Resampling.LANCZOS)
            asset.replace(texture, quality=82, optimize=True)
            changed = True
    if not changed:
        return content
    output = io.BytesIO()
    writer.write(output)
    compact = output.getvalue()
    return compact if len(compact) < len(content) else content


def _compact_png(content: bytes) -> bytes:
    with Image.open(io.BytesIO(content)) as source:
        preview = source.convert("RGB")
    preview.thumbnail((PREVIEW_WIDTH, preview.height), Image.Resampling.LANCZOS)
    # Reserve near-white gray levels for the subtle paper texture. The adaptive
    # portion of the palette covers text, branding, signatures and the QR.
    paper_colors = [(shade, shade, shade) for shade in range(225, 256, 4)]
    palette_colors = 256 - len(paper_colors)
    adaptive = preview.quantize(colors=palette_colors, method=Image.Quantize.FASTOCTREE)
    palette = Image.new("P", (1, 1))
    neutral = [channel for color in paper_colors for channel in color]
    adaptive_colors = adaptive.getpalette()
    assert adaptive_colors is not None
    palette.putpalette(neutral + adaptive_colors[: palette_colors * 3])
    output = io.BytesIO()
    preview.quantize(palette=palette, dither=Image.Dither.NONE).save(output, "PNG", optimize=True)
    compact = output.getvalue()
    return compact if len(compact) < len(content) else content
