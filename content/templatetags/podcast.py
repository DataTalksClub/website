"""Template filters for the podcast pages."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from django import template
from django.template.loader import render_to_string
from django.utils.html import format_html, format_html_join
from django.utils.safestring import SafeString

register = template.Library()

_episode_card_cache: (
    tuple[dict[str, Any], frozenset[int], dict[tuple[int, bool], SafeString]] | None
) = None


@register.simple_tag(name="podcast_episode_card")
def podcast_episode_card(item: Any, *, on_rail: bool = False) -> SafeString:
    """Render ``public/_podcast_episode_card.html``, cached per stamp-bound episode.

    Wiki pages and person profiles render dozens to hundreds of identical
    ``on_rail=True`` episode cards.  When ``item`` is a live stamp-cached
    ``HubEpisode`` from ``published_hub_episodes_by_slug()``, its rendered card
    HTML depends only on the same editorial/people/wiki/event/media stamps and
    can be reused across requests with byte-for-byte identical output.
    """

    global _episode_card_cache
    from content.podcast_hub import HubEpisode, published_hub_episodes_by_slug

    on_rail_flag = bool(on_rail)
    if isinstance(item, HubEpisode):
        cached_map = published_hub_episodes_by_slug()
        if cached_map is not None:
            entry = _episode_card_cache
            if entry is None or entry[0] is not cached_map:
                cached_ids = frozenset(id(ep) for ep in cached_map.values())
                rendered_by_key: dict[tuple[int, bool], SafeString] = {}
                _episode_card_cache = (cached_map, cached_ids, rendered_by_key)
            else:
                cached_ids = entry[1]
                rendered_by_key = entry[2]
            item_id = id(item)
            if item_id in cached_ids:
                key = (item_id, on_rail_flag)
                cached_html = rendered_by_key.get(key)
                if cached_html is not None:
                    return cached_html
                html = render_to_string(
                    "public/_podcast_episode_card.html",
                    {"item": item, "on_rail": on_rail_flag},
                )
                rendered_by_key[key] = html
                return html
    return render_to_string(
        "public/_podcast_episode_card.html",
        {"item": item, "on_rail": on_rail_flag},
    )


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
