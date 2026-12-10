"""Render a project's description Markdown for the project page.

A project description is the course repository's project document copied
verbatim (``cohort.yaml`` ``description: cohorts/2027/project.md``), so it is
Markdown with the repository's own relative links in it.  On this site such a
link would resolve under the project's URL and 404.  When the project names
its instructions document (``instructions_url``, the same file on GitHub), a
relative link is resolved against it, so ``../../projects/README.md`` lands on
the repository file the author meant.  Without that base there is nowhere
truthful to point, so the link is dropped and its label kept as plain text.
"""

from __future__ import annotations

import re
from urllib.parse import urljoin, urlparse

from django.utils.safestring import SafeString, mark_safe

from courses.registration import render_markdown

_MARKDOWN_LINK_RE = re.compile(
    r"(?<!\!)"
    r"\[(?P<label>[^\]]*)\]"
    r"\((?P<target>[^)\s]+)"
    r"(?P<title>\s+\"[^\"]*\")?"
    r"\)"
)


def _is_relative(target: str) -> bool:
    """Return whether ``target`` is a repository-relative path."""

    if target.startswith(("#", "/")):
        return False
    return not urlparse(target).scheme


def _link_base(instructions_url: str | None) -> str:
    """The URL relative links resolve against, or "" when there is none."""

    if not instructions_url:
        return ""
    parsed = urlparse(instructions_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    return instructions_url


def resolve_relative_links(markdown_text: str, instructions_url: str | None) -> str:
    """Point repository-relative Markdown links at the upstream document."""

    base = _link_base(instructions_url)

    def replace(match: re.Match[str]) -> str:
        target = match.group("target")
        if not _is_relative(target):
            return match.group(0)
        label = match.group("label")
        if not base:
            return label
        title = match.group("title") or ""
        return f"[{label}]({urljoin(base, target)}{title})"

    return _MARKDOWN_LINK_RE.sub(replace, markdown_text)


def project_description_html(project) -> SafeString:
    """The project's description as sanitized HTML, or "" when it has none."""

    description = (project.description or "").strip()
    if not description:
        return mark_safe("")
    resolved = resolve_relative_links(description, project.instructions_url)
    return mark_safe(render_markdown(resolved))  # noqa: S308 -- sanitised by render_markdown
