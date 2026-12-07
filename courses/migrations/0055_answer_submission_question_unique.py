"""Add zero-downtime unique constraint on Answer(submission, question)."""

from __future__ import annotations

from django.db import migrations, models

from core.migration_operations import AddUniqueConstraintConcurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("courses", "0054_concurrent_perf_indexes"),
    ]

    operations = [
        AddUniqueConstraintConcurrently(
            model_name="answer",
            constraint=models.UniqueConstraint(
                fields=("submission", "question"),
                name="courses_answer_submission_question_uq",
            ),
        ),
    ]
