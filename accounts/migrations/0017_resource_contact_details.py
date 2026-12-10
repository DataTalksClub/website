"""Keep submitted resource contact details with the existing pending signup."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0016_course_interest_signup")]

    operations = [
        migrations.AddField(
            model_name="courseinterestsignup",
            name="contact_details",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
