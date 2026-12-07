"""An event no longer needs a stored banner: our HTML/CSS event-art is its picture.

Schema only -- DDL, no data.  Since 26 Nov 2026 event pages and cards draw the
event's picture in HTML and CSS (``templates/public/_event_art.html``) from its
type, speakers and date; an uploaded banner is never shown.  The completeness
rule therefore drops the picture: an event must have a type, a speaker and a
description (``events.publication.REQUIRED_PARTS``).

* ``dtc_event_completeness_gaps`` no longer reports ``picture``;
* ``dtc_event_assert_complete`` names the three remaining parts;
* the ``dtc_event_complete_picture`` constraint trigger on
  ``event_registrants_eventoperatorconfig`` is dropped -- that table no longer
  holds any part of the rule, so a commit that adds, clears or deletes a
  stored banner is never refused.

The two remaining triggers (``dtc_event_complete`` on ``events_event`` and
``dtc_event_complete_speakers`` on ``events_eventhost``) stay enabled and
unchanged.  Reversing restores the 0014 function and recreates the picture
trigger, enabled.  SQLite has no constraint triggers: a no-op there.

Keep the SQL below and ``events.publication`` in step:
``events/tests/test_event_completeness.py`` checks both.
"""

from importlib import import_module

from django.db import migrations

_0005 = import_module("event_registrants.migrations.0005_event_completeness_triggers")
_0014 = import_module(
    "event_registrants.migrations.0014_backfill_event_banners_to_s3_and_update_trigger"
)

_PICTURE_BLOCK = """    IF NOT EXISTS (
        SELECT 1 FROM event_registrants_eventoperatorconfig
        WHERE event_id = target_event_id
          AND btrim(coalesce(banner_object_key, '')) <> ''
    ) THEN
        gaps := gaps || 'picture'::text;
    END IF;
"""

_OLD_GAPS_FUNCTION = _0014._NEW_FUNCTION
assert _PICTURE_BLOCK in _OLD_GAPS_FUNCTION
NEW_GAPS_FUNCTION = _OLD_GAPS_FUNCTION.replace(_PICTURE_BLOCK, "", 1)


def _assert_function(sql: str) -> str:
    start = sql.index("CREATE OR REPLACE FUNCTION dtc_event_assert_complete")
    end = sql.index("$fn$;", sql.index("END;", start)) + len("$fn$;")
    return sql[start:end]


_OLD_MESSAGE = "must have a type, a speaker, a description and a picture; missing: %"
_NEW_MESSAGE = "must have a type, a speaker and a description; missing: %"
_OLD_ASSERT_FUNCTION = _assert_function(_0005.CHECK_FUNCTION)
assert _OLD_MESSAGE in _OLD_ASSERT_FUNCTION
NEW_ASSERT_FUNCTION = _OLD_ASSERT_FUNCTION.replace(_OLD_MESSAGE, _NEW_MESSAGE, 1)

_PICTURE_TRIGGER = ("event_registrants_eventoperatorconfig", "dtc_event_complete_picture")
assert _PICTURE_TRIGGER in _0005.TRIGGERS

#: The completeness triggers that remain after this migration.
TRIGGERS = tuple(trigger for trigger in _0005.TRIGGERS if trigger != _PICTURE_TRIGGER)
ENABLE_SQL = "\n".join(f"ALTER TABLE {table} ENABLE TRIGGER {name};" for table, name in TRIGGERS)
DISABLE_SQL = "\n".join(f"ALTER TABLE {table} DISABLE TRIGGER {name};" for table, name in TRIGGERS)

_DROP_PICTURE_TRIGGER = f"DROP TRIGGER IF EXISTS {_PICTURE_TRIGGER[1]} ON {_PICTURE_TRIGGER[0]};"
_CREATE_PICTURE_TRIGGER = f"""
CREATE CONSTRAINT TRIGGER {_PICTURE_TRIGGER[1]}
    AFTER INSERT OR UPDATE OR DELETE ON {_PICTURE_TRIGGER[0]}
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION dtc_event_complete_on_child();
"""

FORWARD_SQL = "\n".join((_DROP_PICTURE_TRIGGER, NEW_GAPS_FUNCTION, NEW_ASSERT_FUNCTION))
REVERSE_SQL = "\n".join((_OLD_GAPS_FUNCTION, _OLD_ASSERT_FUNCTION, _CREATE_PICTURE_TRIGGER))


class Migration(migrations.Migration):
    dependencies = [
        ("event_registrants", "0015_remove_eventoperatorconfig_banner_image"),
    ]

    operations = [
        _0005.PostgreSQLOnly(sql=FORWARD_SQL, reverse_sql=REVERSE_SQL),
    ]
