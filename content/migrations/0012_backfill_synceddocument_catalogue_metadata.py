"""Backfill ``SyncedDocument.catalogue_metadata`` for existing split-kind rows."""

from __future__ import annotations

from django.db import migrations

from content.catalogue_metadata import METADATA_SPLIT_KINDS, build_catalogue_metadata


def backfill_catalogue_metadata(apps, schema_editor) -> None:
    del schema_editor
    SyncedDocument = apps.get_model("content", "SyncedDocument")
    batch: list = []
    queryset = SyncedDocument.objects.filter(content_kind__in=tuple(METADATA_SPLIT_KINDS)).only(
        "id", "content_kind", "record", "catalogue_metadata"
    )
    for doc in queryset.iterator(chunk_size=100):
        doc.catalogue_metadata = build_catalogue_metadata(doc.content_kind, doc.record)
        batch.append(doc)
        if len(batch) >= 100:
            SyncedDocument.objects.bulk_update(batch, ["catalogue_metadata"], batch_size=100)
            batch.clear()
    if batch:
        SyncedDocument.objects.bulk_update(batch, ["catalogue_metadata"], batch_size=100)


class Migration(migrations.Migration):
    dependencies = [
        ("content", "0011_synceddocument_catalogue_metadata"),
    ]

    operations = [
        migrations.RunPython(backfill_catalogue_metadata, migrations.RunPython.noop),
    ]
