"""Enable embedded homework for MediaGen and adopt its legacy homework identities.

``Course.embedded_homework`` serves each shared module's homework at
``/courses/production-ai-agents-generative-media/<module>/homework`` with
complete authored instructions and inline answers, preserving all existing
submissions, answers, deadlines and open states.

Adopting the provenance-less legacy ``module1``..``module3`` homework rows by
stamping their complete ``homework.yaml`` source provenance (only where unset)
lets ``sync_course_repositories.py`` reconcile them cleanly in place without
``homework_slug_collision``.
"""

from uuid import UUID

from django.db import migrations

COURSE_SLUG = "production-ai-agents-generative-media"
COHORT_SLUG = "production-ai-agents-generative-media-2026"
ADOPTION_COMMIT_SHA = "2f2c3b3726daef0df1cde12fb3c9c48f72163183"
ADOPTION_CHECKSUM = "0" * 64
LEGACY_HOMEWORK_PROVENANCE = (
    (
        "module1",
        UUID("3171e29b-b206-4157-914c-6aef82847e39"),
        "cohorts/2026/homework/01-consistent-media-generation-on-serverless-gpus/homework.yaml",
    ),
    (
        "module2",
        UUID("af14971b-27c4-45ec-8094-98d41afc3df0"),
        "cohorts/2026/homework/02-multi-agent-media-workflows/homework.yaml",
    ),
    (
        "module3",
        UUID("bbf63e5f-0270-4539-9c1d-f11d7c6ba0c0"),
        "cohorts/2026/homework/03-batch-media-generation-at-scale/homework.yaml",
    ),
)


def enable(apps, schema_editor):
    del schema_editor
    Course = apps.get_model("courses", "Course")
    Homework = apps.get_model("courses", "Homework")
    Course.objects.filter(slug=COURSE_SLUG).update(embedded_homework=True)
    for homework_slug, content_id, source_path in LEGACY_HOMEWORK_PROVENANCE:
        Homework.objects.filter(
            course__slug=COHORT_SLUG,
            slug=homework_slug,
            source_content_id__isnull=True,
        ).update(
            source_content_id=content_id,
            source_path=source_path,
            source_commit_sha=ADOPTION_COMMIT_SHA,
            source_checksum=ADOPTION_CHECKSUM,
        )


def disable(apps, schema_editor):
    del schema_editor
    Course = apps.get_model("courses", "Course")
    Course.objects.filter(slug=COURSE_SLUG).update(embedded_homework=False)


class Migration(migrations.Migration):
    dependencies = [
        ("courses", "0070_email_verification_onboarding_link"),
    ]

    operations = [migrations.RunPython(enable, disable)]
