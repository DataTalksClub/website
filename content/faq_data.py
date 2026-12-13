"""Validated, source-backed FAQ data and rendering helpers.

FAQ courses are ``SyncedDocument`` rows written by the ``community_base.content_sync``
engine's ``dtc-faq`` parser. Views never import the source checkout or evaluate answer
text as a template; Markdown is rendered only after image tokens are resolved and the
shared HTML allow-list has sanitized the result.  Cached read models are keyed by the
synced state they were built from, so a sync rebuilds them instead of serving stale
courses or stale question links (audit ARC-02).

A course FAQ is route-addressed under its course: ``/courses/<family>/faq`` is
its home and ``/courses/<family>/faq/<section id>`` is one module.  The address
is derived from the document's identity (:func:`faq_course_path`), never read
back from a stored column, so every reader names the same path before a re-sync
has rewritten the row.
"""

from __future__ import annotations

import html
import mimetypes
import re
from collections.abc import Mapping
from functools import lru_cache
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

import mistune
from django.utils.html import strip_tags

from core.markdown_fences import normalize_fences, unwrap_markdown_fence
from core.ttl_cache import SharedTTLCache

from .models import SyncedDocument
from .services import sanitize_rendered_html

FAQ_ASSET_ROOT = Path(__file__).with_name("faq_assets")
#: The staged release that still publishes the FAQ until the pipeline retires;
#: ``scripts/prod/import_faq.py`` shares this name with the synced source
#: (``content.sync_parsers.faq.SOURCE_SLUG``).
FAQ_SOURCE_STABLE_ID = "dtc-faq"
FAQ_ENGINE_SOURCE_SLUG = "dtc-faq"
FAQ_CONTENT_KIND = "faq"
FAQ_SOURCE_REPOSITORY = "DataTalksClub/faq"
FAQ_SOURCE_REVISION = "b87a7cd88373b8cf0199cc024eaaaca2e1405468"
FAQ_COURSE_ORDER = (
    "data-engineering-zoomcamp",
    "stock-markets-analytics-zoomcamp",
    "machine-learning-zoomcamp",
    "llm-zoomcamp",
    "ai-dev-tools-zoomcamp",
    "mlops-zoomcamp",
)
_QUESTION_ID = re.compile(r"^[A-Za-z0-9]{10}$", re.ASCII)
_IMAGE_TOKEN = re.compile(
    r"<\{IMAGE:(?P<bracket>[A-Za-z0-9_-]+)\}>|<>\{IMAGE:(?P<malformed>[A-Za-z0-9_-]+)\}|\{IMAGE:(?P<bare>[A-Za-z0-9_-]+)\}"
)
_FAQ_IMAGE_WRAPPER = re.compile(
    r"!\[(?P<label>(?:\\.|[^\]\\\r\n])*)\]"
    r"\(\s*(?:"
    r"<\{IMAGE:(?P<bracket>[A-Za-z0-9_-]+)\}>|"
    r"<>\{IMAGE:(?P<malformed>[A-Za-z0-9_-]+)\}|"
    r"\{IMAGE:(?P<bare>[A-Za-z0-9_-]+)\}"
    r")\s*\)"
)
_COMMUNITY_WORKSPACE_HOST = "datatalks-club.slack.com"
_SLACK_CLIENT_HOST = "app.slack.com"
_COMMUNITY_WORKSPACE_ID = "T01ATQK62F8"
_FENCED_CODE_SPLIT = re.compile(r"(```.*?```)", re.DOTALL)
_INLINE_CODE_SPLIT = re.compile(r"(`[^`]+`)")
_PLAIN_URL_RE = re.compile(r"(?<!\[)(?<!\()(?<!<)(https?://[^\s<>\)]+)(?!\])(?!\))(?!>)")
_SLACK_LEGACY_URL_RE = re.compile(r"https?://datatalks\.club/slack\.html(?P<fragment>#[^\s)]+)?")
_IMAGE_ID_RE = re.compile(r"[A-Za-z0-9_-]+")
_FENCE_CLOSING_RE = re.compile(r" {0,3}(?P<fence>[`~]{3,})[ \t]*$")
_BLOCK_END = re.compile(r"</(?:p|li|h[1-6]|div|pre|tr|td|th|blockquote|dd|dt)>|<br\s*/?>", re.I)
_WHITESPACE = re.compile(r"\s+")


class _FAQRenderer(mistune.HTMLRenderer):
    """Keep source image descriptions while adding a predictable lazy-loading hint."""

    def __init__(
        self,
        *,
        faq_course_slug: str | None = None,
        faq_question_links: Mapping[str, str] | None = None,
        faq_question_slugs: Mapping[str, str] | None = None,
        escape: bool = True,
    ) -> None:
        super().__init__(escape=escape)
        self._faq_course_slug = faq_course_slug
        self._faq_question_links = faq_question_links or {}
        self._faq_question_slugs = faq_question_slugs or {}

    def link(self, text: str, url: str, title: str | None = None) -> str:
        url = _community_slack_destination(url)
        url = _resolve_faq_question_link(
            url,
            course_slug=self._faq_course_slug,
            question_links=self._faq_question_links,
            question_slugs=self._faq_question_slugs,
        )
        return super().link(text, url, title)

    def image(self, text: str, url: str, title: str | None = None) -> str:
        source = mistune.escape(self.safe_url(url), quote=True)
        alt = mistune.escape(text, quote=True)
        result = f'<img src="{source}" alt="{alt}" loading="lazy"'
        if title:
            result += f' title="{mistune.escape(title, quote=True)}"'
        return result + " />"


_MARKDOWN = mistune.create_markdown(
    renderer=_FAQRenderer(escape=False),
    escape=False,
    plugins=("strikethrough", "table"),
)


def _faq_question_slug(filename: str) -> str | None:
    """Return the source filename's human-readable slug, if it has one."""

    stem = filename.removesuffix(".md")
    _sort_order, separator, remainder = stem.partition("_")
    if not separator or not _sort_order.isdigit() or not remainder:
        return None
    if len(remainder) > 11 and remainder[10] == "_" and _QUESTION_ID.fullmatch(remainder[:10]):
        remainder = remainder[11:]
    return remainder or None


def _add_faq_question_reference(
    references: dict[str, str | None], key: str, question_path: str
) -> None:
    """Add one reference while dropping ambiguous aliases from the bounded index."""

    existing = references.get(key)
    if existing is None and key in references:
        return
    if existing is not None and existing != question_path:
        references[key] = None
        return
    references[key] = question_path


@lru_cache(maxsize=32)
def _faq_question_reference_index(
    stamp: tuple[int, str],
    course_slug: str,
) -> tuple[dict[str, str], dict[str, str]]:
    """Build same-course lookup maps for one FAQ render, bound to one synced state.

    Each map goes from a source-relative alias (the question's file name, or
    its human-readable slug) to the question's public path.  The key names the
    synced state the maps were built from: a sync changes the stamp, so a
    warmed index never resolves a link to a question the current rows do not
    publish, and the maps rebuild instead of serving stale ones (audit ARC-02).
    """

    courses = _faq_synced_catalogue(stamp)["courses"]
    course = next((held for held in courses if held["slug"] == course_slug), None)
    if course is None:
        return {}, {}

    filenames: dict[str, str | None] = {}
    slugs: dict[str, str | None] = {}
    for question in faq_questions(course):
        source_path = question.get("source_path")
        if not isinstance(source_path, str):
            continue
        filename = PurePosixPath(source_path).name
        if not filename or filename in {".", ".."}:
            continue
        question_path = str(question.get("path") or "")
        if not question_path:
            continue
        _add_faq_question_reference(filenames, filename, question_path)
        slug = _faq_question_slug(filename)
        if slug:
            _add_faq_question_reference(slugs, slug, question_path)

    # An ambiguous alias is deliberately omitted rather than guessed.  This keeps every
    # rewrite bounded to one projected question in the current course.
    return (
        {key: value for key, value in filenames.items() if value is not None},
        {key: value for key, value in slugs.items() if value is not None},
    )


def _community_slack_destination(value: str) -> str:
    """Send one community-workspace Slack link destination to the canonical ``/slack`` page.

    Workspace links point into Slack's own UI (``datatalks-club.slack.com/<anything>`` or
    ``app.slack.com/client/T01ATQK62F8/<channel>`` for this workspace's ID), so the rewrite
    drops their query and fragment.  Slack's product documentation (``slack.com/help/...``)
    and every other destination pass through unchanged.  Resolving this in the renderer's
    ``link`` hook keeps Markdown code spans and plain literal text byte-for-byte intact.
    """

    try:
        parsed = urlsplit(value)
    except ValueError:
        return value
    segments = [segment for segment in parsed.path.split("/") if segment]
    if parsed.netloc == _COMMUNITY_WORKSPACE_HOST or (
        parsed.netloc == _SLACK_CLIENT_HOST
        and (
            segments[:1] == [_COMMUNITY_WORKSPACE_ID]
            or segments[:2] == ["client", _COMMUNITY_WORKSPACE_ID]
        )
    ):
        return "/slack"
    return value


def _resolve_faq_question_link(
    value: str,
    *,
    course_slug: str | None,
    question_links: Mapping[str, str],
    question_slugs: Mapping[str, str],
) -> str:
    """Resolve one exact source-relative question reference to its public path.

    The destination is the question's permalink: its module page plus its own
    ten-character fragment.
    """

    if not course_slug or not value or "\\" in value or value.startswith("/"):
        return value
    try:
        parsed = urlsplit(value)
    except ValueError:
        return value
    if parsed.scheme or parsed.netloc or "?" in value or "#" in value or not parsed.path:
        return value

    path = parsed.path
    filename = PurePosixPath(path).name
    question_path = question_links.get(filename)
    if question_path is None and "/" not in path and path in question_slugs:
        question_path = question_slugs[path]
    if question_path is None:
        return value
    return question_path


def faq_sync_stamp() -> tuple[int, str]:
    """A cheap stamp that moves whenever the synced FAQ rows could have.

    Delegates to :func:`content.catalogue.synced_stamp` so requests that read
    the FAQ multiple times share the single per-request grouped stamp query
    instead of repeating ``COUNT``/``MAX`` aggregates on ``SyncedDocument``.
    """

    from content.catalogue import synced_stamp

    return synced_stamp(FAQ_ENGINE_SOURCE_SLUG)


_FAQ_CATALOGUE_SHARED_CACHE: SharedTTLCache[tuple[int, str], dict[str, Any]] = SharedTTLCache(
    "faq-synced-catalogue",
    ttl_seconds=3600,
)


def _build_faq_synced_catalogue() -> dict[str, Any]:
    rows = list(
        SyncedDocument.objects.filter(
            source__slug=FAQ_ENGINE_SOURCE_SLUG,
            content_kind=FAQ_CONTENT_KIND,
            is_published=True,
        )
    )
    by_slug = {str(row.stable_key): _synced_course_record(row) for row in rows}
    ordered = [by_slug[slug] for slug in FAQ_COURSE_ORDER if slug in by_slug]
    ordered.extend(
        course for slug, course in sorted(by_slug.items()) if slug not in FAQ_COURSE_ORDER
    )
    return {"schema_version": 1, "courses": ordered}


@lru_cache(maxsize=2)
def _faq_synced_catalogue(stamp: tuple[int, str]) -> dict[str, Any]:
    """The published FAQ courses of exactly one synced state.

    Each course is one synced row: the page's own address and name are its
    columns, and the sections and questions beneath it are its structure,
    carried in the row's record. The parser stores that structure in its own
    vocabulary -- the question body, the source-relative image paths -- so
    :func:`_synced_course_record` translates it to the published shape rather
    than asking every reader to know both. Courses come back in the order the
    source publishes them.

    The query is bound to the stamp the cache key names, so a warmed catalogue
    always answers for the state it was built from, and a sync builds the next
    one instead of serving stale courses. A zero count is an absent pointer --
    an empty FAQ, not a failure -- so it answers without touching the database.
    """

    if not stamp[0]:
        return {"schema_version": 1, "courses": []}
    return _FAQ_CATALOGUE_SHARED_CACHE.get_or_compute(stamp, _build_faq_synced_catalogue)


def _synced_course_record(row: SyncedDocument) -> dict[str, Any]:
    """One FAQ course, as the views and renderers read it, from its synced row.

    The image public paths are derived the way the reviewed build derived them:
    the course's declared images publish flat under the course's asset route,
    named by their own file name, with the bytes checked in beside the app.

    The course's and each section's own addresses are route-derived
    (:func:`faq_course_path`, :func:`faq_module_path`); a question's ``path``
    is its permalink, the module page plus its fragment.
    """

    record = row.record if isinstance(row.record, dict) else {}
    course_slug = str(row.stable_key)
    course_path = faq_course_path(course_slug)
    sections: list[dict[str, Any]] = []
    for section in record.get("sections") or ():
        if not isinstance(section, dict):
            continue
        module_path = faq_module_path(course_slug, str(section.get("id") or ""))
        questions: list[dict[str, Any]] = []
        for question in section.get("questions") or ():
            if not isinstance(question, dict):
                continue
            question_id = str(question.get("id") or "")
            questions.append(
                {
                    "id": question_id,
                    "path": f"{module_path}#{question_id}" if question_id else module_path,
                    "slug": question.get("slug"),
                    "question": str(question.get("question") or ""),
                    "answer": question.get("body") if isinstance(question.get("body"), str) else "",
                    "sort_order": question.get("sort_order"),
                    "course": course_slug,
                    "section": str(section.get("name") or ""),
                    "section_id": str(section.get("id") or ""),
                    "source_path": question.get("source_path")
                    if isinstance(question.get("source_path"), str)
                    else "",
                    "images": [
                        {
                            "id": str(image.get("id") or ""),
                            "description": str(image.get("description") or ""),
                            "public_path": _faq_image_public_path(
                                course_slug, str(image.get("path") or "")
                            ),
                        }
                        for image in question.get("images") or ()
                        if isinstance(image, dict) and image.get("path")
                    ],
                }
            )
        sections.append(
            {
                "id": str(section.get("id") or ""),
                "name": str(section.get("name") or ""),
                "comment": str(section.get("comment") or ""),
                "path": module_path,
                "question_count": len(questions),
                "questions": tuple(questions),
            }
        )
    return {
        "slug": course_slug,
        "public_path": course_path,
        "name": row.title,
        "slack_channel": str(record.get("slack_channel") or ""),
        # The published counts the feeds and the hub state: derived from the
        # structure itself, so they cannot disagree with it.
        "section_count": len(sections),
        "question_count": sum(len(section["questions"]) for section in sections),
        "sections": tuple(sections),
    }


def _faq_image_public_path(course_slug: str, source_path: str) -> str:
    """The published address of one declared FAQ image, from its source path."""

    return f"/faq/images/{course_slug}/{PurePosixPath(source_path).name}"


def faq_courses() -> tuple[dict[str, Any], ...]:
    return tuple(_faq_synced_catalogue(faq_sync_stamp())["courses"])


def faq_course(course_slug: str) -> dict[str, Any] | None:
    return next((course for course in faq_courses() if course["slug"] == course_slug), None)


#: Course-family slugs whose slug is not the FAQ document's own slug.  Every
#: other family already names its FAQ document directly (``llm-zoomcamp``,
#: ``mlops-zoomcamp``, ``ai-dev-tools-zoomcamp`` all appear verbatim in
#: ``FAQ_COURSE_ORDER``), so only the abbreviated family slugs are listed here
#: rather than guessed.
FAQ_COURSE_SLUG_BY_FAMILY_SLUG = {
    "de-zoomcamp": "data-engineering-zoomcamp",
    "ml-zoomcamp": "machine-learning-zoomcamp",
    "sma-zoomcamp": "stock-markets-analytics-zoomcamp",
}
FAMILY_SLUG_BY_FAQ_COURSE_SLUG = {
    faq_slug: family_slug for family_slug, faq_slug in FAQ_COURSE_SLUG_BY_FAMILY_SLUG.items()
}


def family_slug_for_faq_course(faq_course_slug: str) -> str:
    """Return the course family slug corresponding to one FAQ course slug."""

    return FAMILY_SLUG_BY_FAQ_COURSE_SLUG.get(faq_course_slug, faq_course_slug)


def faq_course_path(faq_course_slug: str) -> str:
    """The home of one course FAQ: ``/courses/<family>/faq``.

    Route, not content: the address follows from the document's identity the
    way ``review_views.SLACK_PUBLIC_PATH`` does, so the hub, the sitemap, the
    course landing and the breadcrumb all name one path.
    """

    return f"/courses/{family_slug_for_faq_course(faq_course_slug)}/faq"


def faq_module_path(faq_course_slug: str, section_id: str) -> str:
    """One module of a course FAQ: ``/courses/<family>/faq/<section id>``."""

    return f"{faq_course_path(faq_course_slug)}/{section_id}"


def faq_course_for_family_slug(family_slug: str) -> dict[str, Any] | None:
    """Return the published FAQ course document that covers one course family.

    ``None`` when no FAQ document is published for it -- a real absence, not a
    failure, so a caller degrades gracefully rather than showing nothing to
    parse.
    """

    faq_slug = FAQ_COURSE_SLUG_BY_FAMILY_SLUG.get(family_slug, family_slug)
    return faq_course(faq_slug)


def faq_questions(course: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    return tuple(question for section in course["sections"] for question in section["questions"])


def faq_asset_path(course_slug: str, asset: str) -> Path | None:
    """Resolve one generated FAQ image or stylesheet without allowing traversal."""

    if not asset or Path(asset).name != asset or Path(asset).is_absolute():
        return None
    if course_slug == "css":
        path = FAQ_ASSET_ROOT / "css" / asset
    elif course_slug in FAQ_COURSE_ORDER:
        path = FAQ_ASSET_ROOT / course_slug / asset
    else:
        return None
    if not path.is_file() or path.is_symlink():
        return None
    try:
        path.resolve().relative_to(FAQ_ASSET_ROOT.resolve())
    except ValueError:
        return None
    return path


def _convert_plain_urls_to_links(text: str) -> str:
    """Match the legacy generator's plain URL behavior outside code spans and fences."""

    if "http://" not in text and "https://" not in text:
        return text
    chunks = _FENCED_CODE_SPLIT.split(text)
    result: list[str] = []
    for index, chunk in enumerate(chunks):
        if index % 2:
            result.append(chunk)
            continue
        inline = _INLINE_CODE_SPLIT.split(chunk)
        for inline_index, piece in enumerate(inline):
            if inline_index % 2:
                result.append(piece)
                continue

            def link(match: re.Match[str]) -> str:
                url = match.group(1)
                trailing = ""
                while url and url[-1] in ".,;:!?":
                    trailing = url[-1] + trailing
                    url = url[:-1]
                return f"[{url}]({url}){trailing}"

            result.append(_PLAIN_URL_RE.sub(link, piece))
    return "".join(result)


def _faq_declared_image_path(course_slug: str | None, public_path: str) -> str | None:
    """Return a local asset filename for one safe, declared FAQ image path."""

    if not course_slug or not isinstance(public_path, str):
        return None
    try:
        parsed = urlsplit(public_path)
    except ValueError:
        return None
    if (
        parsed.path != public_path
        or parsed.scheme
        or parsed.netloc
        or parsed.query
        or parsed.fragment
        or any(character.isspace() or ord(character) < 0x20 for character in public_path)
    ):
        return None
    prefix = f"/faq/images/{course_slug}/"
    if not public_path.startswith(prefix):
        return None
    asset = public_path.removeprefix(prefix)
    if not asset or "/" in asset or "\\" in asset:
        return None
    if faq_asset_path(course_slug, asset) is None:
        return None
    return asset


def _faq_image_map(
    course_slug: str | None, images: list[dict[str, Any]]
) -> dict[str, tuple[str, str]]:
    """Build a same-question map of image IDs to checked-in, declared assets."""

    if not images:
        return {}
    image_map: dict[str, tuple[str, str]] = {}
    for image in images:
        if not isinstance(image, Mapping):
            continue
        image_id = image.get("id")
        description = image.get("description")
        public_path = image.get("public_path")
        if (
            not isinstance(image_id, str)
            or not _IMAGE_ID_RE.fullmatch(image_id)
            or not isinstance(description, str)
            or not isinstance(public_path, str)
            or _faq_declared_image_path(course_slug, public_path) is None
        ):
            continue
        image_map[image_id] = (description, public_path)
    return image_map


def _faq_image_token_id(match: re.Match[str]) -> str:
    return match.group("bracket") or match.group("malformed") or match.group("bare")


def _faq_image_markdown(image: tuple[str, str]) -> str:
    description, public_path = image
    # The description is source-derived alt text.  Escape the Markdown delimiters before
    # handing it to Mistune so an unusual description cannot create nested markup.
    alt = description.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
    return f"![{alt}]({public_path})"


def _replace_image_tokens_in_text(text: str, image_map: Mapping[str, tuple[str, str]]) -> str:
    """Rewrite supported image-token forms in one non-code Markdown segment."""

    result: list[str] = []
    position = 0
    while position < len(text):
        # Consume a malformed legacy image expression before matching its inner token.  This
        # prevents nested ![...]( ![...](...) ) output and removes unknown wrappers safely.
        wrapper = _FAQ_IMAGE_WRAPPER.match(text, position)
        if wrapper is not None:
            image = image_map.get(_faq_image_token_id(wrapper))
            result.append(_faq_image_markdown(image) if image is not None else "")
            position = wrapper.end()
            continue

        token = _IMAGE_TOKEN.match(text, position)
        if token is not None:
            image = image_map.get(_faq_image_token_id(token))
            result.append(_faq_image_markdown(image) if image is not None else "")
            position = token.end()
            continue

        result.append(text[position])
        position += 1
    return "".join(result)


def _markdown_code_end(text: str, position: int) -> int | None:
    """Return the end of a fenced or inline code span beginning at *position*."""

    character = text[position]
    if character not in "`~":
        return None
    run_end = position + 1
    while run_end < len(text) and text[run_end] == character:
        run_end += 1
    run_length = run_end - position
    line_start = text.rfind("\n", 0, position) + 1
    indentation = text[line_start:position]

    # A backtick/tilde run at the start of a line is a fenced code block.  Keep the entire
    # block byte-for-byte unchanged, including any legacy-looking tokens in the code.
    if run_length >= 3 and len(indentation) <= 3 and not indentation.strip(" "):
        opening_line_end = text.find("\n", run_end)
        if opening_line_end < 0:
            return len(text)
        cursor = opening_line_end + 1
        while cursor < len(text):
            line_end = text.find("\n", cursor)
            if line_end < 0:
                line_end = len(text)
                next_cursor = len(text)
            else:
                next_cursor = line_end + 1
            line = text[cursor:line_end]
            closing = _FENCE_CLOSING_RE.match(line)
            if (
                closing is not None
                and closing.group("fence")[0] == character
                and len(closing.group("fence")) >= run_length
            ):
                return next_cursor
            cursor = next_cursor
        return len(text)

    # Inline code uses a matching run of backticks.  Tildes are only fences in the supported
    # Markdown grammar and otherwise remain ordinary text.
    if character != "`":
        return None
    closing_position = text.find(character * run_length, run_end)
    return None if closing_position < 0 else closing_position + run_length


def _replace_image_tokens_outside_code(
    answer: str, image_map: Mapping[str, tuple[str, str]]
) -> str:
    """Apply the compatibility rewrite without touching Markdown code spans or fences."""

    if "{IMAGE:" not in answer:
        return answer
    result: list[str] = []
    unprotected_start = 0
    position = 0
    while position < len(answer):
        code_end = _markdown_code_end(answer, position)
        if code_end is None:
            position += 1
            continue
        if unprotected_start < position:
            result.append(
                _replace_image_tokens_in_text(answer[unprotected_start:position], image_map)
            )
        result.append(answer[position:code_end])
        position = code_end
        unprotected_start = position
    if unprotected_start < len(answer):
        result.append(_replace_image_tokens_in_text(answer[unprotected_start:], image_map))
    return "".join(result)


def _replace_image_tokens(
    answer: str,
    images: list[dict[str, Any]],
    *,
    course_slug: str | None = None,
) -> str:
    """Resolve legacy FAQ image tokens using only this question's local declarations."""

    image_map = _faq_image_map(course_slug, images)
    return _replace_image_tokens_outside_code(answer, image_map)


@lru_cache(maxsize=32)
def _faq_course_markdown(stamp: tuple[int, str], course_slug: str) -> mistune.Markdown:
    """Build one Mistune parser per (sync stamp, course slug) instead of per question."""

    question_links, question_slugs = _faq_question_reference_index(stamp, course_slug)
    renderer = _FAQRenderer(
        escape=False,
        faq_course_slug=course_slug,
        faq_question_links=question_links,
        faq_question_slugs=question_slugs,
    )
    return mistune.create_markdown(
        renderer=renderer,
        escape=False,
        plugins=("strikethrough", "table"),
    )


def _answer_text_from_html(answer_html: str) -> str:
    """Derive plain text for structured data and column sizing from sanitized HTML."""

    if not answer_html:
        return ""
    text = html.unescape(strip_tags(_BLOCK_END.sub(" ", answer_html)))
    return _WHITESPACE.sub(" ", text).strip()


def render_faq_answer(
    question: dict[str, Any],
    *,
    markdown_renderer: mistune.Markdown | None = None,
) -> str:
    course_slug = question.get("course")
    if not isinstance(course_slug, str):
        course_slug = None
    # Repair the fence spellings strict CommonMark shows as raw source (a whole answer
    # wrapped in a ``markdown`` fence, under-indented code in a list item's fence).
    answer = normalize_fences(unwrap_markdown_fence(question["answer"]))
    markdown = _replace_image_tokens(answer, question.get("images", []), course_slug=course_slug)
    # Keep checked-in FAQ source content unchanged while replacing its legacy site link in the
    # rendered answer.  This prevents public pages from sending readers back to the legacy alias.
    markdown = _SLACK_LEGACY_URL_RE.sub(
        lambda match: "/slack" + (match.group("fragment") or ""),
        markdown,
    )
    if markdown_renderer is None:
        if isinstance(course_slug, str):
            markdown_renderer = _faq_course_markdown(faq_sync_stamp(), course_slug)
        else:
            markdown_renderer = _MARKDOWN
    rendered = str(markdown_renderer(_convert_plain_urls_to_links(markdown)))
    return sanitize_rendered_html("faq", rendered)


@lru_cache(maxsize=32)
def _rendered_faq_sections(
    stamp: tuple[int, str],
    course_slug: str,
) -> tuple[dict[str, Any], ...]:
    """Return pre-rendered FAQ sections for one course, bound to one synced state.

    Each question carries pre-rendered ``answer_html`` and ``answer_text`` so
    requests never re-parse Markdown or strip HTML tags on the hot path. Keying
    by ``stamp`` ensures any FAQ sync invalidates the cached output.
    """

    courses = _faq_synced_catalogue(stamp)["courses"]
    course = next((held for held in courses if held["slug"] == course_slug), None)
    if course is None:
        return ()
    markdown_renderer = _faq_course_markdown(stamp, course_slug)
    rendered_sections: list[dict[str, Any]] = []
    for section in course["sections"]:
        rendered_questions: list[dict[str, Any]] = []
        for question in section["questions"]:
            answer_html = render_faq_answer(question, markdown_renderer=markdown_renderer)
            rendered_questions.append(
                {
                    **question,
                    "answer_html": answer_html,
                    "answer_text": _answer_text_from_html(answer_html),
                }
            )
        rendered_sections.append(
            {
                **section,
                "questions": tuple(rendered_questions),
            }
        )
    return tuple(rendered_sections)


def rendered_faq_sections(course_slug: str) -> tuple[dict[str, Any], ...]:
    """Return pre-rendered FAQ sections for *course_slug* at the current sync stamp."""

    return _rendered_faq_sections(faq_sync_stamp(), course_slug)


_FAQ_MODULE_SHARED_CACHE: SharedTTLCache[
    tuple[tuple[int, str], str, str], dict[str, Any] | None
] = SharedTTLCache(
    "faq-rendered-module",
    ttl_seconds=3600,
)


def _build_rendered_faq_module(
    stamp: tuple[int, str],
    course_slug: str,
    section_id: str,
) -> dict[str, Any] | None:
    courses = _faq_synced_catalogue(stamp)["courses"]
    course = next((held for held in courses if held["slug"] == course_slug), None)
    if course is None:
        return None
    section = next((held for held in course["sections"] if held["id"] == section_id), None)
    if section is None:
        return None
    markdown_renderer = _faq_course_markdown(stamp, course_slug)
    rendered_questions: list[dict[str, Any]] = []
    for question in section["questions"]:
        answer_html = render_faq_answer(question, markdown_renderer=markdown_renderer)
        rendered_questions.append(
            {
                **question,
                "answer_html": answer_html,
                "answer_text": _answer_text_from_html(answer_html),
            }
        )
    return {**section, "questions": tuple(rendered_questions)}


@lru_cache(maxsize=256)
def _rendered_faq_module(
    stamp: tuple[int, str],
    course_slug: str,
    section_id: str,
) -> dict[str, Any] | None:
    """Return one pre-rendered FAQ section, bound to one synced state.

    A module page draws a single section, so only that section's answers are
    rendered here -- not the rest of the course's. ``None`` when the course or
    the section id is unknown at that state.
    """

    if not stamp[0]:
        return None
    return _FAQ_MODULE_SHARED_CACHE.get_or_compute(
        (stamp, course_slug, section_id),
        lambda: _build_rendered_faq_module(stamp, course_slug, section_id),
    )


def rendered_faq_module(course_slug: str, section_id: str) -> dict[str, Any] | None:
    """Return one pre-rendered FAQ section at the current sync stamp, or ``None``."""

    return _rendered_faq_module(faq_sync_stamp(), course_slug, section_id)


@lru_cache(maxsize=64)
def _rendered_faq_preview_questions(
    stamp: tuple[int, str],
    course_slug: str,
    limit: int,
) -> tuple[tuple[dict[str, Any], dict[str, Any]], ...]:
    """Return the first *limit* pre-rendered (question, section) pairs for *course_slug*."""

    if limit <= 0:
        return ()
    courses = _faq_synced_catalogue(stamp)["courses"]
    course = next((held for held in courses if held["slug"] == course_slug), None)
    if course is None:
        return ()
    markdown_renderer = _faq_course_markdown(stamp, course_slug)
    result: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for section in course["sections"]:
        for question in section["questions"]:
            answer_html = render_faq_answer(question, markdown_renderer=markdown_renderer)
            result.append(
                (
                    {
                        **question,
                        "answer_html": answer_html,
                        "answer_text": _answer_text_from_html(answer_html),
                    },
                    section,
                )
            )
            if len(result) >= limit:
                return tuple(result)
    return tuple(result)


def rendered_faq_preview_questions(
    course_slug: str,
    limit: int,
) -> tuple[tuple[dict[str, Any], dict[str, Any]], ...]:
    """Return the first *limit* pre-rendered (question, section) pairs at the current sync stamp."""

    return _rendered_faq_preview_questions(faq_sync_stamp(), course_slug, limit)


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def faq_answer_text(question: dict[str, Any]) -> str:
    precomputed = question.get("answer_text")
    if isinstance(precomputed, str) and (precomputed or not question.get("answer_html")):
        return precomputed
    answer_html = question.get("answer_html")
    if not isinstance(answer_html, str):
        answer_html = render_faq_answer(question)
    parser = _TextExtractor()
    parser.feed(answer_html)
    return " ".join(" ".join(parser.parts).split())


def faq_asset_content_type(path: Path) -> str:
    return mimetypes.guess_type(path.name)[0] or "application/octet-stream"
