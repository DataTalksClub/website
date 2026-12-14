from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("event_livestream", "0002_eventlivestream_published_ref")]

    operations = [
        migrations.AddField(
            model_name="eventlivestream",
            name="thumbnail_broadcast_id",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="eventlivestream",
            name="thumbnail_sha256",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.AddField(
            model_name="eventlivestream",
            name="thumbnail_set_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="eventlivestream",
            name="thumbnail_attempted_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="eventlivestream",
            name="thumbnail_alerted_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="eventlivestream",
            name="thumbnail_error",
            field=models.CharField(blank=True, default="", max_length=300),
        ),
    ]
