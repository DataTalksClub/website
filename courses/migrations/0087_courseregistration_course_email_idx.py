"""Index the cohort's distinct-registrant count (intake 91ac3fc5).

``registered_count`` on the cohort page and the cohort dashboard is
``COUNT(DISTINCT email_normalized) WHERE course_id = ?``.  With only the
``course_id`` foreign-key index PostgreSQL fetched every registration row of
the cohort from the heap (21k rows, 120-260 ms in prod); the pair lets it
answer from the index alone.
"""

from __future__ import annotations

from django.db import migrations, models

from core.migration_operations import AddIndexConcurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("courses", "0086_placement_homework_due_at"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="courseregistration",
            index=models.Index(
                fields=["course", "email_normalized"],
                name="courses_reg_course_email_idx",
            ),
        ),
    ]
