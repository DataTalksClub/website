"""An event with no location of its own streams on the DataTalks.Club YouTube channel."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from community_base.events.models import Event
from django.test import TestCase, override_settings
from django.utils import timezone

from events.admin_services import create_event, create_speaker
from events.identity import create_event_identity
from test_support.event_pictures import TEST_EVENT_PICTURE, TEST_PICTURE_PAYLOAD

CHANNEL = "https://www.youtube.com/@DataTalksClub/"


def _payload(**overrides: object) -> dict[str, object]:
    start = (timezone.now() + timedelta(days=7)).replace(microsecond=0)
    payload: dict[str, object] = {
        "title": "Default Stream Webinar",
        "type": "webinar",
        "speakers": ["alexeygrigorev"],
        "start_datetime": start.isoformat(),
        "publish": False,
        "description": "What the webinar is about.",
        "picture": TEST_PICTURE_PAYLOAD,
    }
    payload.update(overrides)
    return payload


@override_settings(EVENT_DEFAULT_STREAM_URL=CHANNEL)
class CreateDefaultsTests(TestCase):
    def setUp(self) -> None:
        create_speaker({"short": "alexeygrigorev", "name": "Alexey Grigorev"})

    def test_an_event_created_without_a_location_streams_on_the_channel(self) -> None:
        event = create_event(_payload())["event"]

        self.assertEqual(event["location"], CHANNEL)
        self.assertEqual(event["platform"], "custom")

    def test_an_explicit_location_wins(self) -> None:
        video = "https://www.youtube.com/watch?v=abc123"
        event = create_event(_payload(location=video))["event"]

        self.assertEqual(event["location"], video)

    def test_an_explicit_platform_wins(self) -> None:
        event = create_event(_payload(platform="zoom"))["event"]

        self.assertEqual(event["platform"], "zoom")
        self.assertEqual(event["location"], CHANNEL)

    def test_an_in_person_event_gets_no_stream(self) -> None:
        event = create_event(_payload(platform="in_person"))["event"]

        self.assertEqual(event["location"], "")

    @override_settings(EVENT_DEFAULT_STREAM_URL="")
    def test_an_empty_setting_means_no_default(self) -> None:
        event = create_event(_payload())["event"]

        self.assertEqual(event["location"], "")

    def test_every_new_event_defaults_to_the_custom_platform(self) -> None:
        event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            title="Identity Path",
            event_type="webinar",
            speakers=[("janedoe", "Jane Doe")],
            description="What the session is about.",
            starts_at=datetime(2030, 1, 7, 16, tzinfo=UTC),
        )

        self.assertEqual(event.platform, "custom")


@override_settings(EVENT_DEFAULT_STREAM_URL=CHANNEL)
class EventPageLocationTests(TestCase):
    def setUp(self) -> None:
        self.event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            title="A Streamed Session",
            event_type="webinar",
            speakers=[("janedoe", "Jane Doe")],
            description="What the session is about.",
            starts_at=datetime(2030, 1, 7, 16, tzinfo=UTC),
        )
        self.path = f"/events/{self.event.public_id}/{self.event.slug}"

    def _page(self) -> str:
        return self.client.get(self.path).content.decode()

    def _register_and_login(self) -> None:
        from community_base.events.models import EventRegistration
        from django.contrib.auth import get_user_model

        member = get_user_model().objects.create_user(
            username="attendee", email="attendee@example.invalid", password="pw"
        )
        EventRegistration.objects.create(
            event=self.event,
            user=member,
            original_email=member.email,
            normalized_email=member.email,
            status=EventRegistration.Status.CONFIRMED,
        )
        self.client.force_login(member)

    def test_unregistered_visitor_does_not_see_stream_link_on_upcoming_event(self) -> None:
        self.assertEqual(self.event.location, "")

        body = self._page()

        self.assertNotIn('data-testid="event-location"', body)
        self.assertNotIn("Live on YouTube", body)
        self.assertNotIn(f'href="/events/{self.event.public_id}/join/online"', body)

    def test_an_empty_location_shows_the_channel_to_registered_attendees(self) -> None:
        self.assertEqual(self.event.location, "")
        self._register_and_login()

        body = self._page()

        self.assertIn('data-testid="event-location"', body)
        join = f"/events/{self.event.public_id}/join/online"
        self.assertIn(f'href="{join}"', body)
        self.assertEqual(self.client.get(join)["Location"], CHANNEL)
        self.assertIn("youtube.com/@DataTalksClub", body)
        self.assertIn("Live on YouTube", body)
        self.assertNotIn("Online on Zoom", body)

    def test_the_structured_data_names_the_stream(self) -> None:
        body = self._page()

        start = body.index('<script type="application/ld+json">') + len(
            '<script type="application/ld+json">'
        )
        data = json.loads(body[start : body.index("</script>", start)])
        graph = data.get("@graph", [data])
        event = next(item for item in graph if item.get("@type") == "Event")
        self.assertEqual(event["location"], {"@type": "VirtualLocation", "url": CHANNEL})

    def test_an_explicit_video_url_wins(self) -> None:
        video = "https://www.youtube.com/watch?v=abc123"
        Event.objects.filter(pk=self.event.pk).update(location=video)
        self._register_and_login()

        body = self._page()

        join = f"/events/{self.event.public_id}/join/online"
        self.assertIn(f'href="{join}"', body)
        self.assertEqual(self.client.get(join)["Location"], video)
        self.assertNotIn(f'href="{CHANNEL}"', body)

    def test_a_venue_is_shown_as_text(self) -> None:
        Event.objects.filter(pk=self.event.pk).update(platform="in_person", location="Berlin")

        body = self._page()

        self.assertIn('data-testid="event-location"', body)
        self.assertIn("<strong>Berlin</strong>", body)
        self.assertNotIn(f'href="{CHANNEL}"', body)

    def test_a_zoom_event_keeps_its_zoom_row(self) -> None:
        Event.objects.filter(pk=self.event.pk).update(
            platform="zoom", zoom_join_url="https://example.invalid/zoom/j/1"
        )

        body = self._page()

        self.assertIn("<strong>Online on Zoom</strong>", body)
        self.assertNotIn(f'href="{CHANNEL}"', body)
        self.assertNotIn("example.invalid/zoom", body)
