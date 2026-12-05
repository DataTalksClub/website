"""Event participation for Wrapped, from the two sources that are tied to an account.

Registration and attendance stay separate facts:

* Site registrations (`events.EventRegistration`) can be `attended`; that is the
  only source of an attendance count.
* Imported provider registrations (`event_registrants.EventRegistration`) are
  registrations only -- Luma and Eventbrite statuses say nothing about whether
  the person came -- and count only when the registrant identity is already
  connected to an account.  Identities with no account stay disconnected here;
  nothing is matched by name or guessed.

An event in both sources counts once per member.
"""

from collections import defaultdict
from dataclasses import dataclass, field

from django.contrib.auth import get_user_model

from events.lifecycle import PUBLISHED_STATUSES

SITE_REGISTERED_STATUSES = ("confirmed", "attended")
IMPORTED_NOT_REGISTERED_STATUSES = ("declined",)


@dataclass
class MemberEventActivity:
    registered: set = field(default_factory=set)
    attended: set = field(default_factory=set)


def wrapped_event_activity(year_start, year_end) -> dict:
    """`{user_id: MemberEventActivity}` for events starting in the window."""

    from community_base.events.models import EventRegistration as SiteRegistration

    from event_registrants.models import EventRegistration as ImportedRegistration

    activity: defaultdict[int, MemberEventActivity] = defaultdict(MemberEventActivity)
    in_year = {
        "event__start_datetime__gte": year_start,
        "event__start_datetime__lte": year_end,
    }
    published = {"event__status__in": PUBLISHED_STATUSES}

    site_rows = SiteRegistration.objects.filter(
        user__isnull=False, **in_year, **published
    ).values_list("user_id", "event_id", "status", "attended_at")
    for user_id, event_id, status, attended_at in site_rows:
        if status in SITE_REGISTERED_STATUSES or attended_at is not None:
            activity[user_id].registered.add(event_id)
        if status == "attended" or attended_at is not None:
            activity[user_id].attended.add(event_id)

    imported_rows = (
        ImportedRegistration.objects.filter(identity__account__isnull=False, **in_year, **published)
        .exclude(status__in=IMPORTED_NOT_REGISTERED_STATUSES)
        .values_list("identity__account_id", "event_id")
    )
    for user_id, event_id in imported_rows:
        activity[user_id].registered.add(event_id)

    return dict(activity)


def event_only_students(event_activity: dict, known_students: set) -> set:
    """Users with event activity and no course activity, as user objects."""

    known_ids = {student.id for student in known_students}
    missing = [uid for uid in event_activity if uid not in known_ids]
    if not missing:
        return set()
    return set(get_user_model().objects.filter(id__in=missing, is_active=True))
