"""The ICS calendar invite a confirmed event seat carries (AISL parity)."""

from __future__ import annotations

from datetime import timedelta

from community_base.events.models import Event
from django.test import TestCase
from django.utils import timezone
from icalendar import Calendar as ICalCalendar

from events import calendar_invite
from events.identity import create_event_identity
from test_support.event_pictures import TEST_EVENT_PICTURE

ORGANIZER = "alexey@datatalks.club"


class CalendarInviteTests(TestCase):
    def setUp(self) -> None:
        self.starts_at = (timezone.now() + timedelta(days=3)).replace(microsecond=0)
        self.event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            title="A Zoom session",
            event_type="webinar",
            speakers=[("janedoe", "Jane Doe")],
            description="What the session is about.",
            starts_at=self.starts_at,
        )
        Event.objects.filter(pk=self.event.pk).update(
            platform="zoom",
            zoom_join_url="https://example.invalid/zoom/j/123?pwd=synthetic",
        )
        self.event.refresh_from_db()

    def vevent(self, **kwargs):
        return ICalCalendar.from_ical(calendar_invite.generate_ics(self.event, **kwargs)).walk(
            "VEVENT"
        )[0]

    def test_invite_is_a_stable_request_for_the_registered_address(self) -> None:
        content = calendar_invite.generate_ics(self.event, attendee_email="member@example.invalid")
        self.assertIsInstance(content, bytes)
        cal = ICalCalendar.from_ical(content)
        self.assertEqual(str(cal.get("method")), "REQUEST")
        vevent = cal.walk("VEVENT")[0]
        self.assertEqual(str(vevent.get("uid")), f"event-{self.event.public_id}@datatalks.club")
        self.assertEqual(vevent.decoded("dtstart"), self.starts_at)
        self.assertEqual(int(vevent.get("sequence")), 0)
        self.assertIn("member@example.invalid", str(vevent.get("attendee")))
        self.assertIn(ORGANIZER, str(vevent.get("organizer")))
        join_url = f"https://datatalks.club/events/{self.event.public_id}/join/online"
        self.assertIn(join_url, str(vevent.get("url")))
        self.assertIn(join_url, str(vevent.get("location")))
        # A second render keeps the UID: the resend updates the entry.
        self.assertEqual(
            str(self.vevent(attendee_email="member@example.invalid").get("uid")),
            str(vevent.get("uid")),
        )

    def test_sequence_follows_event_reschedules(self) -> None:
        Event.objects.filter(pk=self.event.pk).update(ics_sequence=4)
        self.event.refresh_from_db()
        self.assertEqual(int(self.vevent().get("sequence")), 4)

    def test_cancel_marks_the_event_cancelled(self) -> None:
        vevent = self.vevent(method="CANCEL", attendee_email="member@example.invalid")
        invite = ICalCalendar.from_ical(
            calendar_invite.generate_ics(
                self.event, method="CANCEL", attendee_email="member@example.invalid"
            )
        )
        self.assertEqual(str(invite.get("method")), "CANCEL")
        self.assertEqual(str(vevent.get("status")), "CANCELLED")

    def test_non_zoom_event_points_at_its_page(self) -> None:
        Event.objects.filter(pk=self.event.pk).update(
            platform="custom", zoom_join_url="", location=""
        )
        self.event.refresh_from_db()
        vevent = self.vevent(attendee_email="member@example.invalid")
        page = f"https://datatalks.club/events/{self.event.public_id}/{self.event.slug}"
        self.assertIn(page, str(vevent.get("url")))

    def test_organizer_rejects_multivalued_and_controlled_senders(self) -> None:
        self.assertEqual(
            calendar_invite.normalize_calendar_organizer_email(
                "DataTalks.Club <alexey@datatalks.club>"
            ),
            ORGANIZER,
        )
        for bad in ("", "not-an-email", "a@x.com, b@y.com", "a@x.com\nBcc: b@y.com"):
            with self.assertRaises(calendar_invite.InvalidCalendarOrganizerError):
                calendar_invite.normalize_calendar_organizer_email(bad)
