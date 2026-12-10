"""Shared plumbing for the site parsers registered with the package engine.

The package orchestration calls, per registered parser, ``discover`` then
``upsert`` per item then ``soft_delete_missing``.  The record JSON these
parsers build is the same projection shape ``content/projection_helpers.py``
emits, so the staged catalogue and the synced rows stay structurally comparable
and the D2.2c cutover reads the rows without a second translation.

The record helpers are imported from ``content.projection_helpers`` instead of
copied: it is the reviewed definition of these record shapes.
"""

import json
from contextvars import ContextVar
from typing import NoReturn

from community_base.content_sync.checkout import ImmutableCheckout
from django.db.models import Q

from content import projection_helpers as builder
from content.models import SyncedDocument

_active_checkout: ContextVar[ImmutableCheckout | None] = ContextVar(
    "content_sync_active_checkout", default=None
)


class ContentParserError(ValueError):
    """A source file failed its parse rules; the sync surfaces it as one bounded error."""


def activate(checkout):
    """Bind the checkout for this sync; ``upsert`` reads it because the package
    parser protocol does not hand the checkout past ``discover``."""

    return _active_checkout.set(checkout)


def active_checkout() -> ImmutableCheckout:
    checkout = _active_checkout.get()
    if checkout is None:
        raise RuntimeError("No active content sync checkout; upsert requires discover first")
    return checkout


def fail(code: str, source_path: str) -> NoReturn:
    raise ContentParserError(f"{code}: {source_path}")


def checksum_of(checkout, relative_path: str) -> str:
    return builder._sha256_bytes(checkout.read_bytes(relative_path))


#: The provenance fields that name the commit a record was read at.  They
#: change on every push, so change detection leaves them out: a commit that
#: does not touch any of a record's inputs leaves the row (and its recorded
#: revision) as it was.
_REVISION_FIELDS = frozenset({"revision", "source_url"})


def _without_revision(value):
    if isinstance(value, dict):
        provenance = "revision" in value and "source_key" in value
        return {
            key: _without_revision(item)
            for key, item in value.items()
            if not (provenance and key in _REVISION_FIELDS)
        }
    if isinstance(value, list):
        return [_without_revision(item) for item in value]
    return value


def record_checksum(source_checksum: str, record: dict) -> str:
    """Change-detection checksum for a record built from more than its own file.

    A podcast episode carries its transcript file and its resolved links to
    other episodes; an article carries the dimensions of the images it embeds.
    Hashing only the file the record was keyed on misses an edit to any of those
    other inputs (issue #464), so the checksum covers the whole derived record —
    every byte of every input that reaches the row — except the commit-scoped
    provenance fields, which would otherwise mark every row updated on every
    push.
    """

    payload = json.dumps(_without_revision(record), sort_keys=True, ensure_ascii=False)
    return builder._sha256_bytes(f"{source_checksum}|{payload}".encode())


def snapshot_path(checkout, relative_path: str):
    """Return the real file inside the immutable snapshot for Path-based helpers.

    The builder helpers read from disk; the checkout root is the private,
    already-snapshotted copy, so this never touches the source repository.
    """

    return checkout._validated_path(relative_path)


def upsert_document(
    source,
    *,
    content_kind,
    stable_key,
    slug,
    title,
    summary,
    public_path,
    source_path,
    checksum,
    record,
):
    """Write one parsed record; return ``(document, action)`` for the package result.

    The checksum decides the action: it must cover every input the record derives
    from (``record_checksum`` when that is more than one file), so an unchanged
    checksum means an unchanged row and the write is skipped.
    """

    values = {
        "slug": slug,
        "title": title,
        "summary": summary,
        "public_path": public_path,
        "source_path": source_path,
        "checksum": checksum,
        "record": record,
        "is_published": True,
    }
    document = SyncedDocument.objects.filter(
        source=source, content_kind=content_kind, stable_key=stable_key
    ).first()
    if document is None:
        return (
            SyncedDocument.objects.create(
                source=source,
                content_kind=content_kind,
                stable_key=stable_key,
                **values,
            ),
            "created",
        )
    if document.checksum == checksum:
        return document, "unchanged"
    for field, value in values.items():
        setattr(document, field, value)
    document.save()
    return document, "updated"


def delete_missing(
    source,
    content_kind,
    seen_keys: set[str],
    *,
    key_prefixes: tuple[str, ...] | None = None,
) -> int:
    queryset = SyncedDocument.objects.filter(source=source, content_kind=content_kind)
    if key_prefixes is not None:
        prefix_filter = Q()
        for prefix in key_prefixes:
            prefix_filter |= Q(stable_key__startswith=prefix)
        queryset = queryset.filter(prefix_filter)
    deleted, _ = queryset.exclude(stable_key__in=seen_keys).delete()
    return deleted
