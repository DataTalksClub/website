"""Rewrite relative .md links in stored SharedLesson and SharedModule markdown.

The course Markdown renderer is frozen inline from the contract at migration 0081
creation time so replaying historical migrations never imports mutable runtime
application modules (``courses.registration``, ``core.*``) or live templates.
"""

from __future__ import annotations

import html
import re
from html.parser import HTMLParser
from pathlib import PurePosixPath
from typing import Any

import bleach
import mistune
from community_base.curriculum.md_links import MODULE_OVERVIEW_SENTINEL, rewrite_md_links
from django.db import migrations
from mistune.plugins.table import table

_INTERNAL_MARKDOWN_LINK_HOSTS = frozenset({"datatalks.club", "www.datatalks.club"})

_BUTTON_VARIANTS = {"button": "secondary", "button-primary": "primary"}
_BUTTON_PARAGRAPH_CLASS = "prose-action"
_BUTTON_CLASS_VALUES = frozenset(
    f"cta cta-{variant} interactive-lift" for variant in _BUTTON_VARIANTS.values()
)
_BUTTON_DESTINATION = r"(?:https?://|mailto:|/(?!/)|\#)[^\s()<>]*"
_BUTTON_LINE = (
    r"^ {0,3}\[(?P<cta_label>[^\[\]\n]+)\]\((?P<cta_href>" + _BUTTON_DESTINATION + r")\)"
    r"\{\.(?P<cta_marker>button(?:-primary)?)\}[ \t]*(?:\n|$)"
)
_LINK_MARKER = r"(?<=\))\{\.[A-Za-z][A-Za-z0-9_-]*\}"

_FENCE_OPEN = re.compile(
    r"^(?P<lead>[ \t]*(?:(?:[-*+]|\d{1,9}[.)])[ \t]+)*)(?P<fence>`{3,}|~{3,})(?P<info>.*)$"
)
_FENCE_STRUCTURE = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]|(?:[-*+]|\d{1,9}[.)])[ \t]|(?:`{3,}|~{3,})[ \t]*\S)"
)

_ALLOWED_MARKDOWN_TAGS = [
    "a",
    "abbr",
    "audio",
    "b",
    "blockquote",
    "br",
    "code",
    "dd",
    "del",
    "details",
    "div",
    "dl",
    "dt",
    "em",
    "figcaption",
    "figure",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "hr",
    "i",
    "img",
    "kbd",
    "li",
    "mark",
    "ol",
    "p",
    "pre",
    "s",
    "source",
    "span",
    "strong",
    "sub",
    "summary",
    "sup",
    "table",
    "tbody",
    "td",
    "th",
    "thead",
    "tr",
    "u",
    "ul",
    "video",
]
_ALLOWED_MARKDOWN_ATTRIBUTES = {
    "a": ["class", "href", "title", "rel", "target"],
    "audio": ["controls", "loop", "muted", "preload", "src"],
    "code": ["class"],
    "div": ["aria-label", "class", "role", "tabindex"],
    "img": ["alt", "height", "loading", "src", "title", "width"],
    "p": ["class"],
    "source": ["src", "type"],
    "td": ["colspan", "rowspan"],
    "th": ["colspan", "rowspan", "scope"],
    "video": [
        "controls",
        "height",
        "loop",
        "muted",
        "playsinline",
        "poster",
        "preload",
        "src",
        "width",
    ],
}
_ALLOWED_MARKDOWN_PROTOCOLS = ["http", "https", "mailto"]

_PUBLIC_IMAGE_SOURCE_RE = re.compile(r"\Ahttps?://[^\s]+\Z", re.IGNORECASE)
_MANAGED_COURSE_ASSET_RE = re.compile(
    r"\A/course-assets/lessons/[0-9a-f-]{36}/[0-9a-f]{64}/[A-Za-z0-9][A-Za-z0-9._-]*\Z"
)
_CODE_LANGUAGE_CLASS_RE = re.compile(r"\Alanguage-[a-z0-9][a-z0-9+#._-]{0,31}\Z", re.IGNORECASE)
_SOURCELESS_IMAGE_RE = re.compile(r"<img\b(?![^>]*\ssrc=)[^>]*>", re.IGNORECASE)
_HTTP_URL_RE = re.compile(r"\A(?P<scheme>https?):(?://(?P<authority>[^/?#]*))?", re.IGNORECASE)

_GFM_ALERT_TONES = {
    "NOTE": "callout-info",
    "TIP": "callout-info",
    "IMPORTANT": "callout-info",
    "WARNING": "callout-attention",
    "CAUTION": "callout-attention",
}
_GFM_ALERT_PREFIX_RE = re.compile(
    r"\A\s*<p>\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]"
    r"(?:(?:</p>\s*)|(?:<br\s*/?>\s*|\s+))",
    re.IGNORECASE,
)


def _http_scheme_and_hostname(href: str) -> tuple[str, str]:
    match = _HTTP_URL_RE.match(href)
    if match is None:
        return "", ""
    scheme = match.group("scheme").lower()
    authority = match.group("authority")
    if not authority:
        return scheme, ""
    hostport = authority.rsplit("@", 1)[-1]
    if hostport.startswith("["):
        end = hostport.find("]")
        hostname = hostport[1:end].lower() if end != -1 else ""
    else:
        hostname = hostport.split(":", 1)[0].lower()
    return scheme, hostname


def _closes_fence(line: str, char: str, length: int) -> bool:
    stripped = line.strip()
    return len(stripped) >= length and set(stripped) == {char}


def _closing_fence_line(
    lines: list[str], index: int, indent: str, char: str, length: int
) -> tuple[int | None, int]:
    for cursor in range(index + 1, len(lines)):
        line = lines[cursor]
        if _closes_fence(line, char, length):
            return cursor, cursor
        if indent and line.strip() and not line.startswith(indent) and _FENCE_STRUCTURE.match(line):
            return None, cursor
    return None, len(lines)


def _normalize_fences(text: str) -> str:
    if "```" not in text and "~~~" not in text:
        return text
    lines = text.split("\n")
    output: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        match = _FENCE_OPEN.match(line)
        if match is None or (match["fence"][0] == "`" and "`" in match["info"]):
            output.append(line)
            index += 1
            continue
        lead = match["lead"]
        indent = lead if not lead.strip() else " " * len(lead.expandtabs(4))
        char, length = match["fence"][0], len(match["fence"])
        end, stop = _closing_fence_line(lines, index, indent, char, length)
        if end is None:
            output.extend(lines[index:stop])
            index = stop
            continue
        output.append(line)
        for body in lines[index + 1 : end]:
            if body.strip() and not body.startswith(indent):
                body = indent + body
            output.append(body)
        output.append(indent + lines[end].strip())
        index = end + 1
    return "\n".join(output)


def _is_external_button_href(href: str) -> bool:
    scheme, hostname = _http_scheme_and_hostname(href)
    return scheme in {"http", "https"} and hostname not in _INTERNAL_MARKDOWN_LINK_HOSTS


def _button_html(label_html: str, href: str, variant: str) -> str:
    escaped_href = html.escape(href, quote=True)
    rel_attr = ' rel="noopener noreferrer"' if _is_external_button_href(href) else ""
    # Attribute order follows ``core/_button.html``: ``rel`` before ``href``.
    control = (
        f'<a class="cta cta-{variant} interactive-lift"{rel_attr} href="{escaped_href}">'
        f"{label_html}</a>"
    )
    return f'<p class="{_BUTTON_PARAGRAPH_CLASS}">{control}</p>\n'


def _parse_button(_block: Any, match: re.Match[str], state: Any) -> int:
    state.append_token(
        {
            "type": "cta_button",
            "text": match.group("cta_label").strip(),
            "attrs": {
                "href": match.group("cta_href"),
                "variant": _BUTTON_VARIANTS[match.group("cta_marker")],
            },
        }
    )
    return match.end()


def _parse_marker(_inline: Any, match: re.Match[str], _state: Any) -> int:
    return match.end()


def _render_button(_renderer: Any, text: str, href: str, variant: str) -> str:
    return _button_html(text, href, variant)


def _markdown_buttons(md: mistune.Markdown) -> None:
    md.block.register("cta_button", _BUTTON_LINE, _parse_button, before="paragraph")
    md.inline.register("cta_marker", _LINK_MARKER, _parse_marker)
    if md.renderer and md.renderer.NAME == "html":
        md.renderer.register("cta_button", _render_button)


def _is_external_markdown_href(href: str | None) -> bool:
    if not href:
        return False
    scheme, host = _http_scheme_and_hostname(href.strip())
    if scheme not in ("http", "https"):
        return False
    return bool(host) and host not in _INTERNAL_MARKDOWN_LINK_HOSTS


class _ExternalLinkTagger(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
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
        if tag == "a" and _is_external_markdown_href(attr_dict.get("href")):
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


def _tag_external_links(sanitized_html: str) -> str:
    if "<a " not in sanitized_html and "<a>" not in sanitized_html:
        return sanitized_html
    tagger = _ExternalLinkTagger()
    tagger.feed(sanitized_html)
    tagger.close()
    return tagger.result()


def _allowed_markdown_attribute(tag: str, name: str, value: str) -> bool:
    if name not in _ALLOWED_MARKDOWN_ATTRIBUTES.get(tag, ()):
        return False
    if tag == "code" and name == "class":
        return bool(_CODE_LANGUAGE_CLASS_RE.match(value.strip()))
    if tag == "a" and name == "class":
        return value in _BUTTON_CLASS_VALUES
    if tag == "p" and name == "class":
        return value == _BUTTON_PARAGRAPH_CLASS
    if (tag in ("img", "audio", "video", "source") and name == "src") or (
        tag == "video" and name == "poster"
    ):
        value = value.strip()
        return bool(_PUBLIC_IMAGE_SOURCE_RE.match(value) or _MANAGED_COURSE_ASSET_RE.match(value))
    return True


class _CourseMarkdownRenderer(mistune.HTMLRenderer):
    def block_code(self, code: str, info: str | None = None) -> str:
        language = (info or "").strip().partition(" ")[0].lower()
        if language == "mermaid":
            return f'<div class="mermaid">{html.escape(code)}</div>\n'
        return super().block_code(code, info)

    def block_quote(self, text: str) -> str:
        match = _GFM_ALERT_PREFIX_RE.match(text)
        if match is None:
            return super().block_quote(text)
        kind = match.group(1).upper()
        rest = text[match.end() :]
        if not match.group(0).rstrip().endswith("</p>"):
            rest = f"<p>{rest}"
        if not rest.strip():
            return super().block_quote(text)
        tone = _GFM_ALERT_TONES[kind]
        label = kind.title()
        return f'<div class="callout {tone}" role="note">\n<strong>{label}</strong>\n{rest}</div>\n'

    def heading(self, text: str, level: int, **attrs: object) -> str:
        return super().heading(text, max(2, level), **attrs)


def _render_course_table(_renderer: mistune.BaseRenderer, text: str) -> str:
    return (
        '<div class="prose-scroll" role="region" aria-label="Lesson data table" '
        'tabindex="0"><table>\n'
        f"{text}</table></div>\n"
    )


def _render_course_table_cell(
    _renderer: mistune.BaseRenderer,
    text: str,
    align: str | None = None,
    head: bool = False,
) -> str:
    del align
    if head:
        return f'  <th scope="col">{text}</th>\n'
    return f"  <td>{text}</td>\n"


def _course_tables(markdown: mistune.Markdown) -> None:
    table(markdown)
    if markdown.renderer:
        markdown.renderer.register("table", _render_course_table)
        markdown.renderer.register("table_cell", _render_course_table_cell)


_COURSE_MARKDOWN = mistune.create_markdown(
    renderer=_CourseMarkdownRenderer(escape=False),
    plugins=[_course_tables, _markdown_buttons],
)


def _render_markdown(markdown_text: str) -> str:
    if not markdown_text:
        return ""

    rendered_html = _COURSE_MARKDOWN(_normalize_fences(markdown_text))
    sanitized_html = bleach.clean(
        rendered_html,
        tags=_ALLOWED_MARKDOWN_TAGS,
        attributes=_allowed_markdown_attribute,
        protocols=_ALLOWED_MARKDOWN_PROTOCOLS,
    )
    sanitized_html = _SOURCELESS_IMAGE_RE.sub("", sanitized_html)
    return _tag_external_links(sanitized_html)


def rewrite_stored_shared_curriculum_links(apps, schema_editor):
    del schema_editor
    SharedCurriculum = apps.get_model("courses", "SharedCurriculum")
    SharedModule = apps.get_model("courses", "SharedModule")
    SharedLesson = apps.get_model("courses", "SharedLesson")

    for curriculum in SharedCurriculum.objects.select_related("course").all():
        course_slug = curriculum.course.slug
        modules = list(
            SharedModule.objects.filter(
                curriculum=curriculum,
                published=True,
                retired_at__isnull=True,
            )
        )
        if not modules:
            continue

        lessons_by_module: dict[int, list[Any]] = {mod.pk: [] for mod in modules}
        for lesson in SharedLesson.objects.filter(
            module_id__in=lessons_by_module,
            published=True,
            retired_at__isnull=True,
        ):
            lessons_by_module[lesson.module_id].append(lesson)

        unit_lookup: dict[str, dict[str, Any]] = {}
        for mod in modules:
            dir_name = PurePosixPath(mod.source_path).parent.name if mod.source_path else ""
            files: dict[str, str] = {"README.md": MODULE_OVERVIEW_SENTINEL}
            for lesson in lessons_by_module[mod.pk]:
                if lesson.source_path:
                    files[PurePosixPath(lesson.source_path).name] = lesson.slug
                if lesson.slug:
                    files.setdefault(f"{lesson.slug}.md", lesson.slug)
            unit_lookup[mod.slug] = {
                "dir_name": dir_name or mod.slug,
                "files": files,
                "children": {},
            }

        for mod in modules:
            if mod.overview_markdown:
                rewritten_overview = rewrite_md_links(
                    mod.overview_markdown,
                    course_slug=course_slug,
                    module_slug=mod.slug,
                    unit_lookup=unit_lookup,
                    source_path=mod.source_path or None,
                )
                if rewritten_overview != mod.overview_markdown:
                    mod.overview_markdown = rewritten_overview
                    mod.overview_rendered_html = _render_markdown(rewritten_overview)
                    mod.save(update_fields=["overview_markdown", "overview_rendered_html"])

            for lesson in lessons_by_module[mod.pk]:
                if not lesson.content_markdown:
                    continue
                rewritten = rewrite_md_links(
                    lesson.content_markdown,
                    course_slug=course_slug,
                    module_slug=mod.slug,
                    unit_lookup=unit_lookup,
                    source_path=lesson.source_path or None,
                )
                if rewritten != lesson.content_markdown:
                    lesson.content_markdown = rewritten
                    lesson.rendered_html = _render_markdown(rewritten)
                    lesson.save(update_fields=["content_markdown", "rendered_html"])


class Migration(migrations.Migration):
    dependencies = [
        ("courses", "0080_remove_live_url_facets"),
    ]

    operations = [
        migrations.RunPython(
            rewrite_stored_shared_curriculum_links,
            migrations.RunPython.noop,
        ),
    ]
