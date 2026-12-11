"""Search over one course's published FAQ questions.

The index is a ``zerosearch`` BM25-lite inverted index fitted once per synced
state and course, over the question text and the answer's plain text, so a
query only scores the questions that contain one of its terms.
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from zerosearch import DEFAULT_STOP_WORDS, Index, tokenize  # type: ignore[import-untyped]

from .faq_data import _rendered_faq_sections, faq_sync_stamp

#: The most results one search page draws.
FAQ_SEARCH_RESULT_LIMIT = 20

#: The longest query a search reads; the rest of a longer one is ignored.
FAQ_SEARCH_QUERY_MAX_CHARS = 200

#: The most answer text, in characters, one result row shows.
_SNIPPET_CHARS = 200
#: How much of its sentence an excerpt keeps before the marked term.
_SNIPPET_LEAD = 60
_QUESTION_BOOST = 3.0
_SENTENCE = re.compile(r"(?<=[.!?])\s+")
_SENTENCE_END = ".!?"


@dataclass(frozen=True, slots=True)
class FaqSearchResult:
    """One question matching a reader's query, as the results page draws it."""

    id: str
    question: str
    question_html: str
    snippet_html: str
    url: str
    module_id: str
    module_name: str
    module_path: str


def _tokens(text: str) -> list[str]:
    """zerosearch's tokens with a sentence-final period folded away.

    The stock tokenizer keeps ``.`` inside a token, so ``deadline.`` at the end
    of a sentence is another term than ``deadline`` and a search for the word
    skips that answer; one indexed token in twenty ends that way. The index and
    every query both read through this one function, so they tokenise alike.
    """

    return [
        token
        for token in (raw.rstrip(".") for raw in tokenize(text))
        if len(token) > 1 and token not in DEFAULT_STOP_WORDS
    ]


def _terms_pattern(terms: tuple[str, ...]) -> re.Pattern[str]:
    return re.compile("|".join(re.escape(term) for term in terms), re.IGNORECASE)


def _mark_terms(text: str, pattern: re.Pattern[str]) -> str:
    """Escape one run of source text and wrap each matched term in ``<mark>``.

    The marking happens on the plain text and the escaping on each fragment, so a
    term that looks like the middle of an entity ("amp", "lt") can never mark the
    escaping this function itself introduced.
    """

    if not text:
        return ""
    parts: list[str] = []
    cursor = 0
    for match in pattern.finditer(text):
        parts.append(html.escape(text[cursor : match.start()]))
        parts.append(f"<mark>{html.escape(match.group(0))}</mark>")
        cursor = match.end()
    parts.append(html.escape(text[cursor:]))
    return "".join(parts)


def _sentences(text: str) -> Iterator[tuple[int, int]]:
    """Yield the ``[start, end)`` span of each sentence in *text*."""

    start = 0
    for boundary in _SENTENCE.finditer(text):
        yield start, boundary.start()
        start = boundary.end()
    yield start, len(text)


def _excerpt(text: str, start: int, end: int, anchor: int) -> str:
    """Return up to ``_SNIPPET_CHARS`` characters of ``text[start:end]`` around ``anchor``.

    A span longer than that is cut around the term instead of from its first
    word, a cut never splits a word, and each edge that leaves the rest of the
    answer cut off carries an ellipsis.
    """

    last = min(end, max(start, anchor - _SNIPPET_LEAD) + _SNIPPET_CHARS)
    first = max(start, last - _SNIPPET_CHARS)
    if first > start and text[first - 1] != " ":
        space = text.find(" ", first, anchor)
        if space != -1:
            first = space + 1
    if last < end and text[last - 1] != " ":
        space = text.rfind(" ", anchor, last)
        if space != -1:
            last = space
    lead = "…" if first else ""
    tail = "…" if last < len(text) and text[last - 1] not in _SENTENCE_END else ""
    return f"{lead}{text[first:last]}{tail}"


def _snippet(text: str, pattern: re.Pattern[str]) -> str:
    """Return an excerpt of the answer around the first sentence that holds a term.

    A hit can match on its question alone, so when no sentence holds a term the
    excerpt is the answer's opening instead.
    """

    for start, end in _sentences(text):
        match = pattern.search(text, start, end)
        if match is not None:
            return _excerpt(text, start, end, match.start())
    return _excerpt(text, 0, len(text), 0)


@dataclass(frozen=True, slots=True)
class _FaqSearchIndex:
    """One course's fitted index and the questions its hits point back to."""

    index: Index
    questions: dict[str, tuple[dict[str, Any], dict[str, Any]]]


@lru_cache(maxsize=16)
def _faq_search_index(stamp: tuple[int, str], course_slug: str) -> _FaqSearchIndex | None:
    """Fit the search index of one course, bound to one synced state.

    The key names the synced state the index was fitted from: a sync changes
    the stamp, so a warmed index never answers a search from questions the
    current rows do not publish, and the index refits instead of serving
    stale hits (audit ARC-02). ``None`` when the course is unknown or has no
    published question.
    """

    questions: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    documents: list[dict[str, str]] = []
    for section in _rendered_faq_sections(stamp, course_slug):
        for question in section["questions"]:
            questions[question["id"]] = (question, section)
            documents.append(
                {
                    "id": question["id"],
                    "question": question["question"],
                    "answer": question["answer_text"],
                    "module_id": section["id"],
                }
            )
    if not documents:
        return None
    index = Index(text_fields=["question", "answer"], keyword_fields=["id"], tokenizer=_tokens)
    return _FaqSearchIndex(index.fit(documents), questions)


def faq_search(
    course_slug: str,
    query: str,
    *,
    limit: int = FAQ_SEARCH_RESULT_LIMIT,
) -> tuple[FaqSearchResult, ...]:
    """Return the course's questions matching *query*, best first.

    A question's own wording counts three times its answer, so asking the way
    the course asked finds that question first; ``zerosearch`` ranks the rest
    by score and breaks ties by the order the source publishes the questions.
    """

    query = query.strip()[:FAQ_SEARCH_QUERY_MAX_CHARS]
    terms = tuple(dict.fromkeys(_tokens(query)))
    if not terms or limit <= 0:
        return ()
    stamp = faq_sync_stamp()
    if not stamp[0]:
        return ()
    pattern = _terms_pattern(terms)
    search_index = _faq_search_index(stamp, course_slug)
    if search_index is None:
        return ()
    hits = search_index.index.search(
        query, boost_dict={"question": _QUESTION_BOOST, "answer": 1.0}, num_results=limit
    )
    results: list[FaqSearchResult] = []
    for hit in hits:
        found = search_index.questions.get(str(hit.get("id")))
        if found is None:
            continue
        question, section = found
        results.append(
            FaqSearchResult(
                id=question["id"],
                question=question["question"],
                question_html=_mark_terms(question["question"], pattern),
                snippet_html=_mark_terms(_snippet(question["answer_text"], pattern), pattern),
                url=question["path"],
                module_id=section["id"],
                module_name=section["name"],
                module_path=section["path"],
            )
        )
    return tuple(results)
