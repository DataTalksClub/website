from uuid import uuid4

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from event_livestream.models import EventLivestream
from events.tests.cohort_fixtures import make_event

OWNER = "host@example.test"


@override_settings(EVENT_LIVESTREAM_HOST_EMAIL=OWNER)
class HostStreamTests(TestCase):
    def setUp(self):
        self.card_id = uuid4()
        self.event = make_event("Isolated Unlisted streaming fixture")
        self.row = EventLivestream.objects.create(
            event=self.event,
            mode="auto",
            state="sent",
            broadcast_id="original-unlisted",
            stream_id="original-ingest",
            privacy="unlisted",
            zoom_meeting_id="123456789",
            source_ref=f"dataops:card:{self.card_id}",
            managed_recovery=True,
            live_at=timezone.now(),
        )
        self.owner = get_user_model().objects.create_user(
            username="fixture-host", email=OWNER, is_staff=True
        )
        EmailAddress.objects.create(user=self.owner, email=OWNER, verified=True)
        self.url = reverse("host-stream-control", kwargs={"card_id": self.card_id})

    def test_existing_private_calendar_link_is_read_only(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        response = client.get(self.url)
        self.assertContains(response, "Start the prepared custom livestream in Zoom")
        self.assertNotContains(response, "Confirm End Stream")
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.headers["X-Robots-Tag"], "noindex, nofollow")
        self.assertEqual(client.head(self.url).status_code, 200)
        self.assertEqual(client.post(self.url, {"confirm": "old-proof"}).status_code, 403)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(self.url, {"confirm": "old-proof"}).status_code, 405)
        self.row.refresh_from_db()
        self.assertIsNone(self.row.finish_requested_at)

    def test_guest_other_staff_and_unverified_host_cannot_access_control(self):
        self.assertEqual(self.client.get(self.url).status_code, 302)
        colleague = get_user_model().objects.create_user(
            username="fixture-colleague", email="other@example.test", is_staff=True
        )
        self.client.force_login(colleague)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        EmailAddress.objects.filter(user=self.owner).update(verified=False)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.row.refresh_from_db()
        self.assertIsNone(self.row.finish_requested_at)
