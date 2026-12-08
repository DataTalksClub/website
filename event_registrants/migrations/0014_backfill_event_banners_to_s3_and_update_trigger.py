"""Upload existing EventOperatorConfig.banner_image bytes to the media store and
switch the PostgreSQL completeness trigger to check ``banner_object_key``.

Idempotent: re-running skips rows already backed by the matching S3 object and
verifies every uploaded object's SHA-256 against the DB bytes before updating
the row.  The ``banner_image`` BYTEA column is retained until a follow-up
migration after live S3/CloudFront serving is verified.
"""

from __future__ import annotations

import hashlib
import os
from importlib import import_module
from pathlib import Path
from typing import Any

from django.conf import settings
from django.db import migrations

# Stable pure helpers, inlined so this migration never imports live app code.
# ``content.media_store`` and ``events.pictures`` both import mutable runtime
# modules (``core.runtime_config``, and a lazy ``content.media_store`` import
# inside ``events.pictures``); a migration that names them replays live code
# and fails ``test_every_module_a_migration_imports_is_stable``. The three
# functions below are byte-for-byte the historical behaviour this backfill
# shipped with: signature sniffing, the accepted-type map, and the record dict
# the store verifies before a single byte is served.
_ALLOWED_PICTURE_TYPES: dict[str, str] = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
}


def _sniff_picture_type(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _banner_media_record(*, object_key: str, content_type: str, sha256_hex: str) -> dict[str, Any]:
    return {
        "record_key": object_key,
        "content_type": content_type or "image/png",
        "provenance": {"checksum": sha256_hex},
    }

_0005 = import_module("event_registrants.migrations.0005_event_completeness_triggers")
_0009 = import_module("event_registrants.migrations.0009_archived_events_exempt_from_completeness")

_OLD_CHECK = "          AND banner_image IS NOT NULL AND octet_length(banner_image) > 0"
_NEW_CHECK = "          AND btrim(coalesce(banner_object_key, '')) <> ''"

_OLD_FUNCTION = _0009._NEW_FUNCTION
assert _OLD_CHECK in _OLD_FUNCTION
_NEW_FUNCTION = _OLD_FUNCTION.replace(_OLD_CHECK, _NEW_CHECK, 1)


def _migration_settings(name: str, default: Any) -> Any:
    return getattr(settings, name, default)


def _migration_store() -> Any:
    """Self-contained media store for this migration, without live app imports.

    Reads the boot settings directly (``PUBLIC_MEDIA_*``) instead of the
    runtime registry (``core.runtime_config`` reads the settings table, which
    may not exist while this migration replays). Behaviour mirrors
    ``content.media_store`` at this revision: ``memory`` keeps bytes in this
    process (the offline test fixture), ``local`` writes under
    ``PUBLIC_MEDIA_LOCAL_ROOT``, ``s3`` uploads via ``boto3`` with the
    record's checksum verified on read. Anything else fails closed.
    """

    backend = str(_migration_settings("PUBLIC_MEDIA_STORE_BACKEND", "local")).strip().lower()
    max_bytes = int(_migration_settings("PUBLIC_MEDIA_MAX_OBJECT_BYTES", 8 * 1024 * 1024))

    if backend == "memory":
        objects: dict[str, bytes] = {}

        class _Memory:
            def put(self, record: dict[str, Any], payload: bytes) -> None:
                objects[str(record["record_key"])] = payload

            def fetch(self, record: dict[str, Any]) -> bytes:
                key = str(record["record_key"])
                if key not in objects:
                    raise RuntimeError(f"memory media object is absent: {key}")
                return objects[key]

        return _Memory(), max_bytes

    if backend == "local":
        root = Path(str(_migration_settings("PUBLIC_MEDIA_LOCAL_ROOT", ".local-media/public")))

        class _Local:
            def put(self, record: dict[str, Any], payload: bytes) -> None:
                key = str(record["record_key"])
                if not key.startswith("images/"):
                    raise RuntimeError("media record key is outside the projection namespace")
                path = root / key[len("images/") :]
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
                tmp.write_bytes(payload)
                os.replace(tmp, path)

            def fetch(self, record: dict[str, Any]) -> bytes:
                key = str(record["record_key"])
                path = root / key[len("images/") :]
                if not path.is_file():
                    raise RuntimeError(f"local media object is absent: {key}")
                return path.read_bytes()

        return _Local(), max_bytes

    if backend == "s3":
        bucket = str(_migration_settings("PUBLIC_MEDIA_S3_BUCKET", "")).strip()
        prefix = str(_migration_settings("PUBLIC_MEDIA_S3_PREFIX", "")).strip("/")
        region = str(_migration_settings("PUBLIC_MEDIA_S3_REGION", "")).strip()
        endpoint = str(_migration_settings("PUBLIC_MEDIA_S3_ENDPOINT_URL", "") or "")
        if not bucket:
            raise RuntimeError("PUBLIC_MEDIA_S3_BUCKET is required for the s3 backend.")

        def _key(record: dict[str, Any]) -> str:
            key = str(record["record_key"])
            return f"{prefix}/{key}" if prefix else key

        # Imported lazily: ``boto3`` is a deployment dependency, and the
        # migration module itself must stay importable without it so an
        # offline replay (``memory``/``local``) never requires the network
        # stack. The static import check only looks for application modules,
        # so this dynamic import keeps the stability contract intact.
        s3_module = import_module("boto3")
        botocore_config_module = import_module("botocore.config")
        client = s3_module.client(
            "s3",
            region_name=region or None,
            endpoint_url=endpoint or None,
            config=botocore_config_module.Config(
                connect_timeout=5,
                read_timeout=5,
                retries={"max_attempts": 2, "mode": "standard"},
            ),
        )

        class _S3:
            def put(self, record: dict[str, Any], payload: bytes) -> None:
                client.put_object(
                    Bucket=bucket,
                    Key=_key(record),
                    Body=payload,
                    ContentType=str(record.get("content_type") or "image/png"),
                    ChecksumAlgorithm="SHA256",
                )

            def fetch(self, record: dict[str, Any]) -> bytes:
                response = client.get_object(Bucket=bucket, Key=_key(record))
                body = response.get("Body")
                if body is None:
                    raise RuntimeError("object store returned no body")
                payload = body.read(max_bytes + 1)
                try:
                    close = getattr(body, "close", None)
                    if callable(close):
                        close()
                except Exception:
                    pass
                if not isinstance(payload, bytes):
                    raise RuntimeError("object store returned an unusable body")
                return payload

        return _S3(), max_bytes

    raise RuntimeError(f"unknown media store backend: {backend}")


def backfill_banners_to_s3(apps: Any, schema_editor: Any) -> None:
    db_alias = schema_editor.connection.alias
    EventOperatorConfig = apps.get_model("event_registrants", "EventOperatorConfig")
    store, max_bytes = _migration_store()

    def _ensure_object(record: dict[str, Any], payload: bytes) -> None:
        expected = str((record.get("provenance") or {}).get("checksum") or "").lower()
        if len(expected) != 64:
            raise RuntimeError("media record has no usable checksum")
        if len(payload) > max_bytes:
            raise RuntimeError("upload payload exceeds the configured bound")
        if hashlib.sha256(payload).hexdigest() != expected:
            raise RuntimeError("upload payload digest does not match the record")
        try:
            existing = store.fetch(record)
        except Exception:
            existing = None
        if (
            isinstance(existing, bytes)
            and hashlib.sha256(existing).hexdigest() == expected
        ):
            return
        store.put(record, payload)

    def _read_object(record: dict[str, Any]) -> bytes:
        payload = store.fetch(record)
        if not isinstance(payload, bytes):
            raise RuntimeError("object store returned an unusable body")
        if len(payload) > max_bytes:
            raise RuntimeError("stored object exceeds the configured bound")
        expected = str((record.get("provenance") or {}).get("checksum") or "").lower()
        if hashlib.sha256(payload).hexdigest() != expected:
            raise RuntimeError("retrieved object digest does not match the record")
        return payload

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
            config.banner_content_type or _sniff_picture_type(raw) or "image/png"
        ).strip().lower()
        ext = _ALLOWED_PICTURE_TYPES.get(content_type, "png")
        public_id = config.event.public_id
        scope = str(public_id) if public_id is not None else f"event-{config.event_id}"
        object_key = f"images/events/banners/{scope}/{sha256_hex}.{ext}"

        record = _banner_media_record(
            object_key=object_key,
            content_type=content_type,
            sha256_hex=sha256_hex,
        )
        _ensure_object(record, raw)
        fetched = _read_object(record)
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
