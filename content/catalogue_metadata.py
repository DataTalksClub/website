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


def transcript_minutes_from_entries(transcript: object) -> int | None:
    """Rounded episode length in minutes from timed transcript entries."""

    if not isinstance(transcript, (list, tuple)):
        return None
    seconds = [
        entry["sec"]
        for entry in transcript
        if isinstance(entry, Mapping)
        and isinstance(entry.get("sec"), (int, float))
        and not isinstance(entry.get("sec"), bool)
    ]
    return round(max(seconds) / 60) if seconds else None


def answered_question_count_from_archive(archive: object) -> int:
    """Count of book Q&A threads with at least one non-asker reply."""

    if not isinstance(archive, (list, tuple)):
        return 0
    answered = 0
    for thread in archive:
        if not isinstance(thread, Mapping):
            continue
        asker = thread.get("name")
        replies = thread.get("replies") or ()
        if any(isinstance(reply, Mapping) and reply.get("name") != asker for reply in replies):
            answered += 1
    return answered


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
    elif content_kind == "article":
        metadata["cited_paths"] = extract_cited_paths(record.get("blocks"))
    elif content_kind == "book":
        metadata["answered_count"] = answered_question_count_from_archive(record.get("archive"))
    return metadata
