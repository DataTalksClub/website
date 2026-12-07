"""A 1200 x 630 link-preview card made from any picture.

Event banners are 1000 x 1000 and podcast covers are 940 x 550, below the
1200 x 630 bar link-preview scrapers (Slackbot, Twitterbot, Facebook, LinkedIn)
want.  This lays the whole picture on a 1200 x 630 canvas, uncropped, over a
blurred, darkened copy of itself that fills the sides, so the preview keeps the
picture exactly as designed and never shows a letterbox bar.
"""

from __future__ import annotations

import io

from PIL import Image, ImageFilter

WIDTH = 1200
HEIGHT = 630


class SocialCardError(ValueError):
    """The source bytes are not an image that can be composed."""


def compose_social_card(source: bytes) -> bytes:
    """Return a 1200 x 630 PNG showing ``source`` whole over its own blurred backdrop."""

    try:
        picture = Image.open(io.BytesIO(source))
        picture.load()
    except (OSError, ValueError) as exc:  # Pillow raises OSError for bad data
        raise SocialCardError("not a readable image") from exc
    picture = picture.convert("RGB")

    scale_cover = max(WIDTH / picture.width, HEIGHT / picture.height)
    cover = picture.resize(
        (round(picture.width * scale_cover), round(picture.height * scale_cover)),
        Image.Resampling.LANCZOS,
    )
    left = (cover.width - WIDTH) // 2
    top = (cover.height - HEIGHT) // 2
    canvas = cover.crop((left, top, left + WIDTH, top + HEIGHT))
    canvas = canvas.filter(ImageFilter.GaussianBlur(radius=36))
    canvas = Image.blend(canvas, Image.new("RGB", canvas.size, (24, 26, 44)), 0.35)

    scale_fit = min(WIDTH / picture.width, HEIGHT / picture.height)
    fitted = picture.resize(
        (round(picture.width * scale_fit), round(picture.height * scale_fit)),
        Image.Resampling.LANCZOS,
    )
    canvas.paste(fitted, ((WIDTH - fitted.width) // 2, (HEIGHT - fitted.height) // 2))

    buffer = io.BytesIO()
    canvas.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue()
