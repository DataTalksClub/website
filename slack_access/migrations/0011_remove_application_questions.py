"""Drop the removed Slack request questionnaire columns (intake 2955fb98).

0010 copied the useful value (the ``what`` bio) into an empty profile bio;
staff review reads the bio from the profile, so the columns go entirely.
Pending applications keep working: the request needs no questionnaire data.
"""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("slack_access", "0010_application_bio_to_profile")]

    operations = [
        migrations.RemoveField(model_name="application", name="who"),
        migrations.RemoveField(model_name="application", name="work"),
        migrations.RemoveField(model_name="application", name="what"),
    ]
