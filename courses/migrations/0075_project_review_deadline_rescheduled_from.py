from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("courses", "0074_assign_zoomcamp_certificate_templates")]

    operations = [
        migrations.AddField(
            model_name="project",
            name="review_deadline_rescheduled_from",
            field=models.DateTimeField(null=True, blank=True, editable=False),
        ),
    ]
