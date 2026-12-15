"""Durable DTC default + Academy playlist placement (synthetic data only)."""

from __future__ import annotations

import hashlib
from datetime import timedelta
from typing import Any
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from event_livestream import dapier
from event_livestream import services as livestream_services
from event_livestream.dapier import DapierError
from event_livestream.models import EventLivestream
from event_livestream.services import (
    configure_livestream,
    is_eligible_for_auto_default,
    maybe_enable_auto_default,
    reconcile_due,
    zoom_meeting_id_from_join_url,
)
from events.tests.cohort_fixtures import make_event

ZOOM = "81234567890"
WATCH = "https://www.youtube.com/watch?v=abcDeFG1234"
STUDIO = "https://studio.youtube.com/video/abcDeFG1234/livestreaming"
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic-default"
SETTINGS = {
    "EVENT_LIVESTREAM_DAPIER_URL": "https://dapier.example.invalid",
    "EVENT_LIVESTREAM_DAPIER_TOKEN": "x" * 40,
    "EVENT_LIVESTREAM_AUTO_DEFAULT_ENABLED": True,
    "EVENT_LIVESTREAM_ACADEMY_PLAYLIST_ID": "PLNKHbOi5Bd1c",
    "EVENT_LIVESTREAM_ACADEMY_PLAYLIST_ENABLED": True,
}


class FakeDapier:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.meeting_started = False
        self.youtube_live = False
        self.fail: dict[str, DapierError] = {}
        self.playlists: list[dict[str, Any]] = []
        self.thumbnails: list[dict[str, Any]] = []

    def __call__(self, op: str, payload: dict[str, Any], **_: Any) -> dict[str, Any]:
        if op == "thumbnail":
            self.thumbnails.append(payload)
            if "thumbnail" in self.fail:
                raise self.fail["thumbnail"]
            return {"thumbnail_set": True}
        if op == "playlist":
            self.calls.append((op, payload))
            self.playlists.append(payload)
            if "playlist" in self.fail:
                raise self.fail["playlist"]
            return {"playlist_added": True}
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
                raise DapierError("meeting_not_started", "not started")
            return {"status": "started"}
        if op == "check":
            return {"life_cycle_status": "live" if self.youtube_live else "ready"}
        return {}


@override_settings(**SETTINGS)
class ZoomInviteExtractionTests(TestCase):
    def test_extracts_meeting_from_private_join_url(self) -> None:
        self.assertEqual(
            zoom_meeting_id_from_join_url("https://zoom.us/j/81234567890?pwd=secret"),
            "81234567890",
        )
        self.assertEqual(zoom_meeting_id_from_join_url(""), "")
        self.assertEqual(zoom_meeting_id_from_join_url("https://example.invalid/no-id"), "")


@override_settings(**SETTINGS)
class AutoDefaultEligibilityTests(TestCase):
    def _zoom_event(self, title: str, *, days: int = 2):
        return make_event(title, days=days, fields={"platform": "zoom"})

    def test_zoom_future_event_without_row_is_eligible(self) -> None:
        event = self._zoom_event("Synthetic durable default eligible", days=2)
        eligible, reason = is_eligible_for_auto_default(event)
        self.assertTrue(eligible, reason)

    def test_in_person_and_custom_are_outside_default(self) -> None:
        event = make_event("Synthetic in-person outside", days=2)
        event.platform = "in_person"
        event.save(update_fields=("platform",))
        eligible, _ = is_eligible_for_auto_default(event)
        self.assertFalse(eligible)
        event.platform = "custom"
        event.save(update_fields=("platform",))
        eligible, _ = is_eligible_for_auto_default(event)
        self.assertFalse(eligible)

    def test_past_event_and_test_title_are_outside_default(self) -> None:
        past = self._zoom_event("Synthetic past outside", days=-2)
        eligible, _ = is_eligible_for_auto_default(past)
        self.assertFalse(eligible)
        testy = self._zoom_event("Synthetic TEST rehearsal check", days=2)
        eligible, reason = is_eligible_for_auto_default(testy)
        self.assertFalse(eligible)
        self.assertEqual(reason, "test-event")

    def test_existing_row_preserves_manual_opt_out(self) -> None:
        event = self._zoom_event("Synthetic manual preserved", days=2)
        configure_livestream({"mode": "manual"}, event_id=event.content_id)
        eligible, reason = is_eligible_for_auto_default(event)
        self.assertFalse(eligible)
        self.assertEqual(reason, "livestream-row-exists")

    def test_disabled_flag_skips_everything(self) -> None:
        event = self._zoom_event("Synthetic flag off skips", days=2)
        with override_settings(EVENT_LIVESTREAM_AUTO_DEFAULT_ENABLED=False):
            self.assertFalse(maybe_enable_auto_default(event))
        self.assertFalse(EventLivestream.objects.filter(event=event).exists())

    def test_enable_reuses_private_card_invite(self) -> None:
        event = self._zoom_event("Synthetic card invite reuse", days=2)
        event.zoom_join_url = "https://zoom.us/j/81234567890?pwd=private"
        event.save(update_fields=("zoom_join_url",))
        self.assertTrue(maybe_enable_auto_default(event))
        row = EventLivestream.objects.get(event=event)
        self.assertEqual((row.mode, row.state), ("auto", "waiting"))
        self.assertEqual(row.zoom_meeting_id, ZOOM)
        self.assertEqual(row.source_ref, "auto-default:publish")
        self.assertEqual(row.privacy, "public")

    def test_enable_without_invite_falls_back_to_created_meeting(self) -> None:
        event = self._zoom_event("Synthetic fallback created", days=2)
        event.zoom_join_url = ""
        event.save(update_fields=("zoom_join_url",))
        self.assertTrue(maybe_enable_auto_default(event))
        row = EventLivestream.objects.get(event=event)
        self.assertEqual(row.zoom_meeting_id, "")


@override_settings(**SETTINGS)
class AcademyPlaylistTests(TestCase):
    def setUp(self) -> None:
        self.event = make_event("Synthetic academy broadcast", days=1)
        self.start = self.event.start_datetime
        self.fake = FakeDapier()
        patcher = patch.object(dapier, "call", self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        poster = (PNG, hashlib.sha256(PNG).hexdigest())
        poster_patcher = patch(
            "event_livestream.services._poster", side_effect=lambda event: poster
        )
        poster_patcher.start()
        self.addCleanup(poster_patcher.stop)
        self._academy_patcher = patch.object(
            livestream_services,
            "is_academy_event",
            side_effect=lambda event: event.pk == self.event.pk,
        )
        self._academy_patcher.start()
        self.addCleanup(self._academy_patcher.stop)

    def _enable(self, **extra: Any) -> EventLivestream:
        configure_livestream(
            {"mode": "auto", "zoom_meeting_id": ZOOM, "source_ref": "dataops:card:abc", **extra},
            event_id=self.event.content_id,
        )
        return EventLivestream.objects.get(event=self.event)

    def _tick(self, at) -> EventLivestream:
        reconcile_due(at)
        return EventLivestream.objects.get(event=self.event)

    def test_prepared_public_academy_broadcast_is_filed_once(self) -> None:
        self._enable()
        row = self._tick(self.start - timedelta(minutes=59))
        self.assertEqual(row.state, "prepared")
        playlists = [c for c in self.fake.calls if c[0] == "playlist"]
        self.assertEqual(len(playlists), 1)
        self.assertEqual(playlists[0][1]["playlist_id"], "PLNKHbOi5Bd1c")
        self.assertEqual(playlists[0][1]["broadcast_id"], "abcDeFG1234")
        row = EventLivestream.objects.get(event=self.event)
        self.assertEqual(row.academy_playlist_broadcast_id, "abcDeFG1234")
        # Second tick does not duplicate.
        self._tick(self.start - timedelta(minutes=30))
        self.assertEqual(len([c for c in self.fake.calls if c[0] == "playlist"]), 1)

    def test_unlisted_and_non_academy_are_never_filed(self) -> None:
        self._enable(privacy="unlisted")
        self._tick(self.start - timedelta(minutes=59))
        self.assertEqual([c for c in self.fake.calls if c[0] == "playlist"], [])
        other = make_event("Synthetic ordinary podcast", days=1)
        with patch.object(livestream_services, "is_academy_event", return_value=False):
            configure_livestream(
                {"mode": "auto", "zoom_meeting_id": ZOOM},
                event_id=other.content_id,
            )
            reconcile_due(other.start_datetime - timedelta(minutes=59))
        self.assertEqual([c for c in self.fake.calls if c[0] == "playlist"], [])

    def test_playlist_failure_is_independent_and_retried(self) -> None:
        self._enable()
        self.fake.fail["playlist"] = DapierError("provider_error", "YouTube is down.")
        with patch("accounts.services.newsletter_sync_health.send_ops_alert"):
            row = self._tick(self.start - timedelta(minutes=59))
        # Stream itself still prepared; playlist error stays on its own fields.
        self.assertEqual(row.state, "prepared")
        self.assertIn("provider_error", row.academy_playlist_error)
        self.assertEqual(row.last_error_code, "")
        # Retry back-off: immediate tick does not recall, later tick does.
        calls = len([c for c in self.fake.calls if c[0] == "playlist"])
        self._tick(self.start - timedelta(minutes=58))
        self.assertEqual(len([c for c in self.fake.calls if c[0] == "playlist"]), calls)
        del self.fake.fail["playlist"]
        with patch("accounts.services.newsletter_sync_health.send_ops_alert"):
            row = self._tick(self.start - timedelta(minutes=50))
        self.assertEqual(row.academy_playlist_error, "")
        self.assertEqual(row.academy_playlist_broadcast_id, "abcDeFG1234")

    def test_disabled_playlist_skips_everything(self) -> None:
        self._enable()
        with override_settings(EVENT_LIVESTREAM_ACADEMY_PLAYLIST_ENABLED=False):
            row = self._tick(self.start - timedelta(minutes=59))
        self.assertEqual([c for c in self.fake.calls if c[0] == "playlist"], [])
        self.assertEqual(row.academy_playlist_broadcast_id, "")

    def test_canonical_academy_indicator_is_reused(self) -> None:
        # The service helper must delegate to the canonical sender indicator,
        # never re-implement Academy detection.
        from event_livestream import services as real_services
        from event_registrants import sender as sender_module

        self._academy_patcher.stop()
        try:
            with patch.object(sender_module, "is_academy_session_event", return_value=True) as mark:
                self.assertTrue(real_services.is_academy_event(self.event))
                mark.assert_called_once()
            self.assertIsInstance(real_services.is_academy_event(self.event), bool)
        finally:
            self._academy_patcher.start()


@override_settings(**SETTINGS)
class PublishHookTests(TestCase):
    def test_create_published_event_auto_opts_when_eligible(self) -> None:
        from events.admin_services import create_event, create_speaker

        create_speaker({"short": "synthetic-hook-speaker", "name": "Synthetic Hook"})
        from test_support.event_pictures import TEST_PICTURE_PAYLOAD

        starts = timezone.now() + timedelta(days=3)
        result = create_event(
            {
                "title": "Synthetic hook eligible",
                "type": "webinar",
                "speakers": ["synthetic-hook-speaker"],
                "start_datetime": starts.isoformat(),
                "publish": True,
                "description": "What the webinar is about.",
                "picture": TEST_PICTURE_PAYLOAD,
                "platform": "zoom",
                "zoom_join_url": "https://zoom.us/j/81234567890?pwd=private",
            }
        )
        event_id = result["event"]["id"]
        row = EventLivestream.objects.filter(event__content_id=event_id).first()
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual((row.mode, row.state), ("auto", "waiting"))
        self.assertEqual(row.zoom_meeting_id, ZOOM)

    def test_in_person_create_never_auto_opts(self) -> None:
        from events.admin_services import create_event, create_speaker

        create_speaker({"short": "synthetic-ip-speaker", "name": "Synthetic IP"})
        from test_support.event_pictures import TEST_PICTURE_PAYLOAD

        starts = timezone.now() + timedelta(days=3)
        result = create_event(
            {
                "title": "Synthetic in-person hook",
                "type": "meetup",
                "speakers": ["synthetic-ip-speaker"],
                "start_datetime": starts.isoformat(),
                "publish": True,
                "description": "An in-person meetup.",
                "picture": TEST_PICTURE_PAYLOAD,
                "platform": "in_person",
                "location": "Berlin venue",
            }
        )
        event_id = result["event"]["id"]
        self.assertFalse(EventLivestream.objects.filter(event__content_id=event_id).exists())


class LivestreamSettingsTests(SimpleTestCase):
    def test_livestream_default_follows_configured_dapier_and_honors_explicit_override(self):
        from website.settings.announcements import livestream_configuration

        config = {
            "EVENT_LIVESTREAM_DAPIER_URL": "https://dapier.example.org",
            "EVENT_LIVESTREAM_DAPIER_TOKEN": "synthetic-token-for-tests-only",
        }
        assert livestream_configuration({})[5] is False
        assert livestream_configuration(config)[5] is True
        assert (
            livestream_configuration({**config, "EVENT_LIVESTREAM_AUTO_DEFAULT_ENABLED": "0"})[5]
            is False
        )
