"""Event livestream automation: state machine, admin API and Studio panel (synthetic data)."""

from __future__ import annotations

import base64
import hashlib
import json
import uuid
from datetime import timedelta
from typing import Any
from unittest.mock import patch

from community_base.jobs.models import JobIntent
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.studio_roles import set_single_studio_role, synchronize_studio_roles
from accounts.studio_test_support import make_studio_user
from event_livestream import dapier
from event_livestream import services as livestream_services
from event_livestream.dapier import DapierError
from event_livestream.models import EventLivestream
from event_livestream.services import (
    _safe_error_text,
    configure_livestream,
    reconcile_due,
    retry_livestream,
    serialize,
)
from event_registrants.registrant_mail import STREAM_CALENDAR_HANDLER
from events.launch_mail import HANDLER
from events.tests.cohort_fixtures import make_event
from management_auth.constants import DEFAULT_CREDENTIAL_LIFETIME, DIGEST_ALGORITHM, DIGEST_VERSION
from management_auth.models import APICredential, APIPrincipal
from management_auth.services import create_principal
from management_auth.tokens import encode_secret, generate_token

User = get_user_model()
REAL_CALL = dapier.call
REAL_POSTER = livestream_services._poster
ZOOM = "81234567890"
WATCH = "https://www.youtube.com/watch?v=abcDeFG1234"
STUDIO = "https://studio.youtube.com/video/abcDeFG1234/livestreaming"
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic-poster"
SETTINGS = {
    "EVENT_LIVESTREAM_DAPIER_URL": "https://dapier.example.invalid",
    "EVENT_LIVESTREAM_DAPIER_TOKEN": "x" * 40,
}


class FakeDapier:
    """Records every operation; the meeting starts only when the test says so."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.meeting_started = False
        self.youtube_live = False
        self.fail: dict[str, DapierError] = {}
        self.thumbnails: list[dict[str, Any]] = []

    def __call__(self, op: str, payload: dict[str, Any], **_: Any) -> dict[str, Any]:
        if op == "thumbnail":
            self.thumbnails.append(payload)
            if "thumbnail" in self.fail:
                raise self.fail["thumbnail"]
            return {"thumbnail_set": True}
        self.calls.append((op, payload))
        if op in self.fail:
            raise self.fail[op]
        if op == "prepare":
            created = {}
            if payload.get("zoom_create"):
                created = {"zoom_meeting_id": "89999999999", "zoom_meeting_created": True}
            return {
                "broadcast_id": payload.get("broadcast_id") or "abcDeFG1234",
                "stream_id": payload.get("stream_id") or "stream-1",
                "watch_url": WATCH,
                "studio_url": STUDIO,
                "zoom_livestream_configured": True,
                "managed_recovery": payload.get("managed_recovery", False),
                **created,
            }
        if op == "delete":
            return {"zoom_meeting_deleted": bool(payload.get("zoom_meeting_id"))}
        if op == "start":
            if not self.meeting_started:
                raise DapierError("meeting_not_started", "The host has not started the meeting.")
            return {"status": "started"}
        if op == "check":
            return {"life_cycle_status": "live" if self.youtube_live else "ready"}
        return {}

    def ops(self) -> list[str]:
        return [op for op, _ in self.calls]


@override_settings(**SETTINGS)
class LivestreamStateMachineTests(TestCase):
    def setUp(self) -> None:
        self.event = make_event("Synthetic livestream rehearsal", days=1)
        self.start = self.event.start_datetime
        self.fake = FakeDapier()
        patcher = patch.object(dapier, "call", self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.poster = (PNG, hashlib.sha256(PNG).hexdigest())
        poster = patch("event_livestream.services._poster", side_effect=lambda event: self.poster)
        poster.start()
        self.addCleanup(poster.stop)

    def _enable(self, **extra: Any) -> EventLivestream:
        configure_livestream(
            {"mode": "auto", "zoom_meeting_id": ZOOM, "source_ref": "dataops:card:abc", **extra},
            event_id=self.event.content_id,
        )
        return EventLivestream.objects.get(event=self.event)

    def _tick(self, at) -> EventLivestream:
        reconcile_due(at)
        return EventLivestream.objects.get(event=self.event)

    def test_card_meeting_is_reused_and_never_recreated(self) -> None:
        self._enable()
        self._tick(self.start - timedelta(minutes=30))
        prepare = self.fake.calls[0][1]
        self.assertEqual(prepare["zoom_meeting_id"], ZOOM)
        self.assertNotIn("zoom_create", prepare)

    def test_missing_meeting_is_created_at_t60_once_and_kept_across_syncs(self) -> None:
        configure_livestream(
            {"mode": "auto", "zoom_meeting_id": None}, event_id=self.event.content_id
        )
        row = self._tick(self.start - timedelta(minutes=61))
        self.assertEqual(self.fake.ops(), [])
        row = self._tick(self.start - timedelta(minutes=59))
        prepare = self.fake.calls[0][1]
        self.assertIsNone(prepare["zoom_meeting_id"])
        self.assertEqual(prepare["zoom_create"]["duration_minutes"], 60)
        self.assertEqual((row.zoom_meeting_id, row.zoom_meeting_created), ("89999999999", True))
        # The Card syncs again with no meeting of its own: the created one stays.
        configure_livestream(
            {"mode": "auto", "zoom_meeting_id": None}, event_id=self.event.content_id
        )
        row = EventLivestream.objects.get(event=self.event)
        self.assertEqual(row.zoom_meeting_id, "89999999999")
        self.assertEqual(row.state, "prepared")
        # A reschedule asks Dapier to reconcile the same marked meeting, not a new one.
        new_start = self.start + timedelta(minutes=15)
        self.event.start_datetime = new_start
        self.event.end_datetime = new_start + timedelta(hours=1)
        self.event.save(update_fields=("start_datetime", "end_datetime"))
        self._tick(self.start - timedelta(minutes=40))
        again = self.fake.calls[1][1]
        self.assertIsNone(again["zoom_meeting_id"])
        self.assertIn("zoom_create", again)
        # Turning it off deletes only what automation created.
        configure_livestream({"mode": "off"}, event_id=self.event.content_id)
        row = self._tick(self.start - timedelta(minutes=35))
        self.assertEqual(self.fake.calls[-1], ("delete", self.fake.calls[-1][1]))
        self.assertEqual(self.fake.calls[-1][1]["zoom_meeting_id"], "89999999999")
        self.assertEqual(row.zoom_meeting_id, "")

    def test_card_meeting_is_never_sent_for_deletion(self) -> None:
        self._enable()
        self._tick(self.start - timedelta(minutes=30))
        configure_livestream({"mode": "off"}, event_id=self.event.content_id)
        self._tick(self.start - timedelta(minutes=20))
        self.assertIsNone(self.fake.calls[-1][1]["zoom_meeting_id"])

    def test_full_timeline_prepares_at_t60_waits_for_host_and_sends_once_live(self) -> None:
        row = self._enable(privacy="unlisted")
        self.assertEqual(row.state, "waiting")

        row = self._tick(self.start - timedelta(minutes=61))
        self.assertEqual(row.state, "waiting")
        self.assertEqual(self.fake.ops(), [])

        row = self._tick(self.start - timedelta(minutes=59))
        self.assertEqual(row.state, "prepared")
        self.assertEqual(row.broadcast_id, "abcDeFG1234")
        prepare = self.fake.calls[0][1]
        self.assertEqual(prepare["privacy"], "unlisted")
        self.assertEqual(prepare["zoom_meeting_id"], ZOOM)
        self.assertEqual(prepare["event_ref"], f"dtc-event-{self.event.content_id}")

        # At preparation, the event link changes and one calendar update is queued.
        self.event.refresh_from_db()
        self.assertEqual(self.event.location, WATCH)
        self.assertEqual(JobIntent.objects.filter(handler=STREAM_CALENDAR_HANDLER).count(), 1)
        join = self.client.get(reverse("public-event-join", args=[self.event.public_id]))
        self.assertRedirects(join, WATCH, fetch_redirect_response=False)

        # Up to T-10 there is no separate "starting soon" email.
        row = self._tick(self.start - timedelta(minutes=11))
        self.assertFalse(JobIntent.objects.filter(handler=HANDLER).exists())
        self.assertEqual(JobIntent.objects.filter(handler=STREAM_CALENDAR_HANDLER).count(), 1)

        # At T-10 the separate launch notice is queued; the lifecycle stays prepared.
        row = self._tick(self.start - timedelta(minutes=10))
        self.assertEqual(row.state, "prepared")
        self.assertEqual(row.sent_at, None)
        self.event.refresh_from_db()
        self.assertEqual(self.event.location, WATCH)
        self.assertEqual(JobIntent.objects.filter(handler=HANDLER).count(), 1)

        # Before the scheduled start nothing is started, even if the host is in early.
        self.fake.meeting_started = True
        row = self._tick(self.start - timedelta(minutes=5))
        self.assertNotIn("start", self.fake.ops())
        self.assertEqual(row.state, "prepared")
        self.assertEqual(JobIntent.objects.filter(handler=HANDLER).count(), 1)

        # At start time but the host has not started Zoom: wait, no error.
        self.fake.meeting_started = False
        row = self._tick(self.start + timedelta(seconds=30))
        self.assertEqual(row.state, "prepared")
        self.assertEqual(row.last_error_code, "")

        self.fake.meeting_started = True
        row = self._tick(self.start + timedelta(minutes=1))
        self.assertEqual(row.state, "starting")

        # Going live confirms the same link: no second batch.
        self.fake.youtube_live = True
        row = self._tick(self.start + timedelta(minutes=2))
        self.assertEqual(row.state, "sent")
        self.event.refresh_from_db()
        self.assertEqual(self.event.location, WATCH)
        self.assertEqual(JobIntent.objects.filter(handler=HANDLER).count(), 1)

        # The managed broadcast is monitored without sending again.
        calls = len(self.fake.calls)
        self._tick(self.start + timedelta(minutes=3))
        self.assertEqual(self.fake.ops()[calls:], ["recovery-check"])
        self.assertEqual(JobIntent.objects.filter(handler=HANDLER).count(), 1)

    def test_prepared_broadcast_gets_the_event_poster_once(self) -> None:
        self._enable()
        row = self._tick(self.start - timedelta(minutes=59))
        self.assertEqual(len(self.fake.thumbnails), 1)
        upload = self.fake.thumbnails[0]
        self.assertEqual(upload["event_ref"], f"dtc-event-{self.event.content_id}")
        self.assertEqual(upload["broadcast_id"], "abcDeFG1234")
        self.assertEqual(upload["content_type"], "image/png")
        self.assertEqual(base64.b64decode(upload["image_b64"]), PNG)
        self.assertEqual(row.thumbnail_sha256, self.poster[1])
        self.assertEqual(row.thumbnail_broadcast_id, "abcDeFG1234")
        self.assertTrue(serialize(row)["thumbnail"]["set"])
        # Later ticks do not upload it again.
        self._tick(self.start - timedelta(minutes=30))
        self.assertEqual(len(self.fake.thumbnails), 1)

    def test_poster_is_attempted_before_calendar_and_join_publish(self) -> None:
        self._enable()
        seen: dict[str, Any] = {}
        original = FakeDapier.__call__

        def spy(fake, op, payload, **kwargs):
            if op == "thumbnail":
                seen["calendar_at_thumbnail"] = JobIntent.objects.filter(
                    handler=STREAM_CALENDAR_HANDLER
                ).count()
                from community_base.events.models import Event as LiveEvent

                seen["location_at_thumbnail"] = LiveEvent.objects.get(pk=self.event.pk).location
            return original(fake, op, payload, **kwargs)

        with patch.object(FakeDapier, "__call__", spy):
            row = self._tick(self.start - timedelta(minutes=59))
        # The provider poster update ran before any calendar/Join publishing.
        self.assertEqual(len(self.fake.thumbnails), 1)
        self.assertEqual(seen.get("calendar_at_thumbnail"), 0)
        self.assertNotEqual(seen.get("location_at_thumbnail"), WATCH)
        # The same tick still publishes the link and queues the calendar update.
        self.assertEqual(row.thumbnail_sha256, self.poster[1])
        self.assertEqual(JobIntent.objects.filter(handler=STREAM_CALENDAR_HANDLER).count(), 1)
        self.event.refresh_from_db()
        self.assertEqual(self.event.location, WATCH)

    def test_calendar_and_join_publish_even_when_poster_fails(self) -> None:
        self._enable()
        self.fake.fail["thumbnail"] = DapierError("provider_error", "YouTube is down.")
        with patch("accounts.services.newsletter_sync_health.send_ops_alert"):
            row = self._tick(self.start - timedelta(minutes=59))
        self.assertEqual(row.state, "prepared")
        self.assertIn("provider_error", row.thumbnail_error)
        self.assertFalse(serialize(row)["thumbnail"]["set"])
        # Attendee-facing publishing stayed independent of the thumbnail failure.
        self.event.refresh_from_db()
        self.assertEqual(self.event.location, WATCH)
        self.assertEqual(JobIntent.objects.filter(handler=STREAM_CALENDAR_HANDLER).count(), 1)
        join = self.client.get(reverse("public-event-join", args=[self.event.public_id]))
        self.assertRedirects(join, WATCH, fetch_redirect_response=False)

    def test_unconfirmed_thumbnail_response_is_a_visible_retryable_failure(self) -> None:
        self._enable()
        original = FakeDapier.__call__

        def no_confirm(fake, op, payload, **kwargs):
            if op == "thumbnail":
                fake.thumbnails.append(payload)
                return {"thumbnail_set": False}
            return original(fake, op, payload, **kwargs)

        with (
            patch.object(FakeDapier, "__call__", no_confirm),
            patch("accounts.services.newsletter_sync_health.send_ops_alert"),
        ):
            row = self._tick(self.start - timedelta(minutes=59))
        self.assertIn("thumbnail_unexpected", row.thumbnail_error)
        self.assertFalse(serialize(row)["thumbnail"]["set"])
        # The stream link still went out; the missing art stays visible for retry.
        self.event.refresh_from_db()
        self.assertEqual(self.event.location, WATCH)
        self.assertEqual(JobIntent.objects.filter(handler=STREAM_CALENDAR_HANDLER).count(), 1)

    def test_poster_must_be_valid_1280x720_website_artwork(self) -> None:
        with patch(
            "events.picture_services.download_event_picture",
            return_value={
                "pictures": {
                    "poster": {
                        "width": 1000,
                        "height": 1000,
                        "image_base64": base64.b64encode(PNG).decode("ascii"),
                    }
                }
            },
        ):
            with self.assertRaises(DapierError) as raised:
                REAL_POSTER(self.event)
        self.assertEqual(raised.exception.code, "thumbnail_unavailable")

    def test_waiting_for_zoom_alerts_once_without_stopping_automatic_retries(self) -> None:
        self._enable()
        self._tick(self.start - timedelta(minutes=59))
        with patch("accounts.services.newsletter_sync_health.send_ops_alert") as alert:
            row = self._tick(self.start + timedelta(minutes=5))
            self.assertEqual(row.state, "prepared")
            self.assertEqual(row.last_error_code, "meeting_not_started")
            self._tick(self.start + timedelta(minutes=6))
            self.assertEqual(alert.call_count, 1)
            self.fake.meeting_started = True
            row = self._tick(self.start + timedelta(minutes=7))
        self.assertEqual(row.state, "starting")
        self.assertEqual(row.last_error_code, "")

    def test_zoom_manual_custom_launch_preserves_the_prepared_link(self) -> None:
        self._enable()
        self._tick(self.start - timedelta(minutes=59))
        self._tick(self.start - timedelta(minutes=10))
        self.fake.youtube_live = True
        self.fake.fail["start"] = DapierError("provider_error", "Zoom is already streaming.")
        row = self._tick(self.start + timedelta(minutes=1))
        self.assertEqual(row.state, "sent")
        self.assertEqual(row.last_error_code, "")
        self.assertEqual(self._location(), WATCH)
        self.assertEqual(self._batches(), 1)
        self.assertEqual(JobIntent.objects.filter(handler=STREAM_CALENDAR_HANDLER).count(), 1)

    def test_completed_youtube_broadcast_records_actual_start_without_sending_a_launch(
        self,
    ) -> None:
        self._enable()
        self._tick(self.start - timedelta(minutes=59))
        started = self.start + timedelta(minutes=2)

        def ended_broadcast(op, payload, **kwargs):
            if op == "check":
                return {"life_cycle_status": "complete", "actual_start_time": started.isoformat()}
            return self.fake(op, payload, **kwargs)

        with patch.object(dapier, "call", ended_broadcast):
            row = self._tick(self.start + timedelta(hours=2))
        self.assertEqual(row.state, "finished")
        self.assertEqual(row.live_at, started)
        self.assertEqual(self._batches(), 0)

    def test_thumbnail_failure_is_loud_retried_and_never_blocks_the_stream(self) -> None:
        self._enable()
        self.fake.fail["thumbnail"] = DapierError(
            "provider_error", "YouTube thumbnails.set returned HTTP 403."
        )
        with patch("accounts.services.newsletter_sync_health.send_ops_alert") as alert:
            row = self._tick(self.start - timedelta(minutes=59))
            self.assertEqual(row.state, "prepared")  # the stream itself still goes ahead
            self.assertIn("provider_error", row.thumbnail_error)
            self.assertFalse(serialize(row)["thumbnail"]["set"])
            self.assertEqual(alert.call_count, 1)
            self.assertIn("thumbnail", alert.call_args.args[0])
            # Not retried inside the back-off, retried after it, alerted at most hourly.
            self._tick(self.start - timedelta(minutes=58))
            self.assertEqual(len(self.fake.thumbnails), 1)
            row = self._tick(self.start - timedelta(minutes=55))
            self.assertEqual(len(self.fake.thumbnails), 2)
            self.assertEqual(alert.call_count, 1)
            del self.fake.fail["thumbnail"]
            row = self._tick(self.start - timedelta(minutes=50))
            self.assertEqual(row.thumbnail_error, "")
            self.assertTrue(serialize(row)["thumbnail"]["set"])

    def test_unrenderable_poster_is_a_failure_not_a_silent_default(self) -> None:
        self._enable()
        with (
            patch(
                "event_livestream.services._poster",
                side_effect=DapierError("thumbnail_unavailable", "no poster"),
            ),
            patch("accounts.services.newsletter_sync_health.send_ops_alert") as alert,
        ):
            row = self._tick(self.start - timedelta(minutes=59))
        self.assertEqual(self.fake.thumbnails, [])
        self.assertIn("thumbnail_unavailable", row.thumbnail_error)
        self.assertEqual(alert.call_count, 1)

    def test_changed_poster_is_uploaded_again_on_retry(self) -> None:
        self._enable()
        self._tick(self.start - timedelta(minutes=59))
        new = PNG + b"-v2"
        self.poster = (new, hashlib.sha256(new).hexdigest())
        retry_livestream({}, event_id=self.event.content_id)
        row = self._tick(self.start - timedelta(minutes=50))
        self.assertEqual(len(self.fake.thumbnails), 2)
        self.assertEqual(row.thumbnail_sha256, self.poster[1])

    def test_retry_puts_the_poster_on_an_already_sent_stream_at_once(self) -> None:
        row = self._enable()
        row.state = "sent"
        row.broadcast_id = "abcDeFG1234"
        row.save()
        self.assertEqual(self.fake.thumbnails, [])
        result = retry_livestream({}, event_id=self.event.content_id)
        self.assertEqual(len(self.fake.thumbnails), 1)
        self.assertTrue(result["livestream"]["thumbnail"]["set"])

    def test_reschedule_reprepares_with_the_same_ids(self) -> None:
        self._enable()
        self._tick(self.start - timedelta(minutes=30))
        new_start = self.start + timedelta(minutes=20)
        self.event.start_datetime = new_start
        self.event.end_datetime = new_start + timedelta(hours=1)
        self.event.save(update_fields=("start_datetime", "end_datetime"))
        row = self._tick(self.start - timedelta(minutes=29))
        self.assertEqual(self.fake.ops(), ["prepare", "prepare"])
        second = self.fake.calls[1][1]
        self.assertEqual(second["broadcast_id"], "abcDeFG1234")
        self.assertEqual(second["scheduled_start"], new_start.isoformat())
        self.assertEqual(row.prepared_for_start, new_start)

    def test_rescheduled_poster_refreshes_once_before_replacement_publish(self) -> None:
        self._enable()
        self._tick(self.start - timedelta(minutes=59))
        self.assertEqual(len(self.fake.thumbnails), 1)
        new_start = self.start + timedelta(minutes=20)
        self.event.start_datetime = new_start
        self.event.end_datetime = new_start + timedelta(hours=1)
        self.event.save(update_fields=("start_datetime", "end_datetime"))
        # The date in the artwork changed with the move: new poster bytes.
        new_png = PNG + b"-rescheduled"
        self.poster = (new_png, hashlib.sha256(new_png).hexdigest())
        seen: dict[str, Any] = {}
        original = FakeDapier.__call__

        def spy(fake, op, payload, **kwargs):
            if op == "thumbnail":
                seen["calendar_at_thumbnail"] = JobIntent.objects.filter(
                    handler=STREAM_CALENDAR_HANDLER
                ).count()
            return original(fake, op, payload, **kwargs)

        with patch.object(FakeDapier, "__call__", spy):
            row = self._tick(self.start - timedelta(minutes=29))
        # Same broadcast is reused, but the fresh date art went out once.
        self.assertEqual(self.fake.ops(), ["prepare", "prepare"])
        self.assertEqual(len(self.fake.thumbnails), 2)
        refresh = self.fake.thumbnails[1]
        self.assertEqual(refresh["broadcast_id"], "abcDeFG1234")
        self.assertEqual(base64.b64decode(refresh["image_b64"]), new_png)
        self.assertEqual(row.thumbnail_broadcast_id, "abcDeFG1234")
        self.assertEqual(row.thumbnail_sha256, self.poster[1])
        self.assertTrue(serialize(row)["thumbnail"]["set"])
        # The refresh ran before any replacement calendar/Join publishing tick.
        self.assertEqual(seen.get("calendar_at_thumbnail"), 1)
        # A further tick with the same poster does not upload again.
        row = self._tick(new_start - timedelta(minutes=28))
        self.assertEqual(len(self.fake.thumbnails), 2)

    def test_reschedule_with_unchanged_poster_avoids_duplicate_upload(self) -> None:
        self._enable()
        self._tick(self.start - timedelta(minutes=59))
        self.assertEqual(len(self.fake.thumbnails), 1)
        new_start = self.start + timedelta(minutes=20)
        self.event.start_datetime = new_start
        self.event.end_datetime = new_start + timedelta(hours=1)
        self.event.save(update_fields=("start_datetime", "end_datetime"))
        row = self._tick(self.start - timedelta(minutes=29))
        self.assertEqual(row.prepared_for_start, new_start)
        self.assertEqual(row.broadcast_id, "abcDeFG1234")
        # Same artwork: the reused broadcast keeps its single upload.
        self.assertEqual(len(self.fake.thumbnails), 1)
        self.assertEqual(row.thumbnail_sha256, self.poster[1])
        self.assertTrue(serialize(row)["thumbnail"]["set"])

    def test_manual_suspends_every_provider_call(self) -> None:
        self._enable()
        configure_livestream({"mode": "manual"}, event_id=self.event.content_id)
        row = self._tick(self.start + timedelta(minutes=1))
        self.assertEqual(row.state, "manual")
        self.assertEqual(self.fake.ops(), [])

    def test_off_deletes_unused_prepared_resources(self) -> None:
        self._enable()
        self._tick(self.start - timedelta(minutes=30))
        configure_livestream({"mode": "off"}, event_id=self.event.content_id)
        row = self._tick(self.start - timedelta(minutes=20))
        self.assertEqual(self.fake.ops(), ["prepare", "delete"])
        self.assertEqual(row.broadcast_id, "")
        self.assertEqual(row.state, "off")

    def test_missing_scopes_fails_and_retry_resumes_from_stored_ids(self) -> None:
        self._enable()
        self.fake.fail["prepare"] = DapierError("missing_scopes", "Grant the livestream scopes.")
        for minute in range(59, 40, -3):
            row = self._tick(self.start - timedelta(minutes=minute))
        self.assertEqual(row.state, "failed")
        self.assertFalse(row.provider_ready)
        self.assertEqual(row.last_error_code, "missing_scopes")
        del self.fake.fail["prepare"]
        retry_livestream(event_id=self.event.content_id)
        row = self._tick(self.start - timedelta(minutes=30))
        self.assertEqual(row.state, "prepared")
        self.assertEqual(row.last_error_code, "")

    def test_manual_launch_from_studio_stops_automation_without_second_email(self) -> None:
        from community_base.kernel.services import ServiceContext

        from events.admin_services import launch_event

        self._enable()
        self._tick(self.start - timedelta(minutes=30))
        self.event.refresh_from_db()
        launch_event(
            self.event.content_id,
            "https://www.youtube.com/watch?v=zzzzzzzzzzz",
            expected_sequence=self.event.ics_sequence,
            context=ServiceContext.from_current(actor_ref="staff:test"),
        )
        self.fake.meeting_started = self.fake.youtube_live = True
        row = self._tick(self.start + timedelta(minutes=1))
        self.assertEqual(row.state, "manual")
        self.assertEqual(row.last_error_code, "manual_launch_exists")
        self.assertEqual(JobIntent.objects.filter(handler=HANDLER).count(), 1)

    def _batches(self) -> int:
        return JobIntent.objects.filter(handler=HANDLER).count()

    def _location(self) -> str:
        self.event.refresh_from_db()
        return self.event.location

    def test_no_youtube_watch_url_publishes_and_sends_nothing(self) -> None:
        self._enable()
        before = self._location()
        original = FakeDapier.__call__

        def prepare_bad(fake, op, payload, **kw):
            result = original(fake, op, payload, **kw)
            if op == "prepare":
                result["watch_url"] = "https://example.com/not-youtube"
            return result

        with patch.object(FakeDapier, "__call__", prepare_bad):
            self._tick(self.start - timedelta(minutes=30))
            row = self._tick(self.start - timedelta(minutes=9))
        self.assertEqual(row.state, "prepared")
        self.assertEqual(row.published_ref, "")
        self.assertEqual(self._batches(), 0)
        self.assertEqual(self._location(), before)
        self.assertFalse(JobIntent.objects.filter(handler=STREAM_CALENDAR_HANDLER).exists())

    def test_obsolete_preparation_is_never_sent(self) -> None:
        self._enable()
        self._tick(self.start - timedelta(minutes=30))
        # Rescheduled; re-preparing for the new start fails, so the old link stays unsent.
        new_start = self.start + timedelta(minutes=5)
        self.event.start_datetime = new_start
        self.event.end_datetime = new_start + timedelta(hours=1)
        self.event.save(update_fields=("start_datetime", "end_datetime"))
        self.fake.fail["prepare"] = DapierError("dapier_error", "YouTube is down.")
        row = self._tick(new_start - timedelta(minutes=8))
        self.assertEqual(row.published_ref, "")
        self.assertEqual(self._batches(), 0)
        self.assertEqual(JobIntent.objects.filter(handler=STREAM_CALENDAR_HANDLER).count(), 1)

    def test_late_preparation_sends_once_the_link_exists(self) -> None:
        self._enable()
        self.fake.fail["prepare"] = DapierError("dapier_error", "YouTube is slow.")
        row = self._tick(self.start - timedelta(minutes=12))
        row = self._tick(self.start - timedelta(minutes=9))
        self.assertEqual(self._batches(), 0)
        del self.fake.fail["prepare"]
        with self.assertLogs("event_livestream.services", level="WARNING") as logs:
            row = self._tick(self.start - timedelta(minutes=3))
        self.assertIn("livestream_notice_queued_late", logs.output[0])
        self.assertEqual(logs.records[0].__dict__["delay_seconds"], 7 * 60)
        self.assertEqual(row.state, "prepared")
        self.assertEqual(self._batches(), 1)
        self.assertEqual(self._location(), WATCH)
        # Repeated and concurrent-looking ticks never queue it again.
        self._tick(self.start - timedelta(minutes=2))
        self._tick(self.start - timedelta(minutes=2))
        self.assertEqual(self._batches(), 1)

    def test_failed_notice_is_soft_and_the_live_path_still_sends_once(self) -> None:
        from events.admin_services import EventAdminError

        self._enable()
        self._tick(self.start - timedelta(minutes=30))
        with patch(
            "events.admin_services.launch_event",
            side_effect=EventAdminError("Open the on-site Q&A before emailing attendees."),
        ):
            row = self._tick(self.start - timedelta(minutes=10))
        self.assertEqual(row.state, "prepared")
        self.assertEqual(row.last_error_code, "notice_failed")
        self.assertEqual(row.attempts, 0)
        self.assertEqual(self._batches(), 0)
        # The notice never went out: the host-gated start and go-live send still run.
        self.fake.meeting_started = self.fake.youtube_live = True
        with patch(
            "events.admin_services.launch_event",
            side_effect=EventAdminError("Open the on-site Q&A before emailing attendees."),
        ):
            row = self._tick(self.start + timedelta(minutes=1))
        self.assertEqual(row.state, "live")
        row = self._tick(self.start + timedelta(minutes=2))
        self.assertEqual(row.state, "sent")
        self.assertEqual(self._batches(), 1)
        self.assertEqual(self._location(), WATCH)

    def test_studio_launch_before_t10_is_not_replaced(self) -> None:
        from community_base.kernel.services import ServiceContext

        from events.admin_services import launch_event

        self._enable()
        self._tick(self.start - timedelta(minutes=30))
        self.event.refresh_from_db()
        other = "https://www.youtube.com/watch?v=zzzzzzzzzzz"
        launch_event(
            self.event.content_id,
            other,
            expected_sequence=self.event.ics_sequence,
            context=ServiceContext.from_current(actor_ref="staff:test"),
        )
        row = self._tick(self.start - timedelta(minutes=10))
        self.assertEqual(row.state, "prepared")
        self.assertEqual(self._batches(), 1)
        self.assertEqual(self._location(), other)

    def test_studio_replacement_after_notice_emails_an_update_and_automation_stops(self) -> None:
        from community_base.kernel.services import ServiceContext

        from events.admin_services import launch_event

        self._enable()
        self._tick(self.start - timedelta(minutes=30))
        self._tick(self.start - timedelta(minutes=10))
        self.assertEqual(self._batches(), 1)
        context = ServiceContext.from_current(actor_ref="staff:test")
        self.event.refresh_from_db()
        # Saving the same link again in Studio dedupes; a different real link is an update.
        launch_event(
            self.event.content_id, WATCH, expected_sequence=self.event.ics_sequence, context=context
        )
        self.assertEqual(self._batches(), 1)
        other = "https://www.youtube.com/watch?v=zzzzzzzzzzz"
        launch_event(
            self.event.content_id, other, expected_sequence=self.event.ics_sequence, context=context
        )
        self.assertEqual(self._batches(), 2)
        self._tick(self.start - timedelta(minutes=5))
        self.fake.meeting_started = self.fake.youtube_live = True
        row = self._tick(self.start + timedelta(minutes=1))
        self.assertEqual(row.state, "manual")
        self.assertEqual(self._batches(), 2)
        self.assertEqual(self._location(), other)
        self.assertEqual(JobIntent.objects.filter(handler=STREAM_CALENDAR_HANDLER).count(), 2)

    def test_new_prepared_link_after_notice_sends_an_update(self) -> None:
        self._enable()
        self._tick(self.start - timedelta(minutes=30))
        self._tick(self.start - timedelta(minutes=10))
        EventLivestream.objects.filter(event=self.event).update(
            prepared_for_start=None, broadcast_id=""
        )
        newer = "https://www.youtube.com/watch?v=newBroadc12"
        original = FakeDapier.__call__

        def prepare_new(fake, op, payload, **kw):
            result = original(fake, op, payload, **kw)
            if op == "prepare":
                result["watch_url"] = newer
            return result

        with patch.object(FakeDapier, "__call__", prepare_new):
            row = self._tick(self.start - timedelta(minutes=8))
            row = self._tick(self.start - timedelta(minutes=7))
        self.assertEqual(row.state, "prepared")
        self.assertEqual(self._batches(), 2)
        self.assertEqual(self._location(), newer)

    def test_existing_prepared_row_without_receipt_gets_its_notice(self) -> None:
        self._enable()
        self._tick(self.start - timedelta(minutes=30))
        EventLivestream.objects.filter(event=self.event).update(published_ref="")
        row = self._tick(self.start - timedelta(minutes=10))
        self.assertEqual(self._batches(), 1)
        self.assertTrue(row.published_ref)

    def test_resume_automatic_after_manual_still_starts(self) -> None:
        self._enable()
        self._tick(self.start - timedelta(minutes=30))
        configure_livestream({"mode": "manual"}, event_id=self.event.content_id)
        configure_livestream({"mode": "auto"}, event_id=self.event.content_id)
        self.fake.meeting_started = True
        row = self._tick(self.start + timedelta(minutes=1))
        self.assertEqual(row.state, "starting")
        self.assertEqual(self.fake.ops().count("prepare"), 1)

    def test_unconfigured_dapier_reports_not_configured(self) -> None:
        self._enable()
        with (
            override_settings(EVENT_LIVESTREAM_DAPIER_TOKEN=""),
            patch.object(dapier, "call", REAL_CALL),
        ):
            row = self._tick(self.start - timedelta(minutes=30))
        self.assertEqual(row.state, "failed")
        self.assertEqual(row.last_error_code, "not_configured")


class LivestreamApiTests(TestCase):
    def setUp(self) -> None:
        synchronize_studio_roles()
        self.operator = User.objects.create_user(
            username="ls-op", email="ls-op@example.invalid", password="pw", is_staff=True
        )
        set_single_studio_role(self.operator, "event_operator")
        group = self.operator.groups.first()
        assert group is not None
        self.permissions = list(group.permissions.all())
        self.client = Client()
        self.event = make_event("Synthetic livestream API event")
        self.url = f"/api/v1/admin/events/{self.event.content_id}/livestream"

    def _headers(self, scopes: list[str]) -> dict[str, str]:
        principal = create_principal(
            kind=APIPrincipal.Kind.SERVICE,
            name="Synthetic",
            identity_snapshot=f"synthetic-{uuid.uuid4().hex[:8]}",
            user=None,
            created_by=self.operator,
            permissions=self.permissions,
        )
        generated = generate_token()
        APICredential.objects.create(
            principal=principal,
            name="t",
            prefix=generated.prefix,
            digest_algorithm=DIGEST_ALGORITHM,
            digest_version=DIGEST_VERSION,
            secret_digest=encode_secret(generated.secret),
            scopes=scopes,
            expires_at=timezone.now() + DEFAULT_CREDENTIAL_LIFETIME,
            created_by=self.operator,
        )
        return {"Authorization": f"Bearer {generated.raw}"}

    def test_scoped_token_reads_and_writes_the_opt_in(self) -> None:
        headers = self._headers(
            ["events.livestream.read", "events.livestream.write", "events.livestream.retry"]
        )
        response = self.client.get(self.url, headers=headers)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["livestream"]["state"], "off")

        response = self.client.put(
            self.url,
            data=json.dumps(
                {
                    "mode": "auto",
                    "zoom_meeting_id": "812 3456 7890",
                    "source_ref": "dataops:card:4bb6c8d2",
                    "privacy": "unlisted",
                }
            ),
            content_type="application/json",
            headers=headers,
        )
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()["livestream"]
        self.assertEqual(
            (body["mode"], body["state"], body["zoom_meeting_id"]),
            ("auto", "waiting", ZOOM),
        )
        self.assertNotIn("stream_key", json.dumps(body))

        response = self.client.post(
            self.url + "/retry", content_type="application/json", headers=headers
        )
        self.assertEqual(response.status_code, 200, response.content)

    def test_bearer_put_and_retry_pass_csrf_enforcement(self) -> None:
        # The production stack enforces CSRF; a Bearer client never has a cookie token.
        client = Client(enforce_csrf_checks=True)
        headers = self._headers(["events.livestream.write", "events.livestream.retry"])
        response = client.put(
            self.url,
            data=json.dumps({"mode": "manual"}),
            content_type="application/json",
            headers=headers,
        )
        self.assertEqual(response.status_code, 200, response.content)
        response = client.post(
            self.url + "/retry", content_type="application/json", headers=headers
        )
        self.assertNotEqual(response.status_code, 403, response.content)

    def test_other_scopes_and_anonymous_are_refused(self) -> None:
        self.assertIn(self.client.get(self.url).status_code, {401, 403})
        headers = self._headers(["events.manage.list"])
        self.assertEqual(self.client.get(self.url, headers=headers).status_code, 403)
        read_only = self._headers(["events.livestream.read"])
        response = self.client.put(
            self.url,
            data=json.dumps({"mode": "manual"}),
            content_type="application/json",
            headers=read_only,
        )
        self.assertEqual(response.status_code, 403)

    def test_invalid_zoom_id_is_a_validation_error(self) -> None:
        headers = self._headers(["events.livestream.write"])
        response = self.client.put(
            self.url,
            data=json.dumps({"mode": "auto", "zoom_meeting_id": "abc"}),
            content_type="application/json",
            headers=headers,
        )
        self.assertEqual(response.status_code, 400)


class LivestreamStudioPanelTests(TestCase):
    def setUp(self) -> None:
        self.event = make_event("Synthetic livestream Studio event")
        self.staff = make_studio_user(username="ls-studio", roles=("site_admin",))
        self.client.force_login(self.staff)
        self.detail = reverse("studio:event-identity-detail", args=[self.event.content_id])

    def test_no_panel_without_an_opt_in(self) -> None:
        response = self.client.get(self.detail)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Automatic livestream")
        self.assertContains(response, "Save and email attendees")

    def test_panel_shows_status_and_switches_to_manual(self) -> None:
        configure_livestream(
            {"mode": "auto", "zoom_meeting_id": ZOOM}, event_id=self.event.content_id
        )
        response = self.client.get(self.detail)
        self.assertContains(response, "Automatic livestream")
        self.assertContains(response, ZOOM)
        self.assertContains(response, "Switch to manual")
        self.assertContains(response, "Save and email attendees")

        response = self.client.post(
            reverse("studio:event-livestream", args=[self.event.content_id]), {"mode": "manual"}
        )
        self.assertEqual(response.status_code, 302)
        row = EventLivestream.objects.get(event=self.event)
        self.assertEqual((row.mode, row.state), ("manual", "manual"))
        response = self.client.get(self.detail)
        self.assertContains(response, "Resume automatic")

    def test_failed_row_offers_retry(self) -> None:
        configure_livestream(
            {"mode": "auto", "zoom_meeting_id": ZOOM}, event_id=self.event.content_id
        )
        EventLivestream.objects.filter(event=self.event).update(
            state="failed", last_error_code="missing_scopes", last_error_message="Grant scopes."
        )
        response = self.client.get(self.detail)
        self.assertContains(response, "Grant scopes.")
        response = self.client.post(
            reverse("studio:event-livestream-retry", args=[self.event.content_id])
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(EventLivestream.objects.get(event=self.event).state, "waiting")


class LivestreamPanelWordingTests(TestCase):
    def setUp(self) -> None:
        self.event = make_event("Synthetic livestream wording event")
        self.client.force_login(make_studio_user(username="ls-wording", roles=("site_admin",)))
        self.detail = reverse("studio:event-identity-detail", args=[self.event.content_id])

    def _state(self, **fields: Any) -> None:
        configure_livestream(
            {"mode": "auto", "zoom_meeting_id": ZOOM}, event_id=self.event.content_id
        )
        EventLivestream.objects.filter(event=self.event).update(**fields)

    def test_failed_state_does_not_promise_a_prepare_time(self) -> None:
        self._state(
            state="failed", last_error_code="missing_scopes", last_error_message="Reconnect"
        )
        response = self.client.get(self.detail)
        self.assertContains(response, "could not prepare YouTube")
        self.assertNotContains(response, "YouTube will be prepared at")
        self.assertContains(response, "Retry")

    def test_waiting_state_reads_as_scheduled(self) -> None:
        self._state(state="waiting")
        response = self.client.get(self.detail)
        self.assertContains(response, "Scheduled")
        self.assertNotContains(response, "Waiting for prepare time")

    def test_sent_state_warns_that_saving_another_link_emails_again(self) -> None:
        self._state(state="sent")
        response = self.client.get(self.detail)
        self.assertContains(response, "Went live, attendees emailed")
        self.assertContains(response, "would email them again")

    def test_prepared_state_promises_the_link_ten_minutes_before(self) -> None:
        self._state(state="prepared", watch_url=WATCH)
        response = self.client.get(self.detail)
        self.assertContains(response, "Prepared")
        self.assertContains(response, "10 minutes before the start")

    def test_emailed_link_reads_as_link_emailed_until_live(self) -> None:
        from events.series_mail import _member_key

        self._state(state="prepared", watch_url=WATCH, published_ref=_member_key(WATCH))
        response = self.client.get(self.detail)
        self.assertContains(response, "Link emailed")
        self.assertContains(response, "Attendees were emailed the stream link")
        EventLivestream.objects.filter(event=self.event).update(state="live")
        response = self.client.get(self.detail)
        self.assertContains(response, "Attendees already have the link")
        self.assertNotContains(response, "Emailing attendees now")

    def test_manual_state_hides_the_provider_facts(self) -> None:
        self._state(mode="manual", state="manual")
        response = self.client.get(self.detail)
        self.assertNotContains(response, "Not prepared yet")

    def test_provider_error_text_loses_urls_and_token_like_strings(self) -> None:
        text = _safe_error_text("bad https://x.example/a?key=abc and " + "A" * 40 + " end")
        self.assertNotIn("https://", text)
        self.assertNotIn("A" * 32, text)
        self.assertIn("[redacted]", text)
