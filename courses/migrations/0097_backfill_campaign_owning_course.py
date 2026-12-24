from django.db import migrations
from django.db.models import OuterRef, Subquery


def record_owning_course(apps, schema_editor):
    alias = schema_editor.connection.alias
    campaign = apps.get_model("courses", "RegistrationCampaign")
    cohort = apps.get_model("courses", "Cohort")
    campaign.objects.using(alias).filter(current_course__course__isnull=False).update(
        owning_course=Subquery(
            cohort.objects.using(alias)
            .filter(pk=OuterRef("current_course_id"))
            .values("course_id")[:1]
        )
    )


class Migration(migrations.Migration):
    dependencies = [("courses", "0096_registrationcampaign_owning_course")]

    operations = [migrations.RunPython(record_owning_course, migrations.RunPython.noop)]
