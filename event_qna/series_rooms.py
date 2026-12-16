"""Maintain native room ownership on supported series writes."""

from typing import Any

from community_base.events.models import Event, EventSeries
from django.conf import settings
from django.core.cache import cache
from django.db import DEFAULT_DB_ALIAS
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver

from events.lifecycle import is_published

from .models import EventQnaSession

#: Event fields an attendee's room access derives from (``can_attend_qna``):
#: publish state, the event's access level and the series contributing its own
#: level and shared room. Only their saves push a resync hint.
_ACCESS_FIELDS = frozenset({"status", "required_level", "event_series", "event_series_id"})
#: Series fields whose presence in ``update_fields`` marks a series move, and
#: whose saves alone may spend the pre-save read of the prior series.
_SERIES_FIELDS = frozenset({"event_series", "event_series_id"})
#: The instance attribute that carries the pre-save series identity across
#: pre_save into post_save.
_PRIOR_SERIES_ATTR = "_event_qna_prior_series_id"


def _captured_prior_series(instance: Any) -> tuple[bool, int | None]:
    """(captured, prior series id): only a captured identity may hint a move.

    An absent capture means "this save cannot prove a move" — never "the
    event was standalone" — so unrelated saves of a series event cannot
    strand-hint its standalone room.
    """

    captured = getattr(instance, _PRIOR_SERIES_ATTR, None)
    if isinstance(captured, tuple):
        return True, captured[0]
    return False, None


def _forget_prior_series(instance: Any) -> None:
    if hasattr(instance, _PRIOR_SERIES_ATTR):
        setattr(instance, _PRIOR_SERIES_ATTR, None)


def _notify_access_change(
    event, *, prior_captured: bool, prior_series: int | None, update_fields, using: str
) -> None:
    """Push one room resync hint after an access-relevant Event save.

    With HTTP polling removed, a connected socket only re-reads the room when
    a topic hint arrives. Session-level writes hint through
    ``services._invalidate_poll_state_for_session``; an Event-level access
    change (unpublish, required level, series move) would otherwise leave
    clients subscribed to a room they can no longer read until the socket
    itself ends. Best-effort and fail-open: a missed hint costs one stale
    socket, never a save.

    Two budget rules keep ordinary writes free of the hint's costs:

    - Only a save whose ``update_fields`` names an access field pays the room
      resolution. The repo's access transitions all save narrow updates (the
      status services save ``("status", "updated_at")``, the series attach
      and detach services save the series fields), while a full save without
      ``update_fields`` is the ordinary form edit shape and resolves nothing.
    - A series move also hints the room the event came FROM, so the listeners
      it strands on the old topic resync once — a moved-out participant's
      resync read then routes them into the room they now belong to, and one
      that lost access along the way ends their room instead. The prior
      series is read pre-save (the post-save row already holds the new
      value), and only the series-field saves pay that read.
    """

    if not settings.QNA_WEBSOCKETS_ENABLED or not settings.QNA_REDIS_URL:
        return
    if update_fields is None or not _ACCESS_FIELDS & set(update_fields):
        return
    if event.public_id is None:
        return
    from .realtime import notify_after_commit
    from .services import _poll_state_key

    def invalidate() -> None:
        try:
            cache.delete(_poll_state_key(event.public_id))
        except Exception:
            pass

    try:
        from events.cohorts import resolve_qna_room

        room = resolve_qna_room(event, using=using)
    except Exception:
        room = None
    if room is not None:
        notify_after_commit(room.session.pk, invalidate)
    if not prior_captured or prior_series == event.event_series_id:
        return
    try:
        prior_room = (
            EventQnaSession.objects.using(using).filter(series_id=prior_series).first()
            if prior_series is not None
            else EventQnaSession.objects.using(using).filter(event_id=event.pk).first()
        )
        if prior_room is not None:
            notify_after_commit(prior_room.pk, invalidate)
    except Exception:
        return


def ensure_series_room(series_id: int, *, using: str = DEFAULT_DB_ALIAS) -> EventQnaSession:
    room, _created = EventQnaSession.objects.using(using).get_or_create(
        series_id=series_id, defaults={"state": EventQnaSession.State.OPEN}
    )
    return room


@receiver(pre_save, sender=Event, dispatch_uid="event_qna.capture_prior_series")
def capture_prior_series(sender, instance: Any, *, raw, using, update_fields, **kwargs) -> None:
    """Remember the series an event leaves, on the saves that can move it.

    The post-save row already holds the new value, so the prior series can
    only come from before the write. Only saves whose ``update_fields`` name
    the series fields pay the one read: the attach/detach services save those
    fields, and no other Event save — ordinary edits included — spends
    anything here.
    """

    if raw or instance.pk is None:
        return
    if update_fields is None or not _SERIES_FIELDS & set(update_fields):
        _forget_prior_series(instance)
        return
    try:
        prior = (
            Event.objects.using(using)
            .filter(pk=instance.pk)
            .values_list("event_series_id", flat=True)
            .first()
        )
        instance.__dict__[_PRIOR_SERIES_ATTR] = (prior,)
    except Exception:
        _forget_prior_series(instance)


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
    captured, prior_series = _captured_prior_series(instance)
    _notify_access_change(
        instance,
        prior_captured=captured,
        prior_series=prior_series,
        update_fields=update_fields,
        using=using,
    )
    _forget_prior_series(instance)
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
