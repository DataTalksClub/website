"""Template filters for the podcast pages."""

from __future__ import annotations

from collections.abc import Iterable

from django import template
from django.utils.html import format_html, format_html_join
from django.utils.safestring import SafeString

register = template.Library()


@register.filter(name="linked_runs")
def linked_runs(runs: Iterable) -> SafeString:
    """One summary paragraph's runs, each wiki topic mention as its link.

    The runs come from ``content.podcast_content.link_topics``; written inline
    in the template they would need every tag on one line, since any line break
    between them is a space in the sentence.  Text and URLs are escaped.
    """

    return format_html_join(
        "",
        "{}",
        (
            (format_html('<a href="{}">{}</a>', run.url, run.text) if run.url else run.text,)
            for run in runs
        ),
    )
