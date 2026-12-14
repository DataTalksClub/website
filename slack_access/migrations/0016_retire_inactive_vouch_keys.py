from django.db import migrations
from django.db.models import Exists, F, OuterRef, Q


def retire_inactive_vouch_keys(apps, schema_editor):
    alias = schema_editor.connection.alias
    application = apps.get_model("slack_access", "Application")
    appeal = apps.get_model("slack_access", "JoinFlowAppeal")
    membership = apps.get_model("slack_access", "Membership")
    monitor_state = apps.get_model("slack_access", "MonitorState")
    # A no-op write locks the graph row on PostgreSQL and starts the write
    # transaction on SQLite, without changing its monitor timestamps.
    monitor_states = monitor_state.objects.using(alias)
    monitor_states.get_or_create(key="graph")
    monitor_states.filter(key="graph").update(last_success_at=F("last_success_at"))
    open_appeal = (
        appeal.objects.using(alias)
        .filter(application_id=OuterRef("pk"), state="open")
        .exclude(
            join__slack_user_id__in=membership.objects.using(alias)
            .exclude(suspension="join_flow")
            .values("slack_user_id")
        )
    )
    can_still_vouch = Q(sponsor_id__isnull=True) & (
        Q(state="pending", joined_at__isnull=True)
        | Q(state="banned", suspension="join_flow") & Q(Exists(open_appeal))
    )
    application.objects.using(alias).filter(vouch_key__isnull=False).exclude(
        can_still_vouch
    ).update(vouch_key=None)


class Migration(migrations.Migration):
    dependencies = [("slack_access", "0015_nullable_vouch_key")]

    operations = [
        migrations.RunPython(retire_inactive_vouch_keys, reverse_code=migrations.RunPython.noop),
    ]
