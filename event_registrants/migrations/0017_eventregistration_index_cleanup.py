"""Drop the duplicate ``identity_id`` index; add the stamp and per-event status indexes.

``identity`` is a ForeignKey, so ``event_registrants_eventregistration_identity_id_*``
already indexes it and ``event_registrants_reg_identity`` was an exact duplicate.
Every operation runs ``CONCURRENTLY`` on PostgreSQL, so production reads and
writes are never blocked by a table lock.
"""

from django.db import migrations, models

from core.migration_operations import AddIndexConcurrently, RemoveIndexConcurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("event_registrants", "0016_event_art_satisfies_picture"),
    ]

    operations = [
        RemoveIndexConcurrently(
            model_name="eventregistration",
            name="event_registrants_reg_identity",
        ),
        AddIndexConcurrently(
            model_name="eventregistration",
            index=models.Index(fields=["updated_at"], name="evt_reg_updated_at_idx"),
        ),
        AddIndexConcurrently(
            model_name="eventregistration",
            index=models.Index(
                fields=["event", "provider", "status"], name="evt_reg_evt_prov_status_idx"
            ),
        ),
    ]
