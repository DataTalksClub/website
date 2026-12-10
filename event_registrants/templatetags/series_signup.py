"""Member-only registration state for the series page's otherwise public schedule."""

from dataclasses import replace

from community_base.kernel.access import can_access
from django import forms, template

from events.series_registration import viewer_series_status

register = template.Library()


@register.simple_tag
def series_signup(series, user, groups):
    if not user.is_authenticated:
        return {"can_register": True, "upcoming_groups": groups}

    event_ids = [event["public_id"] for group in groups for event in group.events]
    standing, confirmed, skipped, skippable = viewer_series_status(series, user, event_ids)
    states = {**dict.fromkeys(skipped, "skipped"), **dict.fromkeys(confirmed, "confirmed")}

    annotated_groups = tuple(
        replace(
            group,
            events=tuple(
                {
                    **event,
                    "series_seat_state": states.get(event["public_id"]),
                    "series_can_skip": event["public_id"] in skippable,
                }
                for event in group.events
            ),
        )
        for group in groups
    )
    return {
        "registered": standing,
        "can_register": can_access(user, series),
        "form": forms.Form(),
        "upcoming_groups": annotated_groups,
    }
