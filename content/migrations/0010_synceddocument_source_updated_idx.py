"""Add concurrent (source, updated_at, id) index on SyncedDocument for sync stamps."""

from __future__ import annotations

from django.db import migrations, models

from core.migration_operations import AddIndexConcurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("content", "0009_social_image"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="synceddocument",
            index=models.Index(
                fields=("source", "updated_at", "id"),
                name="synced_doc_source_updated_idx",
            ),
        ),
    ]
