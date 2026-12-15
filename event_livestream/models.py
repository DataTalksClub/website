"""One durable livestream automation row per event occurrence.

The DataOps Card is the business source of the opt-in (``mode``) and the
Zoom meeting reference; this row owns the single state machine, the provider
resource ids Dapier returned, and the last safe error.  Provider secrets
(ingest address, stream key, Zoom host link) never reach this table.
"""

from __future__ import annotations

import uuid

from community_base.events.models import Event
from django.db import models


class ManagedBroadcast(models.Model):
    # Confirmed by the provider for the stored broadcast and stream binding.
    managed_recovery = models.BooleanField(default=False)
    feed_missing_since = models.DateTimeField(null=True, blank=True)
    interruption_alerted_at = models.DateTimeField(null=True, blank=True)
    recovery_attempts = models.PositiveSmallIntegerField(default=0)
    recovery_retry_at = models.DateTimeField(null=True, blank=True)
    recovery_stopped_reason = models.CharField(max_length=64, blank=True, default="")
    recovery_escalated_at = models.DateTimeField(null=True, blank=True)
    ingest_restored_at = models.DateTimeField(null=True, blank=True)
    finish_requested_at = models.DateTimeField(null=True, blank=True)
    finish_confirmed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        abstract = True


class EventLivestream(ManagedBroadcast):
    class Mode(models.TextChoices):
        OFF = "off", "Off"
        AUTO = "auto", "Automatic"
        MANUAL = "manual", "Manual"

    class State(models.TextChoices):
        OFF = "off", "Off"
        WAITING = "waiting", "Waiting for prepare time"
        PREPARED = "prepared", "Prepared"
        STARTING = "starting", "Starting"
        LIVE = "live", "Live"
        SENT = "sent", "Live, attendees emailed"
        MANUAL = "manual", "Manual"
        FAILED = "failed", "Needs attention"
        CANCELLED = "cancelled", "Cancelled"
        FINISHED = "finished", "Finished"

    class Privacy(models.TextChoices):
        PUBLIC = "public", "Public"
        UNLISTED = "unlisted", "Unlisted"

    event = models.OneToOneField(Event, on_delete=models.CASCADE, related_name="livestream")
    mode = models.CharField(max_length=10, choices=Mode.choices, default=Mode.OFF)
    state = models.CharField(max_length=12, choices=State.choices, default=State.OFF)
    zoom_meeting_id = models.CharField(max_length=20, blank=True, default="")
    #: True when automation created the Zoom meeting (the Card had none); only
    #: such a meeting is ever deleted by cleanup.
    zoom_meeting_created = models.BooleanField(default=False)
    source_ref = models.CharField(max_length=120, blank=True, default="")
    privacy = models.CharField(max_length=10, choices=Privacy.choices, default=Privacy.PUBLIC)
    broadcast_id = models.CharField(max_length=64, blank=True, default="")
    stream_id = models.CharField(max_length=128, blank=True, default="")
    watch_url = models.URLField(max_length=300, blank=True, default="")
    studio_url = models.URLField(max_length=300, blank=True, default="")
    #: The launch-batch reference of the link automation itself published, so
    #: its own earlier notice is never mistaken for a launch made from Studio.
    published_ref = models.CharField(max_length=24, blank=True, default="")
    #: The event image uploaded as the broadcast thumbnail: which broadcast it
    #: went to and the sha256 of the poster PNG, so a missing or stale
    #: thumbnail is detectable and never silently left as the channel default.
    thumbnail_broadcast_id = models.CharField(max_length=64, blank=True, default="")
    thumbnail_sha256 = models.CharField(max_length=64, blank=True, default="")
    thumbnail_set_at = models.DateTimeField(null=True, blank=True)
    thumbnail_attempted_at = models.DateTimeField(null=True, blank=True)
    thumbnail_alerted_at = models.DateTimeField(null=True, blank=True)
    thumbnail_error = models.CharField(max_length=300, blank=True, default="")
    #: Academy playlist placement: which playlist the current broadcast was
    #: filed in, and the last attempt. Independent from the thumbnail and the
    #: stream itself: a failure never blocks the broadcast, is retried on the
    #: tick, and never duplicates (one call per broadcast id).
    academy_playlist_id = models.CharField(max_length=64, blank=True, default="")
    academy_playlist_broadcast_id = models.CharField(max_length=64, blank=True, default="")
    academy_playlist_added_at = models.DateTimeField(null=True, blank=True)
    academy_playlist_attempted_at = models.DateTimeField(null=True, blank=True)
    academy_playlist_alerted_at = models.DateTimeField(null=True, blank=True)
    academy_playlist_error = models.CharField(max_length=300, blank=True, default="")
    provider_ready = models.BooleanField(null=True, blank=True)
    #: The event start the current provider resources were prepared for.
    prepared_for_start = models.DateTimeField(null=True, blank=True)
    prepared_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    live_at = models.DateTimeField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    last_error_code = models.CharField(max_length=64, blank=True, default="")
    last_error_message = models.CharField(max_length=300, blank=True, default="")
    last_error_at = models.DateTimeField(null=True, blank=True)
    #: The live-start announcement in DTC #announcements.  ``live_observed_at``
    #: is when the exact prepared broadcast was first seen live by the
    #: announcement tick (``live_at`` above stays the notice reconcile's own);
    #: the claim
    #: (state ``sending``) is written before the post, so a reconnect, a late
    #: tick or a retry never posts twice for one broadcast.  ``sent`` holds the
    #: provider receipt (``<channel>:<ts>``); ``skipped``/``expired``/``failed``
    #: are terminal and carry the reason in ``announcement_error``.
    live_observed_at = models.DateTimeField(null=True, blank=True)
    announcement_broadcast_id = models.CharField(max_length=64, blank=True, default="")
    announcement_state = models.CharField(max_length=12, blank=True, default="")
    announcement_claimed_at = models.DateTimeField(null=True, blank=True)
    announcement_attempts = models.PositiveSmallIntegerField(default=0)
    announcement_next_attempt_at = models.DateTimeField(null=True, blank=True)
    announcement_sent_at = models.DateTimeField(null=True, blank=True)
    announcement_receipt = models.CharField(max_length=64, blank=True, default="")
    announcement_error = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = (models.Index(fields=("mode", "state"), name="event_livestream_mode_state"),)

    def __str__(self) -> str:
        return f"livestream:{self.event_id}:{self.state}"


class LivestreamRehearsal(ManagedBroadcast):
    """Isolated DataOps rehearsal: no Event, no registrants, no public listing.

    One row per ``idempotency_key``. The website owns hard-coded Unlisted
    privacy and all provider calls through Dapier; the row never stores an
    ingest address, stream key or Zoom host credential. Provider ids and the
    watch URL are kept through finish so the replay stays under the same ID.
    """

    class State(models.TextChoices):
        WAITING = "waiting", "Waiting for prepare time"
        PREPARED = "prepared", "Prepared"
        STARTING = "starting", "Starting"
        LIVE = "live", "Live"
        FINISHED = "finished", "Finished"
        FAILED = "failed", "Needs attention"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    idempotency_key = models.CharField(max_length=128, unique=True)
    title = models.CharField(max_length=200)
    scheduled_start = models.DateTimeField()
    zoom_meeting_id = models.CharField(max_length=20, blank=True, default="")
    zoom_meeting_created = models.BooleanField(default=False)
    state = models.CharField(max_length=12, choices=State.choices, default=State.WAITING)
    privacy = models.CharField(max_length=10, default="unlisted")
    broadcast_id = models.CharField(max_length=64, blank=True, default="")
    stream_id = models.CharField(max_length=128, blank=True, default="")
    watch_url = models.URLField(max_length=300, blank=True, default="")
    studio_url = models.URLField(max_length=300, blank=True, default="")
    #: Authoritative provider privacy (from Dapier check/readback), never the request.
    provider_privacy = models.CharField(max_length=20, blank=True, default="")
    zoom_livestream_configured = models.BooleanField(default=False)
    provider_ready = models.BooleanField(null=True, blank=True)
    prepared_for_start = models.DateTimeField(null=True, blank=True)
    prepared_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    live_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    original_finished_at = models.DateTimeField(null=True, blank=True)
    retry_until = models.DateTimeField(null=True, blank=True)
    thumbnail_broadcast_id = models.CharField(max_length=64, blank=True, default="")
    thumbnail_sha256 = models.CharField(max_length=64, blank=True, default="")
    thumbnail_set_at = models.DateTimeField(null=True, blank=True)
    thumbnail_attempted_at = models.DateTimeField(null=True, blank=True)
    thumbnail_error = models.CharField(max_length=300, blank=True, default="")
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    last_error_code = models.CharField(max_length=64, blank=True, default="")
    last_error_message = models.CharField(max_length=300, blank=True, default="")
    last_error_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = (models.Index(fields=("state", "scheduled_start"), name="rehearsal_state_start"),)

    def __str__(self) -> str:
        return f"rehearsal:{self.id}:{self.state}"
