from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("surveys", "0008_survey_account_after_submit"),
    ]

    operations = [
        migrations.AddField(
            model_name="surveyresponse",
            name="certificate_name_confirmed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
