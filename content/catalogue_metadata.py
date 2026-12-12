"""Lightweight catalogue metadata projection for ``SyncedDocument`` rows.

Editorial and profile ``SyncedDocument.record`` JSONB blobs carry multi-kilobyte
bodies (podcast transcripts ~56 KB each, book Q&A archives ~20 KB each, article
and profile ``blocks``).  List, hub, homepage, and count queries never render
those bodies, so storing a stripped ``catalogue_metadata`` JSONB column lets
catalogue lists read only lightweight metadata while detail views load the full
``record`` for a single row on demand.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Mapping
from typing import Any

#: SyncedDocument ``content_kind`` values whose full ``record`` JSONB carries a
#: heavy body/transcript/archive that list paths do not need.
METADATA_SPLIT_KINDS = frozenset({"article", "podcast", "book"})

#: Heavy top-level keys omitted from ``catalogue_metadata`` per content kind.
HEAVY_RECORD_KEYS: dict[str, frozenset[str]] = {
    "podcast": frozenset({"transcript", "transcript_provenance"}),
    "article": frozenset({"blocks"}),
    "book": frozenset({"archive"}),
}

# Mirrors ``content.topic_reading._CITED_PATH`` so reverse-citation lookup
# never has to deserialize all article ``blocks`` at request time.
CITED_PATH_PATTERN = re.compile(
    r'(?:\]\(|href=\\?")(?:https://datatalks\.club)?(/(?:wiki|docs)/[^)"\s#?\\]+)'
)


_TIMESTAMP_LABEL_MAX_LENGTH = 160


def _format_seconds(seconds: int | float) -> str:
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, seconds_part = divmod(remainder, 60)
    return f"{hours}:{minutes:02d}:{seconds_part:02d}" if hours else f"{minutes}:{seconds_part:02d}"


def _duration_label(seconds: float) -> str:
    minutes = round(seconds / 60)
    return f"{minutes} min" if minutes >= 1 else "<1 min"


def transcript_max_seconds_from_entries(transcript: object) -> int | float | None:
    """Maximum numeric timestamp in seconds across transcript entries."""

    if not isinstance(transcript, (list, tuple)):
        return None
    seconds = [
        entry["sec"]
        for entry in transcript
        if isinstance(entry, Mapping)
        and isinstance(entry.get("sec"), (int, float))
        and not isinstance(entry.get("sec"), bool)
    ]
    return max(seconds) if seconds else None


def transcript_minutes_from_entries(transcript: object) -> int | None:
    """Rounded episode length in minutes from timed transcript entries."""

    max_seconds = transcript_max_seconds_from_entries(transcript)
    return round(max_seconds / 60) if max_seconds is not None else None


def transcript_chapters_from_entries(transcript: object) -> list[dict[str, Any]] | None:
    """Derive compact chapter metadata matching ``podcast_content._timestamp_entries``.

    Returns ``None`` if ``transcript`` is malformed so detail views fall back to
    loading and validating the full record.  A valid transcript with no section
    headers returns ``[]``.
    """

    if not transcript:
        return []
    if not isinstance(transcript, (list, tuple)):
        return None

    parsed: list[tuple[bool, str, int | float | None, str, str]] = []
    max_line_seconds: int | float | None = None
    for index, raw_entry in enumerate(transcript):
        if not isinstance(raw_entry, Mapping):
            return None
        header = raw_entry.get("header") or ""
        line = raw_entry.get("line") or ""
        if header and line:
            return None
        if header:
            if not isinstance(header, str) or not header.strip():
                return None
            parsed.append((True, header.strip(), None, "", f"transcript-entry-{index}"))
            continue
        if not isinstance(line, str) or not line.strip():
            return None
        seconds = raw_entry.get("sec")
        if seconds is not None and (
            isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds < 0
        ):
            return None
        raw_time = raw_entry.get("time") or ""
        if raw_time and (not isinstance(raw_time, str) or not raw_time.strip()):
            return None
        time = raw_time.strip() if isinstance(raw_time, str) else ""
        if not time and seconds is not None:
            time = _format_seconds(seconds)
        who = raw_entry.get("who") or ""
        if who and (not isinstance(who, str) or not who.strip()):
            return None
        if seconds is not None and (max_line_seconds is None or seconds > max_line_seconds):
            max_line_seconds = seconds
        parsed.append((False, line.strip(), seconds, time, f"transcript-entry-{index}"))

    markers: dict[int, tuple[int | float, str]] = {}
    candidate: tuple[int | float, str] | None = None
    for index in range(len(parsed) - 1, -1, -1):
        is_header, text, seconds, time, _anchor = parsed[index]
        if is_header:
            if candidate is not None:
                markers[index] = candidate
            candidate = None
            continue
        if text and time and seconds is not None:
            candidate = (seconds, time)

    chapters: list[dict[str, Any]] = []
    for index, (is_header, text, _seconds, _time, anchor) in enumerate(parsed):
        if not is_header:
            continue
        if not text or len(text) > _TIMESTAMP_LABEL_MAX_LENGTH:
            continue
        marker = markers.get(index)
        if marker is None:
            continue
        marker_seconds, marker_time = marker
        chapters.append(
            {
                "label": " ".join(text.split()),
                "seconds": marker_seconds,
                "time": marker_time,
                "anchor": anchor,
            }
        )

    for position, chapter in enumerate(chapters):
        following = (
            chapters[position + 1]["seconds"] if position + 1 < len(chapters) else max_line_seconds
        )
        start = chapter["seconds"]
        chapter["duration"] = (
            _duration_label(following - start)
            if following is not None and start is not None and following > start
            else ""
        )
    return chapters


# --- Book of the Week Q&A counting ------------------------------------------
# The rule a book's answered-question count follows, shared by this projection
# and the book page (``content.book_content``).  It lives here because
# historical migrations load this module, which therefore imports no
# application code (``test_support/tests/test_migrations.py``).


def book_name_key(name: object) -> str:
    return " ".join(str(name or "").split()).casefold()


#: Letters NFKD cannot decompose, mapped to their ASCII base first.
_NON_DECOMPOSABLE = str.maketrans(
    {
        "ı": "i",
        "İ": "i",
        "ł": "l",
        "Ł": "l",
        "ø": "o",
        "Ø": "o",
        "đ": "d",
        "Đ": "d",
        "ð": "d",
        "Ð": "d",
        "þ": "th",
        "Þ": "th",
        "ß": "ss",
        "æ": "ae",
        "Æ": "ae",
        "œ": "oe",
        "Œ": "oe",
        "ŋ": "n",
        "Ŋ": "n",
    }
)


def book_flat_name(name: object) -> str:
    """The squash-folded form that matches a written name to an author key.

    Author keys are usually the display name without spaces (``angelicaloduca``)
    but sometimes a shortened form (``douglasgray`` for "Doug Gray"); this is a
    best-effort match for the keys-only readers that never see the profiles.
    Diacritics fold to ASCII first (``Yıldırım`` matches ``savasyildirim``).
    The precise profile-name match in :func:`content.book_content.book_threads`
    stays authoritative for rendering.
    """

    base = book_name_key(name).translate(_NON_DECOMPOSABLE)
    folded = unicodedata.normalize("NFKD", base)
    folded = "".join(ch for ch in folded if not unicodedata.combining(ch))
    return "".join(ch for ch in folded if ch.isalnum())


def author_askers(archive: object, author_keys: object) -> set[str]:
    """The squash-folded asker names that match one of the book's author keys."""

    if not isinstance(archive, (list, tuple)) or not isinstance(author_keys, (list, tuple)):
        return set()
    authors = {book_flat_name(key) for key in author_keys}
    authors.discard("")
    return {
        book_flat_name(thread.get("name"))
        for thread in archive
        if isinstance(thread, Mapping) and book_flat_name(thread.get("name")) in authors
    }


def answered_question_count(archive: object, author_keys: object = ()) -> int:
    """How many question threads someone other than the asker replied to.

    A thread nobody answered, a thread whose only replies are the asker's own
    follow-ups, and a discussion the author opened themselves are not answered
    questions.
    """

    if not isinstance(archive, (list, tuple)):
        return 0
    starters = author_askers(archive, author_keys)
    answered = 0
    for thread in archive:
        if not isinstance(thread, Mapping):
            continue
        if book_flat_name(thread.get("name")) in starters:
            continue
        asker = thread.get("name")
        replies = thread.get("replies") or ()
        if any(isinstance(reply, Mapping) and reply.get("name") != asker for reply in replies):
            answered += 1
    return answered


def answered_question_count_from_archive(archive: object, author_keys: object = ()) -> int:
    """Count of real question threads with at least one non-asker reply.

    The author's own discussion starters are not questions
    (:func:`answered_question_count`, which the book page reads too).
    """

    return answered_question_count(archive, author_keys)


def extract_cited_paths(blocks: object) -> list[str]:
    """Distinct ``/wiki/...`` and ``/docs/...`` paths linked from article blocks."""

    if not isinstance(blocks, (list, tuple)) or not blocks:
        return []
    text = json.dumps(blocks, ensure_ascii=False)
    return [cited.rstrip("/") for cited in dict.fromkeys(CITED_PATH_PATTERN.findall(text))]


def build_catalogue_metadata(content_kind: str, record: Any) -> dict[str, Any]:
    """Return the lightweight metadata dict stored alongside ``record``."""

    if content_kind not in METADATA_SPLIT_KINDS or not isinstance(record, Mapping):
        return {}
    omitted = HEAVY_RECORD_KEYS[content_kind]
    metadata: dict[str, Any] = {key: value for key, value in record.items() if key not in omitted}
    if content_kind == "podcast":
        transcript = record.get("transcript")
        metadata["has_transcript"] = bool(transcript)
        metadata["transcript_minutes"] = transcript_minutes_from_entries(transcript)
        metadata["transcript_max_seconds"] = transcript_max_seconds_from_entries(transcript)
        chapters = transcript_chapters_from_entries(transcript)
        if chapters is not None:
            metadata["transcript_chapters"] = chapters
    elif content_kind == "article":
        metadata["cited_paths"] = extract_cited_paths(record.get("blocks"))
    elif content_kind == "book":
        metadata["answered_count"] = answered_question_count_from_archive(
            record.get("archive"), record.get("authors", ())
        )
    return metadata
