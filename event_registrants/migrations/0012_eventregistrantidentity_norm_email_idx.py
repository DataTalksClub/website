"""Add concurrent normalized_email index on EventRegistrantIdentity."""

from __future__ import annotations

from django.db import migrations, models

from core.migration_operations import AddIndexConcurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("event_registrants", "0011_eventregistration_event_reg_attending_evt_ident_idx"),
    ]

    operations = [
        migrations.RenameIndex(
            model_name="eventregistration",
            old_name="event_reg_attending_evt_ident_idx",
            new_name="evt_reg_attending_evt_id_idx",
        ),
        AddIndexConcurrently(
            model_name="eventregistrantidentity",
            index=models.Index(
                fields=("normalized_email",),
                name="event_reg_ident_norm_email_idx",
            ),
        ),
    ]
