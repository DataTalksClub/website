"""Complete a standing event-series signup after the entrance questionnaire."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from community_base.events.models import EventSeries
from community_base.kernel.access import can_access
from django.core.exceptions import ValidationError
from django.urls import reverse

from core.request_cache import memoized

from ..models import PendingIntent
from ..registry import CompletionResult, HandlerBase, PageCopy

SERIES_KEY = "series"


def _active_series(context: Mapping[str, Any], *, fresh: bool = False) -> EventSeries | None:
    raw = context.get(SERIES_KEY)
    if not isinstance(raw, str) or not raw.isdigit():
        return None
    from core.request_cache import current_memo
    from events.lifecycle import PUBLISHED_STATUSES

    series_id = int(raw)

    def load() -> EventSeries | None:
        from community_base.events.models import Event
        from django.db.models import Exists, OuterRef

        series: Any = (
            EventSeries.objects.filter(pk=series_id, is_active=True)
            .annotate(
                _ob_has_published=Exists(
                    Event.objects.filter(
                        event_series_id=OuterRef("pk"),
                        status__in=PUBLISHED_STATUSES,
                    )
                )
            )
            .first()
        )
        if series is None:
            return None
        available = not series.is_hidden or bool(series._ob_has_published)
        return series if available else None

    if fresh:
        memo = current_memo()
        fresh_key = ("onboarding.series.fresh", series_id)
        if memo is not None and fresh_key in memo:
            return memo.pop(fresh_key)  # type: ignore[no-any-return]
        return load()
    return memoized(("onboarding.series", series_id), load)


class SeriesHandler(HandlerBase):
    kind = SERIES_KEY
    title = "register for an event series"
    return_to_result = True
    result_label = "Open the series page"
    requires_context = True
    requires_confirmed_address = True

    def validate(self, context: Mapping[str, Any]) -> dict[str, Any]:
        series = _active_series(context)
        if series is None:
            raise ValidationError("This event series is unavailable.")
        return {SERIES_KEY: str(series.pk)}

    def describe(self, context: Mapping[str, Any]) -> str:
        series = _active_series(context)
        return f"register for {series.name}" if series else self.title

    def page_copy(self, context: Mapping[str, Any]) -> PageCopy:
        series = _active_series(context)
        return PageCopy(
            title=f"Register for {series.name}" if series else "Register for an event series",
            lede=(
                "Add a short bio and any links you would like to share, then confirm your "
                "email to register. You can edit them later in Account settings."
            ),
            submit="Register for all sessions",
        )

    def prepare(self, intent: PendingIntent) -> None:
        from community_base.events.models import Event
        from django.utils import timezone

        from core.request_cache import current_memo
        from events.lifecycle import is_published

        memo = current_memo()
        if memo is None:
            return
        raw = (intent.context or {}).get(SERIES_KEY)
        if not isinstance(raw, str) or not raw.isdigit():
            return
        series_id = int(raw)
        fresh_key = ("onboarding.series.fresh", series_id)
        if fresh_key not in memo:
            series = _active_series(intent.context or {}, fresh=False)
            memo[fresh_key] = series
        else:
            series = memo[fresh_key]
        if series is None:
            return
        occ_key = ("onboarding.series.occurrences", series_id)
        if occ_key not in memo:
            now = timezone.now()
            occurrences = [
                event
                for event in Event.objects.filter(event_series_id=series_id)
                .select_related("operator_config")
                .exclude(status__in=("draft", "cancelled", "archived"))
                .order_by("start_datetime", "pk")
                if is_published(event) and event.start_datetime > now
            ]
            for event in occurrences:
                event.event_series = series
            memo[occ_key] = occurrences
        policy_key = ("onboarding.series.mail_policy", intent.email_normalized)
        if policy_key not in memo:
            from events.series_mail import SERIES_REGISTERED

            from ..jobs import mail_policy

            cached_user = (
                intent.user
                if intent.user_id and PendingIntent.user.field.is_cached(intent)
                else None
            )
            memo[policy_key] = mail_policy(
                SERIES_REGISTERED,
                category="events",
                to=intent.email_normalized,
                user=cached_user,
            )

    def complete(self, user: Any, intent: PendingIntent) -> CompletionResult:
        from events.registration import register_for_event_series

        series = _active_series(intent.context or {}, fresh=True)
        if series is None or not can_access(user, series):
            return CompletionResult(
                url=reverse("events"),
                message="This event series is no longer available.",
                followup=False,
            )
        register_for_event_series(series, user)
        return CompletionResult(
            url=reverse("event-series-detail", kwargs={"slug": series.slug}),
            message=f"You're registered for {series.name}.",
            followup=False,
        )
