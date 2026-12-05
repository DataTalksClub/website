"""Archived events are exempt from the completeness triggers.

Schema only -- DDL, no data.  An archived event is retired (a takedown, or a
legacy row being removed from the public site); refusing to archive it because
it never had a description or a picture would make the takedown impossible.
``dtc_event_completeness_gaps`` now reports no gaps for ``status = 'archived'``;
everything else is unchanged from 0005.  SQLite has no triggers: a no-op there.
"""

from importlib import import_module

from django.db import migrations

_installed = import_module("event_registrants.migrations.0005_event_completeness_triggers")

_OLD = "    SELECT tags, description INTO row_tags, row_description\n    FROM events_event WHERE id = target_event_id;\n    IF NOT FOUND THEN\n        RETURN NULL;  -- the event was deleted in this transaction\n    END IF;\n"
_NEW = (
    "    SELECT tags, description, status INTO row_tags, row_description, row_status\n"
    "    FROM events_event WHERE id = target_event_id;\n"
    "    IF NOT FOUND THEN\n        RETURN NULL;  -- the event was deleted in this transaction\n    END IF;\n"
    "    IF row_status = 'archived' THEN\n        RETURN ARRAY[]::text[];  -- retired events are exempt\n    END IF;\n"
)
_DECL_OLD = "    row_description text;\n"
_DECL_NEW = "    row_description text;\n    row_status text;\n"


def _gaps_function(sql: str) -> str:
    start = sql.index("CREATE OR REPLACE FUNCTION dtc_event_completeness_gaps")
    end = sql.index("$fn$;", sql.index("RETURN gaps;", start)) + len("$fn$;")
    return sql[start:end]


_OLD_FUNCTION = _gaps_function(_installed.CHECK_FUNCTION)
assert _OLD in _OLD_FUNCTION and _DECL_OLD in _OLD_FUNCTION
_NEW_FUNCTION = _OLD_FUNCTION.replace(_OLD, _NEW, 1).replace(_DECL_OLD, _DECL_NEW, 1)


class Migration(migrations.Migration):
    dependencies = [
        ("event_registrants", "0008_eventsponsor"),
    ]

    operations = [
        _installed.PostgreSQLOnly(sql=_NEW_FUNCTION, reverse_sql=_OLD_FUNCTION),
    ]
