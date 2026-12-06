"""Static-file storage that ships the design-system stylesheets minified.

The design-system stylesheets under ``core/static/core/css/`` are written for
people: most of their bytes are comments explaining why a rule exists.  When
they were inlined into every page those comments travelled with every HTML
response.  Now they are hashed static files, and this storage strips comments
and collapses whitespace at ``collectstatic`` time -- before the manifest
storage hashes the file -- so the documentation stays in the source and costs
the visitor nothing.

The minifier is deliberately conservative: it removes comments, collapses
whitespace runs to one space and drops the space next to ``{ } ; ,``.  It never
touches the space around ``:`` ``+`` ``>`` or ``~`` (``.a :hover`` and
``calc(1px + 2px)`` depend on it), and it copies strings verbatim.
"""

from __future__ import annotations

import re

from django.core.files.base import ContentFile
from whitenoise.storage import (  # type: ignore[import-untyped]
    CompressedManifestStaticFilesStorage,
)

#: The stylesheets this storage minifies; everything else is copied as is.
MINIFIED_CSS_PREFIX = "core/css/"

_TOKEN = re.compile(r"""("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|(/\*.*?\*/)|(\s+)""", re.S)
_TIGHT = re.compile(r"\s*([{};,])\s*")


def minify_css(source: str) -> str:
    """Return ``source`` without comments and redundant whitespace."""

    parts: list[str] = []
    pending: list[str] = []

    def flush() -> None:
        if pending:
            text = _TIGHT.sub(r"\1", re.sub(r" {2,}", " ", "".join(pending)))
            parts.append(text.replace(";}", "}"))
            pending.clear()

    position = 0
    for match in _TOKEN.finditer(source):
        pending.append(source[position : match.start()])
        string, comment, _space = match.groups()
        if string is not None:
            flush()
            parts.append(string)
        elif comment is not None:
            pending.append(" ")
        else:
            pending.append(" ")
        position = match.end()
    pending.append(source[position:])
    flush()
    return "".join(parts).strip()


class MinifiedCssManifestStaticFilesStorage(CompressedManifestStaticFilesStorage):
    """WhiteNoise's compressed manifest storage, minifying the design-system CSS."""

    def _save(self, name: str, content):  # type: ignore[no-untyped-def]
        if name.startswith(MINIFIED_CSS_PREFIX) and name.endswith(".css"):
            content.seek(0)
            raw = content.read()
            text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
            content = ContentFile(minify_css(text).encode("utf-8"))
        return super()._save(name, content)
