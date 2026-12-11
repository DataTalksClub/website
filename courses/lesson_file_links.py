"""Where a lesson's links to repository files lead: the file on GitHub.

A lesson is stored with its links the way its author wrote them: paths into
the course repository. The importer resolves them once, when it stores the
lesson. A link to another lesson or to the module is a page of this site,
which ``rewrite_md_links`` names; a link to anything else the repository
holds -- a notebook, a dataset, a script, a whole ``code/`` directory -- has
no page here, so it becomes the file's address on GitHub, on the synced
branch. Left as written, such a link points at a path under this domain that
cannot exist. The course renderer opens a GitHub address in a new tab, as it
opens every link that leaves this site. Module READMEs resolve their links
the same way at import.

The migration that repaired the lessons stored before the importer resolved
these links calls the same functions, so this module imports nothing a
historical migration replay cannot load: no model, no renderer, no app code.
"""

from __future__ import annotations

import html
import posixpath
import re
from collections.abc import Callable, Mapping
from html.parser import HTMLParser

__all__ = ["rewrite_lesson_file_links", "tag_lesson_file_links"]

#: How the repository holds one root-relative path: ``"blob"`` for a file,
#: ``"tree"`` for a directory, ``None`` for nothing the repository holds.
type Locate = Callable[[str, bool], str | None]

# A target that already leads where this module must not follow: another
# scheme (``https:``, ``mailto:``), a protocol-relative or site path -- what
# the importer makes of a lesson, module or managed-asset link -- or an anchor.
_SETTLED_TARGET = re.compile(r"(?:[A-Za-z][A-Za-z0-9+.-]*:|//|/|#)")

# A link, never an image: the asset pass has already resolved those.
_MARKDOWN_LINK = re.compile(
    r"(?<!\!)"
    r"\[(?P<label>[^\]]*)\]"
    r"\((?P<target>[^)\s]+)"
    r'(?P<title>\s+"[^"]*")?'
    r"\)"
)

_FENCE_OPEN = re.compile(r"[ \t]{0,3}(?P<marker>`{3,}|~{3,})")


def _fenced_ranges(markdown: str) -> list[tuple[int, int]]:
    """Character offsets of the fenced code blocks, where link syntax is an example."""

    ranges: list[tuple[int, int]] = []
    marker = ""
    start = 0
    offset = 0
    for line in markdown.splitlines(keepends=True):
        if not marker:
            match = _FENCE_OPEN.match(line)
            # CommonMark: the information string of a backtick fence holds no backtick.
            if match and (match.group("marker")[0] == "~" or "`" not in line[match.end() :]):
                marker = match.group("marker")
                start = offset
        else:
            stripped = line.lstrip(" \t")
            if (
                stripped.startswith(marker[0] * len(marker))
                and not stripped.lstrip(marker[0]).strip()
            ):
                ranges.append((start, offset + len(line)))
                marker = ""
        offset += len(line)
    if marker:
        ranges.append((start, len(markdown)))
    return ranges


def _github_file_url(
    target: str,
    *,
    repository_url: str,
    branch: str,
    directory: str,
    locate: Locate,
) -> str | None:
    """The GitHub address of the repository path a relative link target names.

    ``None`` when the target is not a link to a repository file: a Markdown
    file belongs to the lesson link rewriter, whether or not it resolved one.
    """

    if not target or _SETTLED_TARGET.match(target):
        return None
    path, separator, fragment = target.partition("#")
    if not path or path.lower().endswith(".md"):
        return None
    resolved = posixpath.normpath(posixpath.join(directory, path))
    # ``..`` that climbs out of the repository names no path inside it.
    if resolved == ".." or resolved.startswith("../"):
        return None
    view = locate(resolved, path.endswith("/"))
    if view not in ("blob", "tree"):
        return None
    location = "" if resolved == "." else f"/{resolved}"
    suffix = f"#{fragment}" if separator else ""
    return f"{repository_url.rstrip('/')}/{view}/{branch}{location}{suffix}"


def rewrite_lesson_file_links(
    markdown: str,
    *,
    repository_url: str,
    branch: str,
    source_path: str,
    locate: Locate,
) -> tuple[str, dict[str, str]]:
    """Point a lesson's links to repository files at those files on GitHub.

    ``source_path`` is the lesson's own path in the repository: a relative
    link is relative to its directory. Left as written are links to Markdown
    files, images, link syntax inside a fenced code block, and every link
    that already leads outside the repository or that ``locate`` does not
    know.

    Returns the Markdown and, keyed by target, the address each rewritten
    link received, so anchors already rendered from the same Markdown can be
    given the same addresses (:func:`tag_lesson_file_links`).
    """

    if not markdown or not repository_url or not branch or not source_path:
        return markdown, {}
    directory = posixpath.dirname(source_path)
    fenced = _fenced_ranges(markdown)
    addresses: dict[str, str] = {}

    def replace(match: re.Match[str]) -> str:
        if any(start <= match.start() < end for start, end in fenced):
            return match.group(0)
        target = match.group("target")
        url = addresses.get(target)
        if url is None:
            url = _github_file_url(
                target,
                repository_url=repository_url,
                branch=branch,
                directory=directory,
                locate=locate,
            )
            if url is None:
                return match.group(0)
            addresses[target] = url
        title = match.group("title") or ""
        return f"[{match.group('label')}]({url}{title})"

    return _MARKDOWN_LINK.sub(replace, markdown), addresses


class _FileLinkTagger(HTMLParser):
    """Rebuild rendered lesson HTML with its file links on their GitHub addresses.

    Runs on markup ``render_markdown`` sanitized before it was stored, so
    every tag and attribute here already passed the course allowlist; this
    only changes the anchors whose ``href`` received an address, and gives
    them what the renderer gives every link that leaves this site.
    """

    def __init__(self, addresses: Mapping[str, str]) -> None:
        super().__init__(convert_charrefs=False)
        self._addresses = addresses
        self._out: list[str] = []

    def result(self) -> str:
        return "".join(self._out)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._out.append(self._render_tag(tag, attrs, self_closing=False))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._out.append(self._render_tag(tag, attrs, self_closing=True))

    def handle_endtag(self, tag: str) -> None:
        self._out.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        self._out.append(html.escape(data, quote=False))

    def handle_entityref(self, name: str) -> None:
        self._out.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self._out.append(f"&#{name};")

    def handle_comment(self, data: str) -> None:
        self._out.append(f"<!--{data}-->")

    def _render_tag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
        *,
        self_closing: bool,
    ) -> str:
        attr_dict = dict(attrs)
        url = self._addresses.get(attr_dict.get("href") or "") if tag == "a" else None
        if url is not None:
            attr_dict["href"] = url
            attr_dict["target"] = "_blank"
            rel_tokens = (attr_dict.get("rel") or "").split()
            for token in ("noopener", "noreferrer"):
                if token not in rel_tokens:
                    rel_tokens.append(token)
            attr_dict["rel"] = " ".join(rel_tokens)
        parts = [f"<{tag}"]
        for name, value in attr_dict.items():
            if value is None:
                parts.append(f" {name}")
            else:
                parts.append(f' {name}="{html.escape(value, quote=True)}"')
        parts.append(" />" if self_closing else ">")
        return "".join(parts)


def tag_lesson_file_links(rendered_html: str, addresses: Mapping[str, str]) -> str:
    """Send stored lesson anchors to the GitHub addresses their links received."""

    if not rendered_html or not addresses or "<a " not in rendered_html:
        return rendered_html
    tagger = _FileLinkTagger(addresses)
    tagger.feed(rendered_html)
    tagger.close()
    return tagger.result()
