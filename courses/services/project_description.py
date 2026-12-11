"""Render a project's description Markdown for the project page.

A project description is the course repository's project document copied
verbatim (``cohort.yaml`` ``description: cohorts/2027/project.md``), so it is
Markdown with the repository's own relative links in it.  On this site such a
link would resolve under the project's URL and 404.  When the project names
its instructions document (``instructions_url``, the same file on GitHub), a
relative link is resolved against it, so ``../../projects/README.md`` lands on
the repository file the author meant.  Without that base there is nowhere
truthful to point, so the link is dropped and its label kept as plain text.

A link to the document's own section (``[rubric](#peer-review-rubric)``) is a
different matter: its target is rendered further down this same page.  The
course Markdown renderer emits plain headings, so the brief's headings gain an
``id`` -- but only the ones the brief links to.
"""

from __future__ import annotations

import html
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


_FRAGMENT_HREF_RE = re.compile(r'<a\b[^>]*\bhref="#(?P<fragment>[^"]+)"')
_HEADING_RE = re.compile(r"<(?P<level>h[1-6])>(?P<body>.*?)</(?P=level)>", re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
# What GitHub keeps of a heading when it names its fragment: letters, digits,
# hyphen and underscore, with spaces turned into hyphens.
_UNSLUGGED_RE = re.compile(r"[^\w\- ]")
_FRAGMENT_RE = re.compile(r"[a-z0-9_-]+")


def _heading_fragment(body: str) -> str | None:
    """The fragment GitHub gives a heading whose rendered text is ``body``.

    ``Peer-review rubric`` is ``peer-review-rubric`` there, the fragment the
    brief's own link carries.  ``None`` for anything that is not a plain
    ASCII fragment: such a heading never gets an ``id``.
    """
    text = html.unescape(_TAG_RE.sub("", body))
    slug = _UNSLUGGED_RE.sub("", text.lower()).replace(" ", "-")
    return slug if _FRAGMENT_RE.fullmatch(slug) else None


def _target_linked_headings(rendered: str) -> str:
    """Give a heading its ``id`` when this brief links to its fragment.

    The link and the heading are both left as authored; the only change is
    the ``id`` that makes the jump land.  Repeated headings take GitHub's
    numbering (``rubric``, ``rubric-1``, ``rubric-2``), which is what the
    brief's links were written against, and no two headings share a name.
    """
    fragments = {match["fragment"] for match in _FRAGMENT_HREF_RE.finditer(rendered)}
    if not fragments:
        return rendered
    named: set[str] = set()

    def replace(match: re.Match[str]) -> str:
        base = _heading_fragment(match.group("body"))
        if base is None:
            return match.group(0)
        fragment, repeat = base, 0
        while fragment in named:
            repeat += 1
            fragment = f"{base}-{repeat}"
        named.add(fragment)
        if fragment not in fragments:
            return match.group(0)
        level = match.group("level")
        return f'<{level} id="{fragment}">{match.group("body")}</{level}>'

    return _HEADING_RE.sub(replace, rendered)


def project_description_html(project) -> SafeString:
    """The project's description as sanitized HTML, or "" when it has none."""

    description = (project.description or "").strip()
    if not description:
        return mark_safe("")
    resolved = resolve_relative_links(description, project.instructions_url)
    rendered = render_markdown(resolved)
    return mark_safe(_target_linked_headings(rendered))  # noqa: S308 -- sanitised by render_markdown
