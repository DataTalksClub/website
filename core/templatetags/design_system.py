"""The `<head>` tags that load the design system.

Every page writes ``{% design_system_css %}`` (plus the feature sheets it uses,
``{% design_system_css "prose" %}``) in its ``<head>``, before its own inline
``<style>``.  The tag emits:

1. the shared ``core/css/design-system.css``;
2. each requested feature sheet, always in ``FEATURE_STYLESHEETS`` order, so the
   cascade between sheets never depends on how a template lists them.

For a signed-out visitor it first writes a one-line script that marks the root
element `dark-mode-boot` when their stored theme is dark, or when they have
stored no theme and the OS asks for dark (``prefers-color-scheme``; an explicit
stored choice always wins, designer review 620a9e02): the page background
is the body's, and the body's own dark-mode class is only set once the parser
reaches the shell's bootstrap script, so on a slow connection the first frame
painted the light page.  The marked root paints the dark page colour from the
first frame; the body bootstrap removes the mark once the body carries the
theme.  A signed-in member's theme is rendered on the body server-side.

It deliberately does not preload the Quicksand woff2.  A preload was measured
(DTC-ZOOMCAMP-PERF): on a throttled phone it competed with the render-blocking
sheet for the connection and delayed the first paint by ~0.3-0.5 s, while the
layout shift it was meant to prevent is already gone -- the metric-matched
"Quicksand Fallback" face in design-system.css swaps without moving text.

The files are hashed and immutable (the manifest storage in core/staticfiles.py),
so a visitor downloads each once and every later page reads it from the cache.
"""

from __future__ import annotations

from django import template
from django.templatetags.static import static
from django.utils.html import format_html, format_html_join
from django.utils.safestring import SafeString, mark_safe

register = template.Library()

CORE_STYLESHEET = "core/css/design-system.css"

#: Feature sheets, in cascade order.  Each loads only on the pages that ask for it:
#: graph -- the wiki hub and /wiki/graph; graph-explorer -- the wiki hub (its node
#: colours are unscoped, so /wiki/graph must not load it); event-art -- every
#: page that draws an event or episode art tile (home, events, an event, the
#: podcast hub and episode, a person, a wiki page); podcast-player -- the episode
#: and transcript pages; wiki-finder -- the wiki hub and its results page;
#: course-registration -- the course registration section (a course landing page
#: and the standalone registration page); course-family -- the course landing
#: page's certificate preview and chapters; course-download -- the worksheet
#: chapter and Weekly signup retry; event-series -- the event series page;
#: downloads -- the downloads catalogue, a resource's page and its form's reply.
FEATURE_STYLESHEETS: dict[str, str] = {
    "graph": "core/css/graph.css",
    "graph-explorer": "core/css/graph-explorer.css",
    "event-art": "core/css/event-art.css",
    "podcast-player": "core/css/podcast-player.css",
    "wiki-finder": "core/css/wiki-finder.css",
    "course-registration": "core/css/course-registration.css",
    "course-family": "core/css/course-family.css",
    "course-download": "core/css/course-download.css",
    "event-series": "core/css/event-series.css",
    "course-referrals": "core/css/course-referrals.css",
    "embedded-homework": "core/css/embedded-homework.css",
    "downloads": "core/css/downloads.css",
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


#: Marks the root dark before the body exists (see the module docstring).  The
#: ``if`` takes no braces, so the page never carries a ``}}`` that the template
#: leak checks would read as unrendered syntax.
DARK_BOOT_SCRIPT = mark_safe(
    "<script>try{var d=localStorage.getItem('darkMode');"
    "if(d==='true'||d===null&&matchMedia('(prefers-color-scheme: dark)').matches)"
    "document.documentElement.classList.add('dark-mode-boot')}catch(e){}</script>"
)


@register.simple_tag(takes_context=True)
def design_system_css(context: template.Context, *features: str) -> SafeString:
    """Render the early theme mark and the stylesheet links for ``features``."""

    links = format_html_join(
        "\n",
        '<link rel="stylesheet" href="{}">',
        ((static(path),) for path in stylesheet_paths(tuple(features))),
    )
    request = context.get("request")
    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_authenticated", False):
        return links
    return format_html("{}\n{}", DARK_BOOT_SCRIPT, links)
