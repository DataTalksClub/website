import re
from urllib.parse import urlsplit

from django import template
from django.template import Context
from django.utils.html import format_html
from django.utils.safestring import SafeString

from core.seo import validated_canonical_url

register = template.Library()


@register.filter
def page_path(value: str) -> str:
    """Format a stored page path as a canonical browser link."""
    return value.rstrip("/") or "/"


@register.simple_tag
def canonical_link(value: object) -> SafeString:
    canonical = validated_canonical_url(value)
    if not canonical:
        return SafeString("")
    return format_html('<link rel="canonical" href="{}">', canonical)


#: An in-app social card URL (``content.social_images``): ``.../social/<digest>.png``,
#: always 1200 x 630.
_IN_APP_CARD = re.compile(r"/social/(?:[a-z]+/)?[0-9a-f]{20}\.png$")


def _origin(canonical_url: object) -> str:
    """The site origin, read off the page's own canonical URL (no settings read)."""

    parts = urlsplit(str(canonical_url or ""))
    if parts.scheme in {"http", "https"} and parts.netloc:
        return f"{parts.scheme}://{parts.netloc}"
    from core.runtime_config import get_str_setting

    return get_str_setting("site.origin.canonical").rstrip("/")


def default_social_image_path() -> str:
    """The site's default card: the in-app home card, named by its digest.

    A page card reads no database, so this costs a page no query.
    """

    from content.social_images.subjects import image_path, page_card

    card = page_card("home")
    assert card is not None
    return image_path("page", "home", card.digest())


def social_image_url(value: object, canonical_url: object = "") -> str:
    """An absolute https link-preview image URL; the in-app home card when empty."""

    text = str(value or "").strip() or default_social_image_path()
    if text.startswith("/"):
        return f"{_origin(canonical_url)}{text}"
    return text


@register.simple_tag(takes_context=True)
def social_image(
    context: Context, value: object = "", alt: str = "", width: int = 0, height: int = 0
) -> SafeString:
    """The link-preview image tags every public page carries.

    Emits ``twitter:card=summary_large_image``, ``og:image`` and
    ``twitter:image``.  A page with no picture of its own gets the branded
    default, so no public page is ever without a preview image.
    """

    url = social_image_url(value, context.get("canonical_url"))
    parts = [
        SafeString('<meta name="twitter:card" content="summary_large_image">'),
        format_html('<meta property="og:image" content="{}">', url),
    ]
    if width and height:
        parts.append(format_html('<meta property="og:image:width" content="{}">', width))
        parts.append(format_html('<meta property="og:image:height" content="{}">', height))
    elif _IN_APP_CARD.search(url):
        parts.append(SafeString('<meta property="og:image:type" content="image/png">'))
        parts.append(SafeString('<meta property="og:image:width" content="1200">'))
        parts.append(SafeString('<meta property="og:image:height" content="630">'))
    if alt:
        parts.append(format_html('<meta property="og:image:alt" content="{}">', alt))
    parts.append(format_html('<meta name="twitter:image" content="{}">', url))
    return SafeString("\n    ".join(parts))
