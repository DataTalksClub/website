"""Editorial composition for the Book of the Week Q&A on a book's page.

A book's ``archive`` is the week's ``#book-of-the-week`` Slack conversation as
the content repository records it: one thread per question, each with the
asker's name, the question text and the replies in order.  The page reads it as
an interview, so this module says, for every message, who wrote it and whether
that person is one of the book's authors -- the authors' replies are the
answers, everyone else's are follow-ups -- and splits each message on its
source line breaks into the paragraphs the writer typed.

An author is recognised by the written name on the reply matching the name of
one of the book's credited authors (the byline the page already shows), compared
without case or surrounding space.  Slack display names sometimes shorten the
byline ("Doug Gray" for "Douglas Gray"), so a name that matches no byline
falls back to the author keys the record carries (``douglasgray``), compared
squash-folded, and then to a token-prefix match (every written token starts
the byline token in the same position, with at least one token exact, so an
initial alone never matches).  Nothing is invented: a name matching nothing
stays a plain follow-up, and a thread nobody answered still shows its question.

Slack splits one answer into several messages when the writer presses enter
twice; consecutive replies by the same person read as one reply here, so the
author's chip heads an answer once rather than once per message.  A thread the
author opened themselves (a welcome post) is attributed to the author too.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

# The name folding and the answered-question rule live in the metadata
# projection, a module historical migrations load, so it must not import this
# read model; the page reads the same rule from there and the hub row and the
# book page keep agreeing.
from content.catalogue_metadata import (
    answered_question_count,
    author_askers,
)
from content.catalogue_metadata import book_flat_name as _flat
from content.catalogue_metadata import book_name_key as _key
from core.ttl_cache import TieredTTLCache

__all__ = [
    "BookMessage",
    "BookMessageView",
    "BookPageComposition",
    "BookThread",
    "BookThreadView",
    "answered_question_count",
    "author_askers",
    "book_page_composition",
    "book_page_composition_at",
    "book_threads",
    "question_count",
]


@dataclass(frozen=True)
class BookMessage:
    name: str
    paragraphs: tuple[str, ...]
    #: The author's credit (name, profile address) when the writer is an author.
    author: Mapping[str, Any] | None = None
    #: Who the writer is in this thread: "author" (an answer), "asker"
    #: (a follow-up by the person who asked), or "reader" (anyone else).
    role: str = "reader"


@dataclass(frozen=True)
class BookThread:
    anchor: str
    asker: str
    question: tuple[str, ...]
    replies: tuple[BookMessage, ...]
    #: The author's credit when an author opened the thread (a welcome post).
    asker_author: Mapping[str, Any] | None = None

    @property
    def answered_by_author(self) -> bool:
        return any(reply.author is not None for reply in self.replies)


def _paragraphs(text: object) -> tuple[str, ...]:
    if not isinstance(text, str):
        return ()
    return tuple(line.strip() for line in text.splitlines() if line.strip())


def question_count(archive: object, author_keys: object) -> int:
    """How many threads are real questions: every thread but the author's own starters."""

    if not isinstance(archive, (list, tuple)):
        return 0
    starters = author_askers(archive, author_keys)
    return sum(
        1
        for thread in archive
        if isinstance(thread, Mapping) and _flat(thread.get("name")) not in starters
    )


def book_threads(
    archive: object, author_profiles: Sequence[Mapping[str, Any]]
) -> tuple[BookThread, ...]:
    """The week's threads, each reply attributed to an author or to a reader."""

    if not isinstance(archive, (list, tuple)):
        return ()
    authors = {_key(author.get("name")): author for author in author_profiles}
    authors.pop("", None)
    by_key = {_flat(author.get("key")): author for author in author_profiles}
    by_key.pop("", None)
    by_tokens = {" ".join(_key(author.get("name")).split()): author for author in author_profiles}
    by_tokens.pop("", None)

    def token_prefix_match(name: str) -> Mapping[str, Any] | None:
        """A shortened display name against the byline tokens in position."""

        written = _key(name).split()
        if not written or any(len(token) < 2 for token in written):
            return None
        for byline, author in by_tokens.items():
            parts = byline.split()
            if len(parts) != len(written):
                continue
            if not any(w == p for w, p in zip(written, parts, strict=True)):
                continue
            if all(p.startswith(w) for w, p in zip(written, parts, strict=True)):
                return author
        return None

    def credit_for(name: str) -> Mapping[str, Any] | None:
        credit = authors.get(_key(name))
        if credit is None:
            credit = by_key.get(_flat(name))
        if credit is None:
            credit = token_prefix_match(name)
        return credit

    threads: list[BookThread] = []
    for thread in archive:
        if not isinstance(thread, Mapping):
            continue
        asker_key = _key(thread.get("name"))
        replies: list[BookMessage] = []
        for reply in thread.get("replies") or ():
            if not isinstance(reply, Mapping):
                continue
            name = str(reply.get("name") or "")
            paragraphs = _paragraphs(reply.get("text"))
            credit = credit_for(name)
            if credit is not None:
                role = "author"
            elif _key(name) == asker_key:
                role = "asker"
            else:
                role = "reader"
            if replies and _key(replies[-1].name) == _key(name):
                previous = replies.pop()
                replies.append(
                    BookMessage(
                        previous.name,
                        previous.paragraphs + paragraphs,
                        previous.author,
                        previous.role,
                    )
                )
                continue
            replies.append(BookMessage(name, paragraphs, credit, role))
        threads.append(
            BookThread(
                anchor=f"question-{len(threads) + 1}",
                asker=str(thread.get("name") or ""),
                question=_paragraphs(thread.get("text")),
                replies=tuple(replies),
                asker_author=credit_for(str(thread.get("name") or "")),
            )
        )
    return tuple(threads)


@dataclass(frozen=True)
class BookMessageView:
    """One reply as the page draws it: the name, the role, and rendered paragraphs.

    ``paragraphs_html`` is the source paragraphs run through the same
    ``public_text`` + ``slack_emphasis`` filter chain the template used to
    apply per paragraph, computed once per synced state instead of once per
    render.
    """

    name: str
    paragraphs_html: tuple[str, ...]
    #: The author's credit (name, profile address) when the writer is an author.
    author: Mapping[str, Any] | None = None
    #: Who the writer is in this thread: "author" (an answer), "asker"
    #: (a follow-up by the person who asked), or "reader" (anyone else).
    role: str = "reader"


@dataclass(frozen=True)
class BookThreadView:
    """One question thread as the page draws it, with rendered paragraphs."""

    anchor: str
    asker: str
    question_html: tuple[str, ...]
    replies: tuple[BookMessageView, ...]
    #: The author's credit when an author opened the thread (a welcome post).
    asker_author: Mapping[str, Any] | None = None

    @property
    def answered_by_author(self) -> bool:
        return any(reply.author is not None for reply in self.replies)


class _BookNotFound(Exception):
    """Sentinel raised inside ``TieredTTLCache.get_or_compute`` so 404s are never cached."""


@dataclass(frozen=True)
class BookPageComposition:
    """Everything ``book_detail`` derives from one book record, ready to draw."""

    summary_html: str
    summary_is_block: bool
    threads: tuple[BookThreadView, ...]
    question_count: int
    threads_html: str = ""
    book_meta: dict[str, Any] | None = None
    small_image_memo: tuple[tuple[str, dict[str, str]], ...] = ()


#: Cross-worker cache for one book page's derived composition (summary markup,
#: attributed and rendered threads, pre-rendered thread list HTML and hero
#: metadata).  Every thread is deterministic in the synced state, so one entry
#: per ``(public path, stamps)`` serves every worker until a content sync
#: replaces the generation.  The process-local tier keeps a steady-state render
#: to the one batched stamp prefetch; values must pickle (the shared tier); the
#: view dataclasses are module-level frozen dataclasses of strings, tuples and
#: plain mappings.
_BOOK_PAGE_CACHE: TieredTTLCache[Any, BookPageComposition] = TieredTTLCache(
    "book-page-composition",
    shared_ttl_seconds=600.0,
    invalidated_by_apps=frozenset({"content", "cb_content_sync"}),
)


def _render_paragraphs(paragraphs: tuple[str, ...]) -> tuple[str, ...]:
    """The source paragraphs as the page draws them, rendered once.

    Byte-identical to the template's ``{{ paragraph|public_text|slack_emphasis }}``:
    the same two pure functions in the same order, so the template draws the
    pre-rendered strings raw exactly as the filter chain's safe output.
    Safe strings pickle (the shared tier), so the entry keeps them.
    """

    from core.templatetags.public import public_text, slack_emphasis

    return tuple(slack_emphasis(public_text(paragraph)) for paragraph in paragraphs)


def _render_book_threads_html(threads: tuple[BookThreadView, ...]) -> str:
    """Pre-render ``<ol class="row-list book-threads">`` once per synced state.

    Each unique author's ``public/_person_chip.html`` is rendered at most once
    and reused across all of their replies instead of pushing 100+ Django
    template ``{% include %}`` frames on every book request.
    """

    if not threads:
        return ""
    from django.template.loader import render_to_string
    from django.utils.html import escape

    from content.person_chip import person_chip

    chip_html_by_author: dict[tuple[str, str], str] = {}

    def author_chip_html(author: Mapping[str, Any]) -> str:
        key = (str(author.get("name") or ""), str(author.get("public_path") or ""))
        cached = chip_html_by_author.get(key)
        if cached is not None:
            return cached
        rendered = str(
            render_to_string(
                "public/_person_chip.html",
                {"person": person_chip(author), "chip_role": "Author of the book"},
            )
        )
        chip_html_by_author[key] = rendered
        return rendered

    parts: list[str] = ['<ol class="row-list book-threads">']
    for thread in threads:
        parts.append(f'<li class="book-thread" id="{escape(thread.anchor)}" data-book-question>')
        parts.append('<div class="book-ask">')
        if thread.asker_author is not None:
            parts.append(f'<p class="book-speaker">{author_chip_html(thread.asker_author)}</p>')
            parts.append('<p class="book-asker">started the discussion</p>')
        else:
            parts.append(f'<p class="book-asker"><strong>{escape(thread.asker)}</strong> asked</p>')
        if thread.question_html:
            q_paragraphs = "".join(f"<p>{p_html}</p>" for p_html in thread.question_html)
            parts.append(f'<div class="book-question">{q_paragraphs}</div>')
        parts.append("</div>")
        if thread.replies:
            parts.append('<div class="book-replies">')
            for reply in thread.replies:
                reply_class = (
                    "book-reply-author" if reply.author is not None else "book-reply-reader"
                )
                parts.append(f'<div class="book-reply {reply_class}" data-book-answer>')
                if reply.author is not None:
                    parts.append(f'<p class="book-speaker">{author_chip_html(reply.author)}</p>')
                elif reply.role == "asker":
                    parts.append(
                        f'<p class="book-speaker">{escape(reply.name)} '
                        '<span class="book-followup">· follow-up</span></p>'
                    )
                else:
                    parts.append(f'<p class="book-speaker">{escape(reply.name)}</p>')
                if reply.paragraphs_html:
                    r_paragraphs = "".join(f"<p>{p_html}</p>" for p_html in reply.paragraphs_html)
                    parts.append(f'<div class="book-text">{r_paragraphs}</div>')
                parts.append("</div>")
            parts.append("</div>")
        parts.append("</li>")
    parts.append("</ol>")
    return "".join(parts)


def _compose_book_meta_and_images(
    book: Mapping[str, Any],
) -> tuple[dict[str, Any], tuple[tuple[str, dict[str, str]], ...]]:
    """Slim book metadata (without raw ``archive``) + prewarmed ``small_image`` entries.

    Enriching ``author_profiles`` with ``image_path`` and ``media_available``
    puts ``|person_chip`` on its composed fast path so a cold worker never
    reloads the 925-row people catalogue; prewarming the cover and author
    portrait ``small_image`` memo keys avoids reloading the 1,838-row media
    index inside ``render_ms``.
    """

    from content import media_variants
    from content.person_chip import person_chip

    memo_items: dict[str, dict[str, str]] = {}
    cover_path = str(book.get("cover_path") or "")
    image_path = str(book.get("image_path") or "")
    if cover_path and cover_path != image_path:
        memo_key = f"content.media_variants.small_image:{cover_path}:150:150px"
        memo_items[memo_key] = dict(media_variants.small_image(cover_path, 150, sizes="150px"))

    enriched_authors: list[dict[str, Any]] = []
    for raw_author in book.get("author_profiles") or ():
        if not isinstance(raw_author, Mapping):
            continue
        chip = person_chip(raw_author)
        enriched = {
            **raw_author,
            "image_path": chip.image_path,
            "media_available": chip.media_available,
        }
        enriched_authors.append(enriched)
        if chip.media_available and chip.image_path:
            p_key = f"content.media_variants.small_image:{chip.image_path}:96:72px"
            memo_items[p_key] = dict(media_variants.small_image(chip.image_path, 96, sizes="72px"))

    meta = {key: value for key, value in book.items() if key != "archive"}
    meta["author_profiles"] = enriched_authors
    return meta, tuple(memo_items.items())


def _install_small_image_memo(composition: BookPageComposition) -> BookPageComposition:
    if not composition.small_image_memo:
        return composition
    from core.request_cache import current_memo

    memo = current_memo()
    if memo is not None:
        for key, value in composition.small_image_memo:
            memo.setdefault(key, value)
    return composition


def _build_book_page_composition(book: Mapping[str, Any]) -> BookPageComposition:
    from content.article_content import render_body_markdown

    summary_html, summary_is_block = (
        render_body_markdown(book["summary"]) if book["summary"] else ("", False)
    )
    threads = book_threads(book["archive"], book["author_profiles"])
    thread_views = tuple(
        BookThreadView(
            anchor=thread.anchor,
            asker=thread.asker,
            question_html=_render_paragraphs(thread.question),
            replies=tuple(
                BookMessageView(
                    name=reply.name,
                    paragraphs_html=_render_paragraphs(reply.paragraphs),
                    author=reply.author,
                    role=reply.role,
                )
                for reply in thread.replies
            ),
            asker_author=thread.asker_author,
        )
        for thread in threads
    )
    book_meta, small_image_memo = _compose_book_meta_and_images(book)
    return BookPageComposition(
        summary_html=summary_html,
        summary_is_block=summary_is_block,
        threads=thread_views,
        question_count=question_count(book["archive"], book.get("authors", ())),
        threads_html=_render_book_threads_html(thread_views),
        book_meta=book_meta,
        small_image_memo=small_image_memo,
    )


def _book_stamps() -> tuple[tuple[int, str], tuple[int, str]]:
    from content import catalogue

    try:
        editorial_stamp = catalogue.synced_stamp(catalogue.EDITORIAL_SOURCE_SLUG)
    except Exception:
        editorial_stamp = (0, "")
    try:
        people_stamp = catalogue.synced_stamp(catalogue.PEOPLE_SOURCE_SLUG)
    except Exception:
        people_stamp = (0, "")
    return editorial_stamp, people_stamp


def book_page_composition(book: Mapping[str, Any]) -> BookPageComposition:
    """One book record's page composition, cached per synced state."""

    from core.request_cache import memoized

    public_path = str(book.get("public_path") or "")

    def read() -> BookPageComposition:
        editorial_stamp, people_stamp = _book_stamps()
        return _BOOK_PAGE_CACHE.get_or_compute(
            ("book-page", public_path, editorial_stamp, people_stamp),
            lambda: _build_book_page_composition(book),
        )

    return _install_small_image_memo(
        memoized(f"content.book_content.book_page_composition:{public_path}", read)
    )


def book_page_composition_at(public_path: str) -> BookPageComposition | None:
    """Look up or build a book page composition by canonical ``public_path``.

    Checking ``_BOOK_PAGE_CACHE`` on the prefetched stamps before touching
    ``catalogue.book_at`` lets a cold worker answer a warm shared entry with
    zero SQL queries; an unknown path raises a local sentinel inside the
    compute callback so 404s and legacy redirects are never written to Redis.
    """

    if not public_path:
        return None
    from content import catalogue
    from core.request_cache import memoized

    def read() -> BookPageComposition | None:
        editorial_stamp, people_stamp = _book_stamps()
        if not editorial_stamp[0]:
            return None

        def compute() -> BookPageComposition:
            book = catalogue.book_at(public_path)
            if book is None:
                raise _BookNotFound
            return _build_book_page_composition(book)

        try:
            return _BOOK_PAGE_CACHE.get_or_compute(
                ("book-page", public_path, editorial_stamp, people_stamp),
                compute,
            )
        except _BookNotFound:
            return None

    found = memoized(f"content.book_content.book_page_composition:{public_path}", read)
    return _install_small_image_memo(found) if found is not None else None
