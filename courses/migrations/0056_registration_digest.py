"""The application digest becomes the all-campaign registration digest.

The table never held a production row (the schedule was not in the
worker's allowlist), so the rename carries no history; it keeps the
one-row-per-Berlin-day contract and adds the confirmed/unconfirmed split
and the pending sign-ups each digest counted.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("courses", "0055_answer_submission_question_unique"),
    ]

    operations = [
        migrations.RenameModel(old_name="ApplicationDigest", new_name="RegistrationDigest"),
        migrations.RenameField(
            model_name="registrationdigest",
            old_name="application_count",
            new_name="total_count",
        ),
        migrations.RenameField(
            model_name="registrationdigest",
            old_name="application_ids",
            new_name="registration_ids",
        ),
        migrations.AddField(
            model_name="registrationdigest",
            name="confirmed_count",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="registrationdigest",
            name="unconfirmed_count",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="registrationdigest",
            name="pending_ids",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AlterField(
            model_name="registrationdigest",
            name="status",
            field=models.CharField(
                choices=[
                    ("sent", "Sent"),
                    ("skipped_empty", "Skipped (no new registrations)"),
                ],
                max_length=20,
            ),
        ),
    ]
