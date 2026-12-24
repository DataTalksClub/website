import logging

from django.db import migrations, models

logger = logging.getLogger(__name__)


def convert_numeric_answer_types(apps, schema_editor):
    question = apps.get_model("courses", "Question")
    questions = question.objects.using(schema_editor.connection.alias)
    floats = questions.filter(answer_type="FLT").update(answer_type="ANY")
    integers = questions.filter(answer_type="INT").update(answer_type="ANY")
    logger.info("retired numeric question answer types: FLT=%s INT=%s", floats, integers)


class Migration(migrations.Migration):
    dependencies = [("courses", "0094_cohort_certificate_fields")]

    operations = [
        # The previous answer type cannot be inferred from ANY after conversion.
        migrations.RunPython(convert_numeric_answer_types, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="question",
            name="answer_type",
            field=models.CharField(
                blank=True,
                choices=[
                    ("ANY", "Any"),
                    ("EXS", "Exact String"),
                    ("CTS", "Contains String"),
                ],
                max_length=3,
                null=True,
            ),
        ),
        migrations.AddConstraint(
            model_name="question",
            constraint=models.CheckConstraint(
                condition=~models.Q(answer_type__in=("FLT", "INT")),
                name="courses_question_no_numeric_answers",
            ),
        ),
    ]
