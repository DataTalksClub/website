"""The first-party worksheet offered at the end of course registration."""

from __future__ import annotations

import logging
from datetime import UTC
from typing import Any

from django.conf import settings
from django.core import signing
from django.db import DEFAULT_DB_ALIAS, DatabaseError
from django.db.models import F
from django.http import HttpRequest
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode

from accounts.models import RegistrationResourceCount
from accounts.services import downloads_catalog
from core.db_router import aggregate_counter_write

SLUG = "data-engineering-roadmap-tracker"
TOKEN_MAX_AGE = 30 * 60
logger = logging.getLogger(__name__)


def count(request: HttpRequest, metric: str) -> None:
    if request.method != "GET":
        return
    purpose = request.headers.get("Sec-Purpose", "") + " " + request.headers.get("Purpose", "")
    if "prefetch" in purpose.lower() or "prerender" in purpose.lower():
        return
    counts = RegistrationResourceCount.objects.using(DEFAULT_DB_ALIAS)
    try:
        # Keep one UTC bucket per metric. An F update prevents concurrent
        # requests from overwriting one another when the bucket already exists.
        with aggregate_counter_write():
            bucket, created = counts.get_or_create(
                day=timezone.now().astimezone(UTC).date(), resource_slug=SLUG, metric=metric
            )
            if not created:
                counts.filter(pk=bucket.pk).update(total=F("total") + 1)
    except DatabaseError:
        logger.warning("registration_resource_count_failed", extra={"metric": metric})


def _salt(request: HttpRequest) -> str:
    session = request.COOKIES.get(settings.SESSION_COOKIE_NAME)
    return f"dtc.registration-resource.v1:{session}" if session else ""


def authorized(request: HttpRequest, token: str, stage: str) -> bool:
    salt = _salt(request)
    if not salt or not token or len(token) > 160:
        return False
    try:
        payload = signing.loads(token, salt=salt, max_age=TOKEN_MAX_AGE)
    except signing.BadSignature:
        return False
    return payload == [SLUG, stage]


def url(request: HttpRequest, stage: str) -> str:
    token = signing.dumps([SLUG, stage], salt=_salt(request))
    query = urlencode({"registration_offer": stage, "token": token})
    return f"{reverse('download_file', args=[SLUG])}?{query}"


def offer(request: HttpRequest) -> dict[str, Any] | None:
    """Build the card only when the confirmation browser can get the real PDF."""
    if not getattr(settings, "DOWNLOADS_CATALOG_ENABLED", False) or not _salt(request):
        return None
    item = downloads_catalog.resource(SLUG)
    if item is None or item.has_custom_target:
        return None
    count(request, RegistrationResourceCount.Metric.VIEW)
    return {
        "title": item.title,
        "url": url(request, "click"),
    }
