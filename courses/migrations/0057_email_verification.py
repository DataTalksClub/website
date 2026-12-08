from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("courses", "0056_registration_digest"),
    ]

    operations = [
        migrations.CreateModel(
            name="EmailVerification",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("email_normalized", models.EmailField(max_length=254, unique=True)),
                (
                    "requested_at",
                    models.DateTimeField(
                        blank=True,
                        help_text="When the last confirmation request was sent to this address.",
                        null=True,
                    ),
                ),
                (
                    "confirmed_at",
                    models.DateTimeField(
                        blank=True,
                        help_text="When the owner first clicked one of our confirmation links.",
                        null=True,
                    ),
                ),
                (
                    "confirmed_by",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("registration_link", "Course registration link"),
                            ("pending_link", "New-visitor registration link"),
                            ("account_link", "Account email confirmation link"),
                            ("backfill", "Earlier confirmation click (backfilled)"),
                        ],
                        max_length=32,
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "verbose_name": "registration email verification",
            },
        ),
    ]
