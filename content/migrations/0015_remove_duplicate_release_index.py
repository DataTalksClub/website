from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("content", "0014_resource_page_settings"),
    ]

    operations = [
        migrations.RemoveIndex(
            model_name="activecontentpath",
            name="content_active_path_release",
        ),
    ]
