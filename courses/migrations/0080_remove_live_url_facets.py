"""Remove deprecated live_url facet rows and update ProjectRepoFacet.value help text."""

from django.db import migrations, models


def delete_live_url_facets(apps, schema_editor):
    ProjectRepoFacet = apps.get_model("courses", "ProjectRepoFacet")
    ProjectRepoFacet.objects.filter(key="live_url").delete()


class Migration(migrations.Migration):
    dependencies = [
        ("courses", "0079_learner_profile_x_url"),
    ]

    operations = [
        migrations.AlterField(
            model_name="projectrepofacet",
            name="value",
            field=models.CharField(help_text="Canonical token.", max_length=300),
        ),
        migrations.RunPython(delete_live_url_facets, migrations.RunPython.noop),
    ]
