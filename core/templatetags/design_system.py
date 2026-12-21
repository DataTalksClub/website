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

import re
from collections.abc import Mapping

from django import template
from django.templatetags.static import static
from django.utils.html import format_html, format_html_join
from django.utils.safestring import SafeString, mark_safe

register = template.Library()

CORE_STYLESHEET = "core/css/design-system.css"

#: The only button variants the design system allows through `core/_button.html`
#: and `{% button %}`.  Rogue variants like ``cta-ink`` or ``btn-dark`` are
#: rejected so button styling stays consistent across the site.  ``text`` is
#: the unstyled action (a submit that reads as running copy, never a box).
CANONICAL_BUTTON_VARIANTS: frozenset[str] = frozenset({"primary", "secondary", "subtle", "text"})
_ALLOWED_BUTTON_TAGS: frozenset[str] = frozenset({"a", "button"})
_FORBIDDEN_BUTTON_ATTRS: frozenset[str] = frozenset({"class", "style"})
_VALID_ATTR_NAME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9:_-]*$")
_DISALLOWED_EXTRA_CLASS_PREFIXES = ("cta-", "btn-")
_ALLOWED_EXTRA_CTA_CLASSES: frozenset[str] = frozenset({"cta-compact"})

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
    "public-catalog": "core/css/public-catalog.css",
    "survey-claim": "core/css/survey-claim.css",
    "community-badge": "core/css/community-badge.css",
    "certificate-share": "core/css/certificate-share.css",
    "agent-eval-tool-finder": "core/css/agent-eval-tool-finder.css",
    "parquet-viewer": "core/css/parquet-viewer.css",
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


def _normalize_button_attrs(
    attrs: Mapping[str, object] | None,
    extra_kwargs: Mapping[str, object],
) -> list[tuple[str, object]]:
    """Validate and flatten extra HTML attributes passed to ``{% button %}``."""

    merged: list[tuple[str, object]] = []
    sources: list[tuple[str, object]] = []
    if attrs is not None:
        sources.extend(attrs.items())
    for key, val in extra_kwargs.items():
        sources.append((key.replace("_", "-"), val))

    for raw_name, raw_value in sources:
        if raw_value is None or raw_value is False:
            continue
        attr_name = str(raw_name).strip()
        if not _VALID_ATTR_NAME_RE.match(attr_name):
            raise template.TemplateSyntaxError(f"Invalid HTML attribute name: {attr_name!r}")
        if attr_name.lower() in _FORBIDDEN_BUTTON_ATTRS:
            raise template.TemplateSyntaxError(
                f"Attribute {attr_name!r} is not allowed on canonical buttons; "
                "use variant/compact/extra_class instead."
            )
        merged.append((attr_name, raw_value))
    return merged


def _validate_extra_classes(combined_classes: str) -> str:
    """Reject rogue button variant classes like ``cta-ink`` or ``btn-dark``."""

    tokens = combined_classes.split()
    for token in tokens:
        if token in _ALLOWED_EXTRA_CTA_CLASSES:
            continue
        if token == "cta" or token.startswith(_DISALLOWED_EXTRA_CLASS_PREFIXES):
            raise template.TemplateSyntaxError(
                f"Non-canonical button class {token!r} is not allowed in extra_class/classes; "
                f"use variant=({', '.join(sorted(CANONICAL_BUTTON_VARIANTS))}) or compact=True."
            )
    return " ".join(tokens)


@register.inclusion_tag("core/_button.html")
def button(
    label: str,
    *,
    variant: str = "secondary",
    href: str = "",
    tag: str = "",
    type: str | None = "",
    compact: bool = False,
    id: str = "",
    name: str = "",
    value: str = "",
    disabled: bool = False,
    target: str = "",
    rel: str = "",
    aria_label: str = "",
    aria_describedby: str = "",
    title: str = "",
    onclick: str = "",
    classes: str = "",
    extra_class: str = "",
    label_prefix: str = "",
    label_suffix: str = "",
    icon_template: str = "",
    attrs: Mapping[str, object] | None = None,
    **extra_kwargs: object,
) -> dict[str, object]:
    """Render the canonical button control through ``templates/core/_button.html``.

    Enforces the canonical variants (``primary``, ``secondary``, ``subtle``,
    ``text``), renders ``<a>`` when ``href`` is provided and ``<button>``
    otherwise (unless ``tag`` is given explicitly), and rejects rogue variant
    classes or inline ``style`` attributes.

    ``label_prefix`` and ``label_suffix`` set an arrow on one side of the label,
    each drawn as its own ``.cta-affix`` flex item beside a ``.cta-label``.

    ``icon_template`` names a template drawn inside the control before the label
    (the social providers' brand marks); it reads whatever the caller passes in
    the context.  ``text`` renders the unstyled ``.cta-text`` reset instead of
    ``.cta`` and never adds ``interactive-lift`` itself.
    """

    if variant not in CANONICAL_BUTTON_VARIANTS:
        raise template.TemplateSyntaxError(
            f"Unsupported button variant {variant!r}; expected one of: "
            f"{', '.join(sorted(CANONICAL_BUTTON_VARIANTS))}."
        )

    if tag:
        if tag not in _ALLOWED_BUTTON_TAGS:
            raise template.TemplateSyntaxError(
                f"Unsupported button tag {tag!r}; expected 'a' or 'button'."
            )
        resolved_tag = tag
    else:
        resolved_tag = "a" if href else "button"

    if resolved_tag == "a" and not href:
        raise template.TemplateSyntaxError("An anchor button requires a non-empty 'href'.")

    # ``type=None`` draws no type attribute: a control outside any form
    # (the invite link's copy button) is inert without one.
    resolved_type = "" if type is None else type or ("button" if resolved_tag == "button" else "")
    combined_classes = _validate_extra_classes(f"{classes} {extra_class}".strip())
    extra_attrs = _normalize_button_attrs(attrs, extra_kwargs)

    return {
        "label": label,
        "label_prefix": label_prefix,
        "label_suffix": label_suffix,
        "icon_template": icon_template,
        "variant": variant,
        "href": href,
        "tag": resolved_tag,
        "type": resolved_type,
        "compact": compact,
        "id": id,
        "name": name,
        "value": value,
        "disabled": disabled,
        "target": target,
        "rel": rel,
        "aria_label": aria_label,
        "aria_describedby": aria_describedby,
        "title": title,
        "onclick": onclick,
        "classes": combined_classes,
        "extra_class": "",
        "extra_attrs": extra_attrs,
    }
