"""Media parser: the published site images, from the trees the reviewed build copied.

The record rules are the projection builder's ``_copy_media`` and
``_copy_people_media`` rules: every file under the editorial repository's
``images/{posts,podcast,books}`` trees -- whether or not a published record
still points at it, because legacy assets are deliberately kept serving --
plus one image per published profile.  Each record carries the sha256 the
media store verifies the served bytes against, so the ``/images/`` route can
read these rows without weakening its fail-closed checksum contract.

The frozen corpus-wide inventory stays with the pinned-corpus gates; the
parser follows the repositories across commits.  The profile pictures ride
with the people parser (it already reads and allowlists the ``picture``
frontmatter); this module owns the record shape, the byte rules and the
upsert for both trees, including the upload of each object to the public media
store before its record is written.
"""

import io
import re
from pathlib import PurePosixPath
from typing import Any

from community_base.content_sync.orchestration import UpsertResult
from community_base.content_sync.parsers import SourceItem, register_parser
from PIL import Image, UnidentifiedImageError

from content import projection_helpers as builder
from content.media_store import MediaStoreError, ensure_media_object, media_store

from . import base

MEDIA_KIND = "media"
EDITORIAL_SOURCE_SLUG = "dtc-content"
PEOPLE_REPOSITORY = "DataTalksClub/content"
EDITORIAL_REPOSITORY = "DataTalksClub/content"
PEOPLE_MEDIA_PREFIX = "images/authors/"

#: The editorial tree prefixes the reviewed build copied media from.
EDITORIAL_MEDIA_PREFIXES = (
    "images/posts/",
    "images/podcast/",
    "images/books/",
    # The Academy pages' artwork: portraits, Open Graph cards, session QR codes.
    "images/academy/",
)
#: Extension to recorded content type, per ``_copy_media``.
MEDIA_CONTENT_TYPES = {
    ".gif": "image/gif",
    ".jpeg": "image/jpeg",
    ".jpg": "image/jpeg",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
}
#: The Academy tree also publishes session slide decks as PDF documents
#: (``images/academy/**/*.pdf``); no other tree accepts a PDF.
ACADEMY_MEDIA_PREFIX = "images/academy/"
ACADEMY_MEDIA_CONTENT_TYPES = {**MEDIA_CONTENT_TYPES, ".pdf": "application/pdf"}
#: A profile picture never publishes as SVG, per ``_copy_people_media``; the
#: people tree has never carried WebP either, so it keeps its reviewed set.
PEOPLE_CONTENT_TYPES = {
    key: value for key, value in MEDIA_CONTENT_TYPES.items() if key not in {".svg", ".webp"}
}

#: The reviewed build reads media objects through a bounded read; the same
#: ceiling travels with the parser.
MAX_MEDIA_BYTES = 16 * 1024 * 1024

#: The reviewed build's unsafe-SVG scan, verbatim.
_UNSAFE_SVG = re.compile(
    r"<script\b|<style\b|<!doctype|<!entity|expression\s*\(|"
    r"url\s*\(\s*['\"]?(?:https?:|//|data:)|"
    r"\bon[a-z]+\s*=|\b(?:href|src)\s*=\s*['\"](?:https?:|//|data:)"
)


def media_payload_defect(suffix: str, payload: bytes) -> str | None:
    """The reviewed media signature rules, applied to one file's bytes."""

    if suffix in {".jpg", ".jpeg"} and not (
        payload.startswith(b"\xff\xd8\xff") and payload.endswith(b"\xff\xd9")
    ):
        return "JPEG media signature mismatch"
    if suffix == ".png" and not payload.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG media signature mismatch"
    if suffix == ".gif" and not payload.startswith((b"GIF87a", b"GIF89a")):
        return "GIF media signature mismatch"
    if suffix == ".webp" and not (payload[:4] == b"RIFF" and payload[8:12] == b"WEBP"):
        return "WebP media signature mismatch"
    if suffix == ".pdf" and not (payload.startswith(b"%PDF-") and b"%%EOF" in payload[-1024:]):
        return "PDF media signature mismatch"
    if suffix == ".svg":
        try:
            svg = payload.decode("utf-8")
        except UnicodeDecodeError:
            return "SVG media is not UTF-8"
        lowered = svg.casefold()
        if "<svg" not in lowered[:1000] or _UNSAFE_SVG.search(lowered):
            return "unsafe SVG media"
    return None


def media_item(
    checkout,
    relative: str,
    *,
    repository: str,
    content_types: dict[str, str],
) -> SourceItem:
    """One media record for one image file in the active checkout.

    The bytes are read once here: the payload rules are a parse-time refusal,
    and the digest they travel with is both the record's serving checksum and
    the row checksum an unchanged file is recognised by.
    """

    suffix = PurePosixPath(relative).suffix.lower()
    if suffix not in content_types:
        base.fail("media source path is outside the allowlist", relative)
    payload = checkout.read_bytes(relative)
    if len(payload) > MAX_MEDIA_BYTES:
        base.fail("media source exceeds the reviewed size bound", relative)
    defect = media_payload_defect(suffix, payload)
    if defect is not None:
        base.fail(defect, relative)
    record: dict[str, Any] = {
        "record_key": relative,
        "slug": relative,
        "public_path": f"/{relative}",
        "content_type": content_types[suffix],
        "provenance": builder._provenance(
            repository=repository,
            revision=checkout.commit_sha,
            source_path=relative,
            source_key=relative,
            checksum=builder._sha256_bytes(payload),
        ),
    }
    if suffix in {".jpg", ".jpeg", ".png", ".gif", ".webp"}:
        try:
            with Image.open(io.BytesIO(payload)) as img:
                record["width"], record["height"] = img.size
        except (UnidentifiedImageError, OSError):
            pass
    return SourceItem(
        key=relative,
        path=relative,
        data={"kind": MEDIA_KIND, "record": record, "checksum": record["provenance"]["checksum"]},
    )


def is_media_item(item: SourceItem) -> bool:
    return item.data.get("kind") == MEDIA_KIND


def upsert_media_item(item: SourceItem, source) -> UpsertResult:
    """Upload one media object, then write the record that serves it.

    The bytes go to the site's own public media store -- ``content.media_store``,
    the store ``/images/`` reads -- at the record's path-mirrored key, not through
    the engine's ``media`` boundary, whose keys the read side never resolves.  The
    upload comes first and fails closed: when it does not land, the parser raises
    before the row is created or changed, so no published record points at missing
    bytes and the sync reports the item as an error.  An object already stored
    with the record's checksum is not uploaded again.
    """

    record = item.data["record"]
    payload = base.active_checkout().read_bytes(record["record_key"])
    try:
        ensure_media_object(media_store(), record, payload)
    except MediaStoreError as error:
        base.fail(f"media object upload failed ({error.reason})", record["record_key"])
    document, action = base.upsert_document(
        source,
        content_kind=MEDIA_KIND,
        stable_key=record["record_key"],
        slug=record["slug"],
        title=record["record_key"],
        summary="",
        public_path=record["public_path"],
        source_path=record["provenance"]["source_path"],
        checksum=item.data["checksum"],
        record=record,
    )
    return UpsertResult(document, action)


class MediaParser:
    def discover(self, checkout, source):
        if source.slug != EDITORIAL_SOURCE_SLUG:
            return []
        base.activate(checkout)
        found = sorted(
            str(relative)
            for relative in checkout.files()
            if str(relative).startswith(EDITORIAL_MEDIA_PREFIXES)
        )
        return [
            media_item(
                checkout,
                relative,
                repository=EDITORIAL_REPOSITORY,
                content_types=(
                    ACADEMY_MEDIA_CONTENT_TYPES
                    if relative.startswith(ACADEMY_MEDIA_PREFIX)
                    else MEDIA_CONTENT_TYPES
                ),
            )
            for relative in found
        ]

    def upsert(self, item: SourceItem, source, media) -> UpsertResult:
        return upsert_media_item(item, source)

    def soft_delete_missing(self, seen_keys: set[str], source) -> int:
        if source.slug != EDITORIAL_SOURCE_SLUG:
            return 0
        return base.delete_missing(
            source, MEDIA_KIND, seen_keys, key_prefixes=EDITORIAL_MEDIA_PREFIXES
        )


register_parser(MEDIA_KIND, MediaParser())
