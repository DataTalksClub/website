import uuid

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("slack_access", "0014_retire_join_switch")]

    operations = [
        migrations.AlterField(
            model_name="application",
            name="vouch_key",
            field=models.UUIDField(default=uuid.uuid4, editable=False, null=True, unique=True),
        ),
    ]
