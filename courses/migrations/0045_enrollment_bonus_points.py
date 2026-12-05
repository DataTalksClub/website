from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("courses", "0044_wrapped_sharing"),
    ]

    operations = [
        migrations.AddField(
            model_name="enrollment",
            name="bonus_points",
            field=models.IntegerField(
                default=0,
                help_text=(
                    "Points accrued outside coursework (CMP referral points), kept in "
                    "total_score whenever the leaderboard is recomputed."
                ),
            ),
        ),
    ]
