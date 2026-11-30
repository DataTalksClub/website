"""Template tag that emits the Club ``Organization`` node on every public page."""

from __future__ import annotations

from django import template
from django.utils.safestring import mark_safe

from core.schema_ids import club_organization, json_script_text

register = template.Library()


@register.simple_tag
def club_json_ld() -> str:
    return mark_safe(
        f'<script type="application/ld+json">{json_script_text(club_organization())}</script>'
    )
