"""First-party measurements for Wrapped's public sharing funnel."""

import logging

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
        logger.warning("wrapped_share_count_write_failed")
