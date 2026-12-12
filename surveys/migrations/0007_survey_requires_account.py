from django.db import migrations, models


def require_account_for_current_community_survey(apps, schema_editor):
    Survey = apps.get_model("surveys", "Survey")
    Survey.objects.using(schema_editor.connection.alias).filter(
        slug="community-survey-2026",
    ).update(requires_account=True)


class Migration(migrations.Migration):
    dependencies = [("surveys", "0006_response_certificate")]

    operations = [
        migrations.AddField(
            model_name="survey",
            name="requires_account",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(
            require_account_for_current_community_survey,
            migrations.RunPython.noop,
        ),
    ]
