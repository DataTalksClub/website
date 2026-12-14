"""Academy page-view counters: the daily, cookieless count DataOps reads.

``POST /academy/api/pageview`` (``academy.api.pageview``) calls :func:`record`.
The retired Academy site sent the same beacon to its signup Lambda, which kept
a DynamoDB counter per day, page and campaign; the Django cutover (6 December
2026) dropped it, which is why DataOps saw almost no Academy visits afterwards.
"""

from __future__ import annotations

import re
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from .models import AcademyPageview

PAGE_RE = re.compile(r"^/[a-z0-9/_-]{0,80}$")
BOT_RE = re.compile(r"bot|crawl|spider|headless|lighthouse|preview|curl|python-requests", re.I)
MAX_STR = 200
UTM_KEYS = ("utm_source", "utm_medium", "utm_campaign", "utm_content")


def _clean(value: Any) -> str:
    text = value.strip()[:MAX_STR] if isinstance(value, str) else ""
    return text.replace("|", "_") or "-"


def record(data: dict[str, Any], user_agent: str) -> str:
    """Count one view; returns ``counted``, ``bot`` or ``invalid_page``."""
    page = data.get("page")
    if not isinstance(page, str) or not PAGE_RE.match(page):
        return "invalid_page"
    if BOT_RE.search(user_agent or ""):
        return "bot"
    key = {
        "day": timezone.now().date(),
        "page": page,
        **{name: _clean(data.get(name)) for name in UTM_KEYS},
    }
    if AcademyPageview.objects.filter(**key).update(count=F("count") + 1):
        return "counted"
    try:
        with transaction.atomic():
            AcademyPageview.objects.create(count=1, **key)
    except IntegrityError:
        AcademyPageview.objects.filter(**key).update(count=F("count") + 1)
    return "counted"
