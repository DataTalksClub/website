"""Website metadata for published printable resources."""

from __future__ import annotations

import re
import time
from collections.abc import Mapping
from typing import Any
from urllib.parse import unquote, urlsplit

from community_base.kernel.services import ServiceContext
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import transaction
from django.db.models import QuerySet
from django.urls import reverse

from content import catalogue
from content.models import ResourcePageSettings
from core.audit import AuditWriteContext, record_audit_event
from core.models import AuditEvent, RevisionConflict
from core.page_cache import invalidate_anonymous_page_cache
from core.schema_ids import SITE_ORIGIN
from courses.models import Course

TEXT_LIMITS = {
    "title": 120,
    "page_lead": 1000,
    "category": 60,
    "course_slug": 80,
    "preview_image": 2048,
    "preview_alt": 200,
    "target_url": 2048,
}
WRITABLE_FIELDS = (*TEXT_LIMITS, "inside")
_URL_FIELDS = {"target_url", "preview_image"}
_HTTP_URL = URLValidator(schemes=["http", "https"])
_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


class ResourceSettingsError(ValueError):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def safe_web_url(value: str) -> bool:
    """Accept an absolute HTTP(S) URL or a single-slash same-site path."""
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        return False
    if "\\" in value:
        return False
    try:
        parts = urlsplit(value)
        if value.startswith("/"):
            decoded = unquote(parts.path)
            return not (value.startswith("//") or decoded.startswith("//") or "\\" in decoded)
        _HTTP_URL(value)
    except (ValueError, ValidationError):
        return False
    return parts.hostname is not None and parts.username is None and parts.password is None


def overrides_queryset() -> QuerySet[ResourcePageSettings]:
    """The override rows, read through the router: the local standby on a page GET.

    A /resources page used to read its override on the primary (a WireGuard
    round trip on every page-cache miss, intake 3d5da444) so that a page
    re-rendered right after a CLI write could not store the replica's older
    row.  The writer now refreshes the pages only once the standby shows the
    write (``_refresh_pages_after_replica_replay``).
    """

    return ResourcePageSettings.objects.all()


def resource_overrides() -> dict[str, dict[str, Any]]:
    return dict(overrides_queryset().values_list("slug", "values"))


def resource_override(slug: str) -> dict[str, Any]:
    return overrides_queryset().filter(slug=slug).values_list("values", flat=True).first() or {}


#: How long a resource write waits for the standby before refreshing pages anyway.
REPLICA_REPLAY_WAIT_SECONDS = 2.0


def _refresh_pages_after_replica_replay() -> None:
    """Orphan the cached pages once the standby has replayed the committed write.

    Pages read their override on the standby, so a refresh before it replays
    would let the next render store the previous values.  Without a standby
    (or a PostgreSQL position to compare) the refresh happens at once.
    """

    from core.db_router import primary_wal_lsn, replica_has_replayed

    lsn = primary_wal_lsn()
    if lsn is not None:
        deadline = time.monotonic() + REPLICA_REPLAY_WAIT_SECONDS
        while not replica_has_replayed(lsn) and time.monotonic() < deadline:
            time.sleep(0.05)
    invalidate_anonymous_page_cache(reason="content.resourcepagesettings")


def page_metadata(record: Mapping[str, Any], overrides: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve the editable page fields, keeping the worksheet record unchanged."""
    defaults: dict[str, Any] = {field: record.get(field) or "" for field in TEXT_LIMITS}
    defaults["page_lead"] = record.get("page_lead") or record.get("lead") or ""
    defaults["inside"] = list(record.get("inside") or [])
    # Delivery URLs are private site settings, never picked up from printable copy.
    defaults["target_url"] = ""
    title = overrides.get("title", defaults["title"])
    defaults["preview_alt"] = f"A sample checklist and practice task from {title}"
    return {"slug": record["slug"], **defaults, **overrides}


def _present(record: Mapping[str, Any], overrides: Mapping[str, Any]) -> dict[str, Any]:
    """The CLI shows effective preview and delivery metadata as well as editable fields."""
    from accounts.services.downloads_catalog import sample_image

    page = page_metadata(record, overrides)
    slug = str(page["slug"])
    if "preview_image" not in overrides:
        sample = sample_image(slug)
        if sample is not None:
            page["preview_image"] = sample.url
    page["page_url"] = f"{SITE_ORIGIN}{reverse('download_detail', args=[slug])}"
    page["delivery_kind"] = "redirect" if page["target_url"] else "generated_pdf"
    return page


def download_target(slug: str) -> str:
    """Resolve a custom destination for an already authorized file request."""
    target = resource_override(slug).get("target_url", "")
    return target if isinstance(target, str) and safe_web_url(target) else ""


def _published_record(slug: str) -> Mapping[str, Any]:
    record = catalogue.download_worksheet(slug)
    if record is None:
        raise ResourceSettingsError(404, "unknown_resource", "Resource was not found.")
    return record


def _clean_field(field: str, value: Any) -> Any:
    if value is None:
        return None
    if field == "inside":
        if not isinstance(value, list) or len(value) > 8:
            raise ResourceSettingsError(
                400, "invalid_field", "inside must be a list of up to eight strings."
            )
        if any(not isinstance(item, str) or not 1 <= len(item.strip()) <= 400 for item in value):
            raise ResourceSettingsError(
                400, "invalid_field", "Each inside entry must contain 1 to 400 characters."
            )
        return [item.strip() for item in value]
    limit = TEXT_LIMITS[field]
    if not isinstance(value, str) or len(value.strip()) > limit:
        raise ResourceSettingsError(
            400, "invalid_field", f"{field} must be a string of up to {limit} characters."
        )
    value = value.strip()
    if not value and field == "title":
        raise ResourceSettingsError(400, "invalid_field", "title cannot be empty.")
    if value and field in _URL_FIELDS and not safe_web_url(value):
        raise ResourceSettingsError(
            400, "invalid_url", f"{field} must be an HTTP(S) URL or a root-relative path."
        )
    if field == "preview_image" and value.lower().startswith("http:"):
        raise ResourceSettingsError(400, "invalid_url", "preview_image must use HTTPS.")
    if value and field == "course_slug":
        if (
            not _SLUG.fullmatch(value)
            or not Course.objects.filter(slug=value, visible=True).exists()
        ):
            raise ResourceSettingsError(400, "unknown_course", "Select an existing visible course.")
    return value


def list_resources(payload: dict[str, Any], *, context: ServiceContext) -> dict[str, Any]:
    del payload, context
    overlays = resource_overrides()
    rows = [_present(row, overlays.get(row["slug"], {})) for row in catalogue.download_worksheets()]
    return {"resources": sorted(rows, key=lambda row: row["slug"])}


def read_resource(payload: dict[str, Any], *, slug: str, context: ServiceContext) -> dict[str, Any]:
    del payload, context
    return _present(_published_record(slug), resource_override(slug))


def update_resource(
    payload: dict[str, Any], *, slug: str, context: ServiceContext
) -> dict[str, Any]:
    unknown = sorted(set(payload).difference((*WRITABLE_FIELDS, "dry_run")))
    if unknown:
        raise ResourceSettingsError(400, "unknown_field", f"Unknown fields: {unknown}.")
    dry_run = payload.get("dry_run", False)
    if not isinstance(dry_run, bool):
        raise ResourceSettingsError(400, "invalid_field", "dry_run must be a boolean.")
    updates = {
        field: _clean_field(field, payload[field]) for field in WRITABLE_FIELDS if field in payload
    }
    if not updates:
        raise ResourceSettingsError(400, "empty_update", "Name at least one field to change.")
    record = _published_record(slug)

    if dry_run:
        old = resource_override(slug)
        proposed = _apply(old, updates)
        return _result(record, old, proposed, dry_run=True)

    with transaction.atomic():
        page, created = ResourcePageSettings.objects.get_or_create(slug=slug)
        old = page.values
        updated = _apply(old, updates)
        result = _result(record, old, updated, dry_run=False)
        if result["changed"]:
            page.values = updated
            page.revision += 1
            try:
                page.save(update_fields=("values", "revision", "updated_at"))
            except RevisionConflict as exc:
                raise ResourceSettingsError(
                    409, "resource_changed", "The resource changed during the update. Try again."
                ) from exc
            # A revisioned update uses a conditional UPDATE and skips the save
            # signal; a created row's signal fires before the standby has it.
            if settings.ANONYMOUS_PAGE_CACHE_ENABLED:
                transaction.on_commit(_refresh_pages_after_replica_replay)
            record_audit_event(
                action="resources.catalog.updated",
                target_type="content.resource_page",
                target_label=slug,
                outcome=AuditEvent.Outcome.SUCCEEDED,
                context=AuditWriteContext.for_actor_ref(context),
                changes={field: "updated" for field in result["changed"]},
            )
        return result


def _apply(old: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
    merged = {**old, **updates}
    return {field: value for field, value in merged.items() if value is not None}


def _result(
    record: Mapping[str, Any], old: dict[str, Any], updated: dict[str, Any], *, dry_run: bool
) -> dict[str, Any]:
    return {
        **_present(record, updated),
        "changed": sorted(
            field for field in WRITABLE_FIELDS if old.get(field) != updated.get(field)
        ),
        "dry_run": dry_run,
    }
