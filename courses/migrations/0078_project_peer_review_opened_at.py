from django.db import migrations, models


def restore_opening_times(apps, schema_editor):
    database = schema_editor.connection.alias
    projects = apps.get_model("courses", "Project").objects.using(database)
    jobs = apps.get_model("cb_jobs", "JobIntent").objects.using(database)
    # Before this release, only automatic assignments recorded this intent, in
    # the transaction that opened review. Earlier manual assignments have no
    # recorded start and still receive the day-before reminder.
    assignments = jobs.filter(
        handler="coursework.deadline_action", payload__action="peer_assignments"
    ).values_list("payload", "created_at")
    for payload, opened_at in assignments.iterator():
        target_id = payload.get("target_id")
        if type(target_id) is int:
            projects.filter(
                pk=target_id,
                state="PR",
                peer_review_opened_at__isnull=True,
                peer_review_due_date__gt=opened_at,
            ).update(peer_review_opened_at=opened_at)


class Migration(migrations.Migration):
    dependencies = [
        ("cb_jobs", "0002_jobintent_cb_jobs_external_id_unique"),
        ("courses", "0077_populate_new_format_project_instructions"),
    ]

    operations = [
        migrations.AddField(
            model_name="project",
            name="peer_review_opened_at",
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
        migrations.RunPython(restore_opening_times, migrations.RunPython.noop),
    ]
