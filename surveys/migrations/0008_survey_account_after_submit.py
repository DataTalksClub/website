from django.db import migrations, models


def use_account_after_submit(apps, schema_editor):
    Survey = apps.get_model("surveys", "Survey")
    Survey.objects.using(schema_editor.connection.alias).filter(
        slug="community-survey-2026",
    ).update(requires_account=False, account_after_submit=True)


def restore_required_account(apps, schema_editor):
    Survey = apps.get_model("surveys", "Survey")
    Survey.objects.using(schema_editor.connection.alias).filter(
        slug="community-survey-2026",
    ).update(requires_account=True, account_after_submit=False)


class Migration(migrations.Migration):
    dependencies = [("surveys", "0007_survey_requires_account")]

    operations = [
        migrations.AddField(
            model_name="survey",
            name="account_after_submit",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(use_account_after_submit, restore_required_account),
    ]
