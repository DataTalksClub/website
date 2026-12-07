"""Add concurrent performance indexes on CourseRegistration and Enrollment."""

from __future__ import annotations

from django.db import migrations, models

from core.migration_operations import AddIndexConcurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("courses", "0053_course_seo_title_and_heading"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="courseregistration",
            index=models.Index(
                fields=["campaign", "course", "-created_at"],
                name="courses_reg_camp_course_dt_idx",
            ),
        ),
        AddIndexConcurrently(
            model_name="enrollment",
            index=models.Index(
                fields=["course"],
                condition=models.Q(certificate_url__isnull=False) & ~models.Q(certificate_url=""),
                name="courses_enr_cert_course_idx",
            ),
        ),
    ]
