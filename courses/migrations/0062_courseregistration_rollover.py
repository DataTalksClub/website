from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("courses", "0061_email_verification_download_link"),
    ]

    operations = [
        # Existing rows keep today's behaviour: a "next cohort" registration
        # is attached to the cohort its campaign opens (registration_attach).
        migrations.AddField(
            model_name="courseregistration",
            name="rollover",
            field=models.BooleanField(
                default=True,
                help_text=(
                    "For a registration made while the campaign promotes no cohort "
                    "(course empty): move it into the next live cohort when one is "
                    "opened (courses.services.self_paced). Only confirmed rows are "
                    "enrolled and emailed."
                ),
            ),
        ),
        migrations.AddField(
            model_name="courseregistration",
            name="rolled_over_at",
            field=models.DateTimeField(
                blank=True,
                help_text=(
                    "When opening a cohort rolled this confirmed registration into it."
                ),
                null=True,
            ),
        ),
    ]
