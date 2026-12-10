"""Turn embedded homework on for the pilot course, ML Zoomcamp.

``Course.embedded_homework`` serves each shared module's homework at
``/courses/ml-zoomcamp/<module>/homework`` (owner-approved pilot, 2026-12-09).
Reverse turns it off again, which restores the cohort homework pages.
"""

from django.db import migrations

PILOT_COURSE = "ml-zoomcamp"


def enable(apps, schema_editor):
    Course = apps.get_model("courses", "Course")
    Course.objects.filter(slug=PILOT_COURSE).update(embedded_homework=True)


def disable(apps, schema_editor):
    Course = apps.get_model("courses", "Course")
    Course.objects.filter(slug=PILOT_COURSE).update(embedded_homework=False)


class Migration(migrations.Migration):
    dependencies = [
        ("courses", "0065_course_sponsor"),
    ]

    operations = [migrations.RunPython(enable, disable)]
