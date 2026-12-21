"""A finished PDF supplied by the content repository, in place of a drawn one.

The Academy draws its two PDFs from the synced program rows
(``academy.documents``).  When the content repository carries a finished file
for one of them -- a designed PDF under ``images/academy/documents/`` named
``<program>-syllabus-<lang>.pdf`` (the detailed syllabus sent by email) or
``<program>-overview-<lang>.pdf`` (the public short PDF) -- the same address
serves that file instead: the emailed signed link and the public overview link
do not change.  The file is an ordinary synced Academy media document, so
dropping it into the content repository is the whole step; removing it brings
the drawn PDF back.
"""

from __future__ import annotations

import logging

from content import catalogue
from content.media_store import MediaStoreError, media_store, read_media_object_cached

logger = logging.getLogger(__name__)

DIRECTORY = "images/academy/documents/"
SYLLABUS = "syllabus"
OVERVIEW = "overview"


def path_of(program: str, kind: str, lang: str) -> str:
    return f"{DIRECTORY}{program}-{kind}-{lang}.pdf"


def pdf(program: str, kind: str, lang: str) -> bytes | None:
    """The supplied file's bytes, or ``None`` when the content names none."""

    record = catalogue.media_at(f"/{path_of(program, kind, lang)}")
    if record is None or record.get("content_type") != "application/pdf":
        return None
    try:
        return read_media_object_cached(media_store(), record)
    except MediaStoreError as error:
        logger.warning(
            "academy_supplied_pdf_unavailable program=%s kind=%s lang=%s reason=%s",
            program,
            kind,
            lang,
            getattr(error, "reason", "unknown"),
        )
        return None
