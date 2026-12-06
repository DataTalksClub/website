"""``{% academy_banner_for_path request.path as academy_banner_utm_content %}``.

The one tag behind ``templates/core/_academy_banner.html``.  It answers the
``utm_content`` the Academy bar reports a click from that path under, or an
empty string when the bar stays off (``core/academy_banner.py`` owns the
decision).
"""

from __future__ import annotations

from django import template

from core.academy_banner import academy_banner_utm_content, academy_guide_note_slug

register = template.Library()


@register.simple_tag
def academy_banner_for_path(path: str) -> str:
    return academy_banner_utm_content(path) or ""


@register.simple_tag
def academy_guide_note_for_path(path: str) -> str:
    return academy_guide_note_slug(path) or ""
