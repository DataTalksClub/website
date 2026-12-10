from django.db import migrations

# These course families have matching PDF examples in the Banner Generator
# repository. Other courses need an explicit assignment in Studio.
ZOOMCAMP_COURSES = (
    "ai-dev-tools-zoomcamp",
    "de-zoomcamp",
    "llm-zoomcamp",
    "ml-zoomcamp",
    "mlops-zoomcamp",
    "sma-zoomcamp",
)


def assign_templates(apps, schema_editor):
    database = schema_editor.connection.alias
    course_model = apps.get_model("courses", "Course")
    template_model = apps.get_model("courses", "CertificateTemplate")
    courses = course_model.objects.using(database).filter(slug__in=ZOOMCAMP_COURSES)
    for course_id in courses.values_list("pk", flat=True):
        template_model.objects.using(database).get_or_create(
            course_id=course_id,
            defaults={
                "banner_template": "dtc-zoomcamp-certificate",
                "banner_size": "zoomcamp-certificate",
                "url_base": "https://certificate.datatalks.club",
                "s3_bucket": "certificate.datatalks.club",
                "date_timezone": "Europe/Berlin",
            },
        )


class Migration(migrations.Migration):
    dependencies = [("courses", "0073_automated_certificate_issue")]

    operations = [migrations.RunPython(assign_templates, migrations.RunPython.noop)]
