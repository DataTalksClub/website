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
from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from content.models import EventSource
from core.models import Sponsor
from event_registrants.models import (
    EventCohort,
    EventOperatorConfig,
    EventSponsor,
)
from event_registrants.models import EventRegistration as ProviderRegistration
from events.lifecycle import PUBLISHED_STATUSES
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


@receiver(post_save, sender=Event)
def plan_for_published_event(sender, instance, raw, using, update_fields, **kwargs):
    if raw or (update_fields and not {"status", "start_datetime"}.intersection(update_fields)):
        return
    if instance.status in PUBLISHED_STATUSES:
        # Authoring writes the event, speakers and config in one transaction.
        _plan_host_reminders_after_commit(instance.pk, using)


@receiver(post_save, sender=EventOperatorConfig)
def plan_for_changed_reminder_config(sender, instance, raw, using, update_fields, **kwargs):
    if raw or (
        update_fields
        and not {"reminders_enabled", "reminder_intervals"}.intersection(update_fields)
    ):
        return
    _plan_host_reminders_after_commit(instance.event_id, using)


def _plan_host_reminders_after_commit(event_id: int, using: str) -> None:
    from event_registrants.host_reminders import plan_host_reminders

    def plan() -> None:
        plan_host_reminders(event_id=event_id)

    transaction.on_commit(plan, using=using, robust=True)
