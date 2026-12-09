from importlib import import_module

import django.db.models.deletion
from django.db import migrations, models

_0005 = import_module("event_registrants.migrations.0005_event_completeness_triggers")
_0016 = import_module("event_registrants.migrations.0016_event_art_satisfies_picture")
_ALL_LINKS = "SELECT 1 FROM events_eventhost WHERE event_id = target_event_id"
assert _ALL_LINKS in _0016.NEW_GAPS_FUNCTION
_SPEAKER_LINKS = f"{_ALL_LINKS} AND role <> 'host'"


class Migration(migrations.Migration):
    dependencies = [
        ("account", "0009_emailaddress_unique_primary_email"),
        ("event_registrants", "0020_eventoperatorconfig_referral_cohort"),
        ("events", "0004_provisional_eventseries_visibility"),
    ]

    operations = [
        migrations.CreateModel(
            name="DefaultEventHost",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "email_address",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE, to="account.emailaddress"
                    ),
                ),
                (
                    "host",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE, to="events.host"
                    ),
                ),
            ],
        ),
        _0005.PostgreSQLOnly(
            sql=_0016.NEW_GAPS_FUNCTION.replace(_ALL_LINKS, _SPEAKER_LINKS, 1),
            reverse_sql=_0016.NEW_GAPS_FUNCTION,
        ),
    ]
