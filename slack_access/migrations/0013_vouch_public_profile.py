from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("slack_access", "0012_shared_links")]

    operations = [
        migrations.AddField(
            model_name="application",
            name="vouch_profile_consented_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="application",
            name="vouch_display_name",
            field=models.CharField(blank=True, default="", max_length=150),
        ),
        migrations.AddField(
            model_name="application",
            name="vouch_bio",
            field=models.TextField(blank=True, default=""),
        ),
        migrations.AlterField(
            model_name="sharedlink",
            name="kind",
            field=models.CharField(
                choices=[
                    ("linkedin", "LinkedIn profile"),
                    ("github", "GitHub"),
                    ("x", "X"),
                    ("website", "Website"),
                    ("slack", "Slack profile"),
                    ("post", "Public post"),
                ],
                max_length=16,
            ),
        ),
    ]
