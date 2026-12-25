from importlib import import_module
from types import SimpleNamespace

from django.apps import apps
from django.db import connection
from django.test import TestCase

from courses.models.certificate import CertificateTemplate
from courses.models.cohort import Course


class ZoomcampCertificateTemplateMigrationTests(TestCase):
    def test_assigns_known_course_without_overwriting_custom_configuration(self) -> None:
        new_course = Course.objects.create(slug="de-zoomcamp", title="Data Engineering Zoomcamp")
        custom_course = Course.objects.create(slug="llm-zoomcamp", title="LLM Zoomcamp")
        other_course = Course.objects.create(slug="unconfigured", title="Unconfigured")
        custom_template = CertificateTemplate.objects.create(
            course=custom_course, banner_template="custom-layout"
        )
        migration = import_module("courses.migrations.0074_assign_zoomcamp_certificate_templates")
        schema_editor = SimpleNamespace(connection=connection)

        migration.assign_templates(apps, schema_editor)
        migration.assign_templates(apps, schema_editor)

        created = CertificateTemplate.objects.get(course=new_course)
        self.assertEqual(created.banner_template, "dtc-zoomcamp-certificate")
        self.assertEqual(created.banner_size, "zoomcamp-certificate")
        self.assertEqual(created.url_base, "https://certificate.datatalks.club")
        custom_template.refresh_from_db()
        self.assertEqual(custom_template.banner_template, "custom-layout")
        self.assertFalse(CertificateTemplate.objects.filter(course=other_course).exists())

        switch = import_module("courses.migrations.0100_cohort_certificate_template")
        switch.use_cohort_template(apps, schema_editor)
        created.refresh_from_db()
        custom_template.refresh_from_db()
        self.assertEqual(created.banner_template, "dtc-cohort-certificate")
        self.assertEqual(custom_template.banner_template, "custom-layout")
