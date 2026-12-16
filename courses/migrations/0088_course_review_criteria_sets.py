"""Give existing project criteria sets a course owner without changing their scores."""

from uuid import uuid4

from django.db import migrations, models
from django.db.models import deletion


def backfill_course_owners(apps, schema_editor):
    using = schema_editor.connection.alias
    Project = apps.get_model("courses", "Project")
    CriteriaSet = apps.get_model("cb_coursework", "ReviewCriteriaSet")
    Binding = apps.get_model("courses", "CourseReviewCriteriaSet")
    projects = Project.objects.using(using)
    usages = list(
        projects.filter(criteria_set_id__isnull=False)
        .values_list("criteria_set_id", "course__course_id")
        .order_by("criteria_set_id", "course__course_id")
        .distinct()
    )
    criteria_sets = CriteriaSet.objects.using(using).in_bulk(
        {criteria_set_id for criteria_set_id, _ in usages}
    )
    claimed = set()
    for criteria_set_id, course_id in usages:
        original = criteria_sets[criteria_set_id]
        owned = original
        if criteria_set_id in claimed:
            owned = CriteriaSet.objects.using(using).create(
                slug=f"dtc-{uuid4().hex}",
                title=original.title,
                description=original.description,
                criteria=original.criteria,
                status=original.status,
            )
            projects.filter(criteria_set_id=criteria_set_id, course__course_id=course_id).update(
                criteria_set_id=owned.pk
            )
        claimed.add(criteria_set_id)
        Binding.objects.using(using).create(
            course_id=course_id, criteria_set_id=owned.pk, slug=original.slug
        )


class Migration(migrations.Migration):
    dependencies = [
        ("courses", "0087_courseregistration_course_email_idx"),
        ("cb_coursework", "0008_reviewcriteriaset_projectcriteriasetassignment"),
    ]

    operations = [
        migrations.CreateModel(
            name="CourseReviewCriteriaSet",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("slug", models.SlugField(max_length=100)),
                (
                    "course",
                    models.ForeignKey(
                        on_delete=deletion.CASCADE,
                        related_name="review_criteria_sets",
                        to="courses.course",
                    ),
                ),
                (
                    "criteria_set",
                    models.OneToOneField(
                        on_delete=deletion.PROTECT,
                        related_name="dtc_owner",
                        to="cb_coursework.reviewcriteriaset",
                    ),
                ),
            ],
            options={
                "ordering": ("slug",),
                "constraints": [
                    models.UniqueConstraint(
                        fields=("course", "slug"), name="course_review_criteria_slug"
                    )
                ],
            },
        ),
        migrations.AddField(
            model_name="project",
            name="criteria_set_operator_managed",
            field=models.BooleanField(db_default=False, default=False, editable=False),
        ),
        migrations.RunPython(backfill_course_owners, migrations.RunPython.noop),
    ]
