from django import template
from django.utils.html import format_html
from django.utils.safestring import SafeString

from core.seo import validated_canonical_url

register = template.Library()


@register.simple_tag
def canonical_link(value: object) -> SafeString:
    canonical = validated_canonical_url(value)
    if not canonical:
        return SafeString("")
    return format_html('<link rel="canonical" href="{}">', canonical)


#: The branded 1200 x 630 card every public page falls back to when it has no
#: picture of its own (the wiki's social card, served by the site itself).
DEFAULT_SOCIAL_IMAGE_PATH = "/wiki/assets/og-default.png"


def social_image_url(value: object) -> str:
    """An absolute https link-preview image URL; the branded default when empty."""

    from core.runtime_config import get_str_setting

    origin = get_str_setting("site.origin.canonical").rstrip("/")
    text = str(value or "").strip()
    if not text:
        text = DEFAULT_SOCIAL_IMAGE_PATH
    if text.startswith("/"):
        return f"{origin}{text}"
    return text


@register.simple_tag
def social_image(value: object = "", alt: str = "", width: int = 0, height: int = 0) -> SafeString:
    """The link-preview image tags every public page carries.

    Emits ``twitter:card=summary_large_image``, ``og:image`` and
    ``twitter:image``.  A page with no picture of its own gets the branded
    default, so no public page is ever without a preview image.
    """

    url = social_image_url(value)
    parts = [
        SafeString('<meta name="twitter:card" content="summary_large_image">'),
        format_html('<meta property="og:image" content="{}">', url),
    ]
    if width and height:
        parts.append(format_html('<meta property="og:image:width" content="{}">', width))
        parts.append(format_html('<meta property="og:image:height" content="{}">', height))
    elif not str(value or "").strip():
        parts.append(SafeString('<meta property="og:image:width" content="1200">'))
        parts.append(SafeString('<meta property="og:image:height" content="630">'))
    if alt:
        parts.append(format_html('<meta property="og:image:alt" content="{}">', alt))
    parts.append(format_html('<meta name="twitter:image" content="{}">', url))
    return SafeString("\n    ".join(parts))
