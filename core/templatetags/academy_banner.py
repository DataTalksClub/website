"""``{% academy_inline_for_path request.path as academy_inline_utm_content %}``.

The tag behind ``templates/core/_academy_inline_note.html``.  It answers the
``utm_content`` the inline Academy link reports a click from that path under,
or an empty string when the link stays off (``core/academy_banner.py`` owns the
decision).
"""

from __future__ import annotations

from django import template

from core.academy_banner import academy_inline_utm_content

register = template.Library()


@register.simple_tag
def academy_inline_for_path(path: str) -> str:
    return academy_inline_utm_content(path) or ""
