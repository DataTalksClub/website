# Mail template source tracking: a CLI-published Relay version survives a
# deploy whose email_templates/ copy is unchanged. Both columns are additive
# and nullable/defaulted, so the previous image keeps working on rollback.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0013_pending_newsletter_signup"),
    ]

    operations = [
        migrations.AddField(
            model_name="mailtemplatepublication",
            name="source_digest",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="mailtemplatepublication",
            name="source_version",
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
    ]
