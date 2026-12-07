"""`srcset`/`sizes` for a body illustration (content/media_variants.py).

``{% responsive_image section.src section.width section.height as responsive %}``
gives ``responsive.srcset`` (empty when the image has no smaller variant) and
``responsive.sizes``: the width the reading column draws it at.  Article
figures are held to ``FIGURE_MAX_HEIGHT_PX`` tall and the column's
``--reading-width`` wide (templates/public/article_detail.html), so a wide
screenshot is drawn at ``min(column, 320px * width / height)``; the browser
picks the smallest variant that covers that at its pixel density.
"""

from __future__ import annotations

from django import template

from content import media_variants

register = template.Library()

#: `.article-body.prose-reading img { max-height: 20rem }` and `--reading-width: 44rem`.
FIGURE_MAX_HEIGHT_PX = 320
READING_WIDTH_PX = 704
#: The phone column: the viewport less the shell gutter on both sides.
PHONE_COLUMN = "calc(100vw - 2rem)"


@register.simple_tag
def responsive_image(src: str, width: int, height: int) -> dict[str, str]:
    srcset = media_variants.srcset(src, width or 0)
    if not srcset or not height:
        return {"srcset": "", "sizes": ""}
    drawn = min(READING_WIDTH_PX, round(FIGURE_MAX_HEIGHT_PX * width / height))
    return {"srcset": srcset, "sizes": f"min({PHONE_COLUMN}, {drawn}px)"}


@register.simple_tag
def small_image(src: str, display_width: int, sizes: str = "") -> dict[str, str]:
    return media_variants.small_image(src, display_width, sizes=sizes)
