"""Maintain native room ownership on supported series writes."""

from community_base.events.models import Event, EventSeries
from django.core.cache import cache
from django.db import DEFAULT_DB_ALIAS
from django.db.models.signals import post_save
from django.dispatch import receiver

from events.lifecycle import is_published

from .models import EventQnaSession


def ensure_series_room(series_id: int, *, using: str = DEFAULT_DB_ALIAS) -> EventQnaSession:
    room, _created = EventQnaSession.objects.using(using).get_or_create(
        series_id=series_id, defaults={"state": EventQnaSession.State.OPEN}
    )
    return room


@receiver(post_save, sender=EventSeries, dispatch_uid="event_qna.create_series_room")
def create_series_room(sender, instance, *, created, raw, using, **kwargs):
    if created and not raw:
        ensure_series_room(instance.pk, using=using)


@receiver(post_save, sender=Event, dispatch_uid="event_qna.ensure_occurrence_room")
def ensure_occurrence_room(sender, instance, *, raw, using, update_fields, **kwargs):
    if raw:
        return
    # An Event-level access change (publish/unpublish, archive, required
    # level, series move) must not leave a warm public QnA poll snapshot that
    # still vouches the old published/access fields: the warm path re-checks
    # those fields from the snapshot with no SQL, so drop it on any Event
    # save with a public id. Best-effort and fail-open; one Redis DEL.
    if instance.public_id is not None:
        try:
            cache.delete(f"qna:poll-state:v1:{instance.public_id}")
        except Exception:
            pass
    changing_series = update_fields is not None and bool(
        {"event_series", "event_series_id"} & update_fields
    )
    if instance.event_series_id is not None and (
        update_fields is None or changing_series or "status" in update_fields
    ):
        ensure_series_room(instance.event_series_id, using=using)
    if changing_series and instance.event_series_id is not None:
        from events.cohorts import _ensure_curated_room_owner, cohort_link

        link = cohort_link(instance)
        if link is not None and link.hosts_cohort_qna:
            _ensure_curated_room_owner(instance)
    if (
        changing_series
        and instance.event_series_id is None
        and instance.public_id is not None
        and is_published(instance)
    ):
        EventQnaSession.objects.using(using).get_or_create(
            event_id=instance.pk, defaults={"state": EventQnaSession.State.OPEN}
        )
