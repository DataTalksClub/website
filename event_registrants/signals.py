"""Signal receivers for the shared ``events.Event`` row and its site-side relations.

Every write to an event or anything an event record is drawn from invalidates
the cached event records (``events.queries``).

There is no model-level picture rule any more: an event's picture is the
HTML/CSS event-art drawn from its type, speakers and date
(``events.publication``), so saving an event without an uploaded banner is
allowed.
"""

from __future__ import annotations

from community_base.events.models import Event, EventHost, Host
from community_base.events.models import EventRegistration as NativeRegistration
from django.db.models.signals import post_delete, post_save

from content.models import EventSource
from core.models import Sponsor
from event_registrants.models import (
    EventCohort,
    EventOperatorConfig,
    EventSponsor,
)
from event_registrants.models import EventRegistration as ProviderRegistration
from events.queries import invalidate_event_record_caches

for _model in (
    Event,
    EventHost,
    Host,
    NativeRegistration,
    EventSource,
    Sponsor,
    EventOperatorConfig,
    EventSponsor,
    EventCohort,
    ProviderRegistration,
):
    post_save.connect(
        invalidate_event_record_caches,
        sender=_model,
        dispatch_uid=f"event_registrants.invalidate_event_caches.save.{_model._meta.label_lower}",
    )
    post_delete.connect(
        invalidate_event_record_caches,
        sender=_model,
        dispatch_uid=f"event_registrants.invalidate_event_caches.delete.{_model._meta.label_lower}",
    )
