"""Cache the docs article block while rendering the site shell for each reader."""

from __future__ import annotations

from django import template
from django.core.cache.backends.locmem import LocMemCache
from django.core.cache.utils import make_template_fragment_key
from django.template.base import NodeList, Parser, Token
from django.utils.safestring import mark_safe
from django.utils.translation import get_language

register = template.Library()

# Keep large rendered documents off Redis and bound memory per worker.
_FRAGMENTS = LocMemCache("content-docs-body", {"OPTIONS": {"MAX_ENTRIES": 64}})
_MAX_FRAGMENT_LENGTH = 256 * 1024


class DocsBodyFragment(template.Node):
    def __init__(self, body: NodeList) -> None:
        self.body = body

    def render(self, context: template.Context) -> str:
        # The parent block and its includes are public. Its only request
        # input is the path used by the inline Academy link.
        request = context.get("request")
        version = context.get("docs_body_version")
        if request is None or version is None:
            return self.body.render(context)
        key = make_template_fragment_key("docs-body", (request.path, get_language(), version))
        cached = _FRAGMENTS.get(key)
        if cached is not None:
            return mark_safe(cached)
        html = self.body.render(context)
        if len(html) <= _MAX_FRAGMENT_LENGTH:
            _FRAGMENTS.set(key, html, timeout=3600)
        return html


@register.tag
def docs_body_fragment(parser: Parser, token: Token) -> DocsBodyFragment:
    body = parser.parse(("enddocs_body_fragment",))
    parser.delete_first_token()
    return DocsBodyFragment(body)
