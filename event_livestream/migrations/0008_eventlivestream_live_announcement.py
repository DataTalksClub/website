from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("event_livestream", "0007_eventlivestream_feed_missing_since_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="eventlivestream",
            name="live_observed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="eventlivestream",
            name="announcement_broadcast_id",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="eventlivestream",
            name="announcement_state",
            field=models.CharField(blank=True, default="", max_length=12),
        ),
        migrations.AddField(
            model_name="eventlivestream",
            name="announcement_claimed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="eventlivestream",
            name="announcement_attempts",
            field=models.PositiveSmallIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="eventlivestream",
            name="announcement_next_attempt_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="eventlivestream",
            name="announcement_sent_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="eventlivestream",
            name="announcement_receipt",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="eventlivestream",
            name="announcement_error",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
    ]
