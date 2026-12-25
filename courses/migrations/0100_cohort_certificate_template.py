from django.db import migrations

# Layouts with an instructor's signature drawn in.  The cohort layout takes the instructor from
# the cohort's CertificateSigner instead, and refuses to render without one.
FIXED_INSTRUCTOR_TEMPLATES = ("dtc-zoomcamp-certificate", "dtc-zoomcamp-certificate-sma")


def use_cohort_template(apps, schema_editor):
    template_model = apps.get_model("courses", "CertificateTemplate")
    template_model.objects.using(schema_editor.connection.alias).filter(
        banner_template__in=FIXED_INSTRUCTOR_TEMPLATES
    ).update(banner_template="dtc-cohort-certificate")


class Migration(migrations.Migration):
    dependencies = [("courses", "0099_certificate_queue_and_signer")]

    operations = [migrations.RunPython(use_cohort_template, migrations.RunPython.noop)]
