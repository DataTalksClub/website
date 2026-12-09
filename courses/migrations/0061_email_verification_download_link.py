from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("courses", "0060_email_verification_event_link"),
    ]

    operations = [
        migrations.AlterField(
            model_name="emailverification",
            name="confirmed_by",
            field=models.CharField(
                blank=True,
                choices=[
                    ("registration_link", "Course registration link"),
                    ("pending_link", "New-visitor registration link"),
                    ("account_link", "Account email confirmation link"),
                    ("backfill", "Earlier confirmation click (backfilled)"),
                    ("event_link", "Event registration link"),
                    ("download_link", "Download confirmation link"),
                ],
                max_length=32,
            ),
        ),
    ]
