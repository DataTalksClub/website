"""The `<head>` tags that load the design system.

Every page writes ``{% design_system_css %}`` (plus the feature sheets it uses,
``{% design_system_css "prose" %}``) in its ``<head>``, before its own inline
``<style>``.  The tag emits:

1. a preload for the self-hosted Quicksand cut, so the font request starts as
   soon as the head is parsed instead of after the stylesheet is downloaded and
   the first layout asks for it (it is the swap that used to move the article
   heading -- see the metric-matched fallback face in design-system.css);
2. the shared ``core/css/design-system.css``;
3. each requested feature sheet, always in ``FEATURE_STYLESHEETS`` order, so the
   cascade between sheets never depends on how a template lists them.

The files are hashed and immutable (the manifest storage in core/staticfiles.py),
so a visitor downloads each once and every later page reads it from the cache.
"""

from __future__ import annotations

from django import template
from django.templatetags.static import static
from django.utils.html import format_html, format_html_join
from django.utils.safestring import SafeString

register = template.Library()

CORE_STYLESHEET = "core/css/design-system.css"
FONT_PRELOAD = "core/fonts/quicksand-latin-var.woff2"

#: Feature sheets, in cascade order.  Each loads only on the pages that ask for it:
#: graph -- the wiki hub and /wiki/graph; graph-explorer -- the wiki hub (its node
#: colours are unscoped, so /wiki/graph must not load it); event-art -- the
#: homepage and the event page; podcast-player -- the episode and transcript pages;
#: wiki-finder -- the wiki hub and its results page.
FEATURE_STYLESHEETS: dict[str, str] = {
    "graph": "core/css/graph.css",
    "graph-explorer": "core/css/graph-explorer.css",
    "event-art": "core/css/event-art.css",
    "podcast-player": "core/css/podcast-player.css",
    "wiki-finder": "core/css/wiki-finder.css",
}


def stylesheet_paths(features: tuple[str, ...] = ()) -> list[str]:
    """The static paths a page with ``features`` links, in cascade order."""

    unknown = sorted(set(features) - set(FEATURE_STYLESHEETS))
    if unknown:
        raise template.TemplateSyntaxError(
            f"Unknown design-system feature stylesheet: {', '.join(unknown)}"
        )
    return [
        CORE_STYLESHEET,
        *(path for name, path in FEATURE_STYLESHEETS.items() if name in features),
    ]


@register.simple_tag
def design_system_css(*features: str) -> SafeString:
    """Render the font preload and the stylesheet links for ``features``."""

    preload = format_html(
        '<link rel="preload" href="{}" as="font" type="font/woff2" crossorigin>',
        static(FONT_PRELOAD),
    )
    links = format_html_join(
        "\n",
        '<link rel="stylesheet" href="{}">',
        ((static(path),) for path in stylesheet_paths(tuple(features))),
    )
    return format_html("{}\n{}", preload, links)
