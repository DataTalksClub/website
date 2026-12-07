"""Upload existing EventOperatorConfig.banner_image bytes to the media store and
switch the PostgreSQL completeness trigger to check ``banner_object_key``.

Idempotent: re-running skips rows already backed by the matching S3 object and
verifies every uploaded object's SHA-256 against the DB bytes before updating
the row.  The ``banner_image`` BYTEA column is retained until a follow-up
migration after live S3/CloudFront serving is verified.
"""

from __future__ import annotations

import hashlib
from importlib import import_module
from typing import Any

from django.db import migrations

from content.media_store import ensure_media_object, media_store, read_media_object
from events.pictures import ALLOWED_PICTURE_TYPES, banner_media_record, sniff_picture_type

_0005 = import_module("event_registrants.migrations.0005_event_completeness_triggers")
_0009 = import_module("event_registrants.migrations.0009_archived_events_exempt_from_completeness")

_OLD_CHECK = "          AND banner_image IS NOT NULL AND octet_length(banner_image) > 0"
_NEW_CHECK = "          AND btrim(coalesce(banner_object_key, '')) <> ''"

_OLD_FUNCTION = _0009._NEW_FUNCTION
assert _OLD_CHECK in _OLD_FUNCTION
_NEW_FUNCTION = _OLD_FUNCTION.replace(_OLD_CHECK, _NEW_CHECK, 1)


def backfill_banners_to_s3(apps: Any, schema_editor: Any) -> None:
    db_alias = schema_editor.connection.alias
    EventOperatorConfig = apps.get_model("event_registrants", "EventOperatorConfig")
    store = media_store()

    qs = (
        EventOperatorConfig.objects.using(db_alias)
        .select_related("event")
        .filter(banner_image__isnull=False)
        .exclude(banner_image=b"")
        .order_by("pk")
    )
    for config in qs:
        raw = bytes(config.banner_image)
        if not raw:
            continue
        sha256_hex = hashlib.sha256(raw).hexdigest()
        size_bytes = len(raw)
        content_type = (
            config.banner_content_type or sniff_picture_type(raw) or "image/png"
        ).strip().lower()
        ext = ALLOWED_PICTURE_TYPES.get(content_type, "png")
        public_id = config.event.public_id
        scope = str(public_id) if public_id is not None else f"event-{config.event_id}"
        object_key = f"images/events/banners/{scope}/{sha256_hex}.{ext}"

        record = banner_media_record(
            object_key=object_key,
            content_type=content_type,
            sha256_hex=sha256_hex,
        )
        ensure_media_object(store, record, raw)
        fetched = read_media_object(store, record)
        if hashlib.sha256(fetched).hexdigest() != sha256_hex:
            raise RuntimeError(
                f"S3 banner checksum verification failed for EventOperatorConfig {config.pk}"
            )

        if (
            config.banner_object_key != object_key
            or config.banner_sha256 != sha256_hex
            or config.banner_size_bytes != size_bytes
            or config.banner_content_type != content_type
        ):
            EventOperatorConfig.objects.using(db_alias).filter(pk=config.pk).update(
                banner_object_key=object_key,
                banner_sha256=sha256_hex,
                banner_size_bytes=size_bytes,
                banner_content_type=content_type,
            )


class Migration(migrations.Migration):
    dependencies = [
        ("event_registrants", "0013_eventoperatorconfig_banner_object_key_and_more"),
    ]

    operations = [
        migrations.RunPython(backfill_banners_to_s3, migrations.RunPython.noop),
        _0005.PostgreSQLOnly(sql=_NEW_FUNCTION, reverse_sql=_OLD_FUNCTION),
    ]
