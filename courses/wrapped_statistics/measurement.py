"""First-party measurements for Wrapped's public sharing funnel."""

import logging
import re

from django.core.cache import cache
from django.db import DEFAULT_DB_ALIAS, DatabaseError
from django.db.models import F
from django.http import HttpRequest
from django.utils import timezone

from core.db_router import aggregate_counter_write
from core.redirect_usage import classify_user_agent
from courses.models.wrapped import WrappedShareCount

logger = logging.getLogger(__name__)

Channel = WrappedShareCount.Channel
Metric = WrappedShareCount.Metric
SHARE_CHANNELS = (Channel.X, Channel.LINKEDIN)
CHANNEL_PARAMETER = "via"
_ACTION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_CLICK_RETRY_WINDOW = 600


def landing_channel(request: HttpRequest) -> Channel:
    source = request.GET.get(CHANNEL_PARAMETER)
    if source in SHARE_CHANNELS:
        return Channel(source)
    return Channel.DIRECT


def record_browser_action(
    request: HttpRequest, year: int, metric: Metric, channel: Channel
) -> None:
    if request.method != "GET":
        return
    purpose = request.headers.get("Sec-Purpose", "") + " " + request.headers.get("Purpose", "")
    if "prefetch" in purpose.lower() or "prerender" in purpose.lower():
        return
    ua_class, _ = classify_user_agent(request.headers.get("User-Agent"))
    if ua_class != "human":
        return

    click_key = None
    if metric == Metric.CLICK:
        action = request.GET.get("action", "")
        if _ACTION_ID.fullmatch(action):
            click_key = f"wrapped-share-click:{year}:{channel}:{action}"
            if not cache.add(click_key, True, _CLICK_RETRY_WINDOW) and cache.get(click_key):
                # With the fail-open Redis backend, a failed add and an empty
                # read mean the receipt is unavailable rather than a replay.
                return

    counts = WrappedShareCount.objects.using(DEFAULT_DB_ALIAS)
    try:
        with aggregate_counter_write():
            bucket, created = counts.get_or_create(
                year=year,
                day=timezone.now().date(),
                metric=metric,
                channel=channel,
                defaults={"count": 1},
            )
            if not created:
                counts.filter(pk=bucket.pk).update(count=F("count") + 1)
    except DatabaseError:
        # Keep sharing available if only the aggregate write fails. The log
        # deliberately carries no request, token or database exception details.
        if click_key is not None:
            cache.delete(click_key)
        logger.warning("wrapped_share_count_write_failed")
