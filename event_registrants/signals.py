"""Model-level picture rule for the shared ``events.Event`` row.

``community_base`` owns the ``Event`` model, so the site cannot add a column
constraint or override ``save()``.  This ``pre_save`` receiver refuses saving
an *existing* event that has no picture -- the same rule the PostgreSQL
constraint triggers enforce at commit, here also on SQLite (local development
and the test suite).  A new row is exempt: ``create_event_identity`` writes its
picture right after inserting it, inside the same transaction, before anything
saves the row again.
"""

from __future__ import annotations

from typing import Any

from community_base.events.models import Event, EventHost, Host
from community_base.events.models import EventRegistration as NativeRegistration
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver

from content.models import EventSource
from core.models import Sponsor
from event_registrants.models import (
    EventCohort,
    EventOperatorConfig,
    EventSponsor,
)
from event_registrants.models import EventRegistration as ProviderRegistration
from events.pictures import EventPictureRequired
from events.queries import invalidate_event_record_caches


@receiver(pre_save, sender=Event, dispatch_uid="event_registrants.event_requires_picture")
def event_requires_picture(
    sender: type[Event], instance: Event, raw: bool = False, **kwargs: Any
) -> None:
    del sender, kwargs
    if raw or instance._state.adding or instance.pk is None:
        return
    if instance.status == "archived":
        # A retired event is exempt: it may be archived without a picture.
        return
    from .models import EventOperatorConfig

    has_picture = (
        EventOperatorConfig.objects.using(instance._state.db or "default")
        .filter(event_id=instance.pk, banner_object_key__isnull=False)
        .exclude(banner_object_key="")
        .exists()
    )
    if not has_picture:
        raise EventPictureRequired()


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
