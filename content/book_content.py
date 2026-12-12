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

__all__ = [
    "BookMessage",
    "BookThread",
    "answered_question_count",
    "author_askers",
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
