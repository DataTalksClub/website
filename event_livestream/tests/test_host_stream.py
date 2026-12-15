from unittest.mock import patch
from uuid import uuid4

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.core import signing
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from event_livestream.dapier import DapierError
from event_livestream.host_views import CONFIRMATION_SALT
from event_livestream.models import EventLivestream
from event_livestream.services import event_ref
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
            state="prepared",
            broadcast_id="original-unlisted",
            stream_id="original-ingest",
            privacy="unlisted",
            zoom_meeting_id="123456789",
            source_ref=f"dataops:card:{self.card_id}",
            provider_ready=True,
            prepared_for_start=self.event.start_datetime,
        )
        self.owner = get_user_model().objects.create_user(
            username="fixture-host", email=OWNER, is_staff=True
        )
        EmailAddress.objects.create(user=self.owner, email=OWNER, verified=True)
        self.url = reverse("host-stream-control", kwargs={"card_id": self.card_id})

    @patch("event_livestream.dapier.call", return_value={"finished": True})
    def test_explicit_confirmation_ends_the_original_broadcast_once(self, call):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        response = client.get(self.url)
        self.assertContains(response, "Start the prepared custom livestream in Zoom")
        self.assertContains(response, "Confirm End Stream")
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.headers["X-Robots-Tag"], "noindex, nofollow")
        self.assertEqual(client.head(self.url).status_code, 200)
        proof = response.context["confirmation"]
        self.assertEqual(client.post(self.url, {"confirm": proof}).status_code, 403)
        csrf = client.cookies["csrftoken"].value
        self.assertEqual(client.post(self.url, {"csrfmiddlewaretoken": csrf}).status_code, 400)
        call.assert_not_called()
        self.row.refresh_from_db()
        self.assertIsNone(self.row.finish_requested_at)
        data = {"csrfmiddlewaretoken": csrf, "confirm": proof}
        self.assertRedirects(client.post(self.url, data), self.url)
        self.assertRedirects(client.post(self.url, data), self.url)
        self.assertNotContains(client.get(self.url), "Confirm End Stream")
        call.assert_called_once_with(
            "finish",
            {
                "event_ref": event_ref(self.event),
                "broadcast_id": "original-unlisted",
                "stream_id": "original-ingest",
                "zoom_meeting_id": "123456789",
                "privacy": "unlisted",
            },
        )
        self.row.refresh_from_db()
        self.assertEqual(self.row.state, EventLivestream.State.FINISHED)
        self.assertIsNotNone(self.row.finish_requested_at)
        self.assertIsNotNone(self.row.finish_confirmed_at)

    @patch("event_livestream.dapier.call")
    def test_guest_other_staff_and_unverified_host_cannot_access_control(self, call):
        self.assertEqual(self.client.get(self.url).status_code, 302)
        colleague = get_user_model().objects.create_user(
            username="fixture-colleague", email="other@example.test", is_staff=True
        )
        self.client.force_login(colleague)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.post(self.url).status_code, 404)
        EmailAddress.objects.filter(user=self.owner).update(verified=False)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.post(self.url).status_code, 404)
        call.assert_not_called()
        self.row.refresh_from_db()
        self.assertIsNone(self.row.finish_requested_at)

    @patch("event_livestream.dapier.call")
    def test_stale_confirmation_cannot_end_a_different_binding(self, call):
        self.client.force_login(self.owner)
        proof = self.client.get(self.url).context["confirmation"]
        EventLivestream.objects.filter(pk=self.row.pk).update(stream_id="different-ingest")
        self.assertEqual(self.client.post(self.url, {"confirm": proof}).status_code, 400)
        call.assert_not_called()

    @patch("event_livestream.dapier.call")
    def test_expired_confirmation_offers_a_new_explicit_confirmation(self, call):
        self.client.force_login(self.owner)
        proof = self.client.get(self.url).context["confirmation"]
        payload = signing.loads(proof, salt=CONFIRMATION_SALT)
        with patch.object(signing.TimestampSigner, "timestamp", return_value="1"):
            expired = signing.dumps(payload, salt=CONFIRMATION_SALT)
        response = self.client.post(self.url, {"confirm": expired})
        self.assertContains(response, "Confirmation expired", status_code=409)
        self.assertTrue(response.context["confirmation"])
        call.assert_not_called()

    @patch("event_livestream.dapier.call")
    def test_provider_must_confirm_end_and_only_host_can_retry(self, call):
        self.client.force_login(self.owner)
        proof = self.client.get(self.url).context["confirmation"]
        data = {"confirm": proof}
        call.return_value = {"finished": False, "life_cycle_status": "ready"}
        self.assertContains(self.client.post(self.url, data), "Confirm End Stream", status_code=409)
        call.side_effect = DapierError("dapier_unreachable", "provider message")
        response = self.client.post(self.url, data)
        self.assertContains(response, "Could not confirm the end", status_code=502)
        self.assertNotContains(response, "provider message", status_code=502)
        self.assertContains(self.client.get(self.url), "Confirm End Stream")
        self.assertEqual(call.call_count, 2)
        self.row.refresh_from_db()
        self.assertEqual(self.row.state, EventLivestream.State.PREPARED)
        self.assertIsNone(self.row.finish_requested_at)
