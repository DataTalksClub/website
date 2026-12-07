"""Responsive delivery markup for design-system illustration pairs."""

from __future__ import annotations

from django import template
from django.templatetags.static import static
from django.utils.html import format_html

register = template.Library()

DELIVERY_WIDTHS: tuple[int, ...] = (320, 480, 768, 1024)
FALLBACK_WIDTH = 768


def delivery_widths_for(native_width: int) -> tuple[int, ...]:
    """Return sorted unique delivery widths for an illustration of ``native_width``."""
    return tuple(sorted({min(width, native_width) for width in DELIVERY_WIDTHS}))


def delivery_asset_path(stem: str, width: int = FALLBACK_WIDTH) -> str:
    """Return the staticfiles path for a generated responsive delivery variant."""
    return f"core/illustrations/delivery/{stem}-{width}w.webp"


def delivery_srcset(stem: str, native_width: int) -> str:
    """Build a manifest-resolved ``srcset`` string for ``stem``."""
    return ", ".join(
        f"{static(delivery_asset_path(stem, width))} {width}w"
        for width in delivery_widths_for(native_width)
    )


@register.simple_tag
def illustration_pair(
    stem: str,
    *,
    width: int,
    height: int,
    sizes: str,
    loading: str = "eager",
    extra_class: str = "",
    fetchpriority: str = "",
) -> str:
    """Render a paired light/dark illustration slot with responsive delivery ``srcset``.

    The light variant honors ``loading`` (and optional ``fetchpriority`` for above-the-fold
    heroes). The dark companion always uses ``loading="lazy"`` because it is hidden with
    ``display: none`` in the default light theme and must not be fetched eagerly.
    """
    native_width = int(width)
    native_height = int(height)
    light_src = static(delivery_asset_path(stem, FALLBACK_WIDTH))
    light_srcset = delivery_srcset(stem, native_width)
    dark_stem = f"{stem}-dark"
    dark_src = static(delivery_asset_path(dark_stem, FALLBACK_WIDTH))
    dark_srcset = delivery_srcset(dark_stem, native_width)

    suffix = f" {extra_class.strip()}" if extra_class.strip() else ""
    light_class = f"doodle doodle-light{suffix}"
    dark_class = f"doodle doodle-dark{suffix}"
    priority_attr = format_html(' fetchpriority="{}"', fetchpriority) if fetchpriority else ""

    return format_html(
        '<span class="doodle-variants">'
        '<img class="{light_class}" src="{light_src}" srcset="{light_srcset}" '
        'sizes="{sizes}" alt="" width="{width}" height="{height}" '
        'decoding="async" loading="{loading}"{priority_attr}>'
        '<img class="{dark_class}" src="{dark_src}" srcset="{dark_srcset}" '
        'sizes="{sizes}" alt="" width="{width}" height="{height}" '
        'decoding="async" loading="lazy">'
        "</span>",
        light_class=light_class,
        light_src=light_src,
        light_srcset=light_srcset,
        dark_class=dark_class,
        dark_src=dark_src,
        dark_srcset=dark_srcset,
        sizes=sizes,
        width=native_width,
        height=native_height,
        loading=loading,
        priority_attr=priority_attr,
    )
