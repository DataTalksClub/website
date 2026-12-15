"""Event launch management API tests with a synthetic audience and fake Relay."""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import patch

from community_base.events.models import EventRegistration
from community_base.jobs.models import JobIntent
from community_base.jobs.runner import run_intent
from community_base.mail.models import EmailDelivery
from community_base.mail.relay import RelayMailClient
from community_base.testing import FakeRelay
from django.conf import settings
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.utils import timezone
from requests.exceptions import ConnectionError

from core.mail_context import site_url
from core.models import MailTemplatePublication
from event_livestream.models import EventLivestream
from event_livestream.services import _notice
from event_registrants.registrant_mail import event_page_url
from events.cohorts import public_qna_link
from events.launch_mail import HANDLER, PURPOSE
from events.tests.cohort_fixtures import make_event
from management_auth.constants import DEFAULT_CREDENTIAL_LIFETIME, DIGEST_ALGORITHM, DIGEST_VERSION
from management_auth.models import APICredential, APIPrincipal
from management_auth.services import create_principal
from management_auth.tokens import encode_secret, generate_token

API = "/api/v1/admin/events"
WATCH = "https://www.youtube.com/watch?v=abcDeFG1234"
FALLBACK = "https://www.youtube.com/watch?v=zbcDeFG1234"
READ = "events.manage.detail"
SEND = "events.launch.send"


class EventLaunchCLITests(TestCase):
    def setUp(self):
        self.event = make_event("Synthetic recurring event")
        self.other = make_event("Synthetic different occurrence")
        self.principal = create_principal(
            kind=APIPrincipal.Kind.SERVICE,
            name="Launch test",
            identity_snapshot="launch-test",
        )
        for app, codename in (
            ("core", "access_studio"),
            ("event_registrants", "manage_events"),
            ("event_registrants", "view_event_admin"),
        ):
            self.principal.permissions.add(
                Permission.objects.get(content_type__app_label=app, codename=codename)
            )
        self.auth = self._credential(READ, SEND)
        self.path = f"{API}/{self.event.content_id}/launch"

    def _credential(self, *scopes):
        generated = generate_token()
        APICredential.objects.create(
            principal=self.principal,
            name="Synthetic event credential",
            prefix=generated.prefix,
            digest_algorithm=DIGEST_ALGORITHM,
            digest_version=DIGEST_VERSION,
            secret_digest=encode_secret(generated.secret),
            scopes=list(scopes),
            expires_at=timezone.now() + DEFAULT_CREDENTIAL_LIFETIME,
        )
        return {"Authorization": f"Bearer {generated.raw}"}

    def _read(self, ref=None):
        response = self.client.get(
            f"{API}/{self.event.content_id if ref is None else ref}",
            {"view": "launch"},
            headers=self.auth,
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("no-store", response.headers["Cache-Control"])
        return response.json()["launch"]

    def _post(self, revision, payload=None, *, key=None, path=None):
        headers = {**self.auth, "Idempotency-Key": key or str(uuid.uuid4())}
        if revision is not None:
            headers["If-Match"] = revision
        return self.client.post(
            path or self.path,
            {"confirmed": True} if payload is None else payload,
            headers=headers,
            content_type="application/json",
        )

    def _prepare(self):
        return EventLivestream.objects.create(
            event=self.event,
            mode=EventLivestream.Mode.AUTO,
            state=EventLivestream.State.PREPARED,
            watch_url="https://youtu.be/abcDeFG1234?si=discard",
            prepared_for_start=self.event.start_datetime,
        )

    def _seat(self, event, email, status=EventRegistration.Status.CONFIRMED):
        return EventRegistration.objects.create(
            event=event, original_email=email, normalized_email=email, status=status
        )

    def test_exact_identity_and_scope(self):
        launch_auth = self.auth
        self.auth = self._credential(READ, "events.manage.update", "events.manage.message")
        self._prepare()
        for ref in (self.event.public_id, self.event.slug, self.event.content_id):
            status = self._read(ref)
            self.assertEqual(status["event"]["id"], str(self.event.content_id))
            self.assertEqual(status["prepared_url"], WATCH)
            self.assertIsNone(status["job"])
        self.assertEqual(self._post(status["if_match"]).status_code, 403)
        self.auth = launch_auth
        denied = self._post(status["if_match"], path=f"{API}/{self.other.content_id}/launch")
        self.assertEqual(denied.status_code, 409)
        self.assertEqual(denied.json()["error"]["code"], "revision_conflict")
        self.principal.permissions.remove(Permission.objects.get(codename="access_studio"))
        self.assertEqual(self._post(status["if_match"]).status_code, 403)
        self.assertFalse(JobIntent.objects.filter(handler=HANDLER).exists())

    def test_validation_and_optimistic_concurrency(self):
        stale = self._read()["if_match"]
        self.assertEqual(self._post(None).status_code, 428)
        self.assertEqual(self._post(stale, {"confirmed": 1}).status_code, 400)
        for value in (None, "", "http://youtu.be/abcDeFG1234", "https://youtube.com.evil.invalid"):
            self.assertEqual(
                self._post(stale, {"confirmed": True, "youtube_url": value}).status_code, 400
            )
        self.assertEqual(self._post(stale).json()["error"]["code"], "prepared_stream_unavailable")
        self._prepare()
        self.assertEqual(self._post(stale).status_code, 409)
        self.assertFalse(JobIntent.objects.filter(handler=HANDLER).exists())
        current = self._read()["if_match"]
        payload = {"confirmed": True, "youtube_url": "https://youtube.com/live/zbcDeFG1234"}
        first = self._post(current, payload, key="retry-a")
        self.assertEqual(first.status_code, 202, first.content)
        self.assertIn("no-store", first.headers["Cache-Control"])
        self.assertEqual(first.json()["join_url"], FALLBACK)
        self.assertTrue(first.json()["enqueued"])
        self.assertEqual(self._post(current).status_code, 409)
        replay = self._post(current, payload, key="retry-a")
        self.assertEqual(replay.json(), {**first.json(), "replayed": True})
        conflict = self._post(current, key="retry-a")
        self.assertEqual(conflict.json()["error"]["code"], "idempotency_conflict")
        self.assertEqual(JobIntent.objects.filter(handler=HANDLER).count(), 1)

    def test_prepared_launch_with_fake_relay_then_ten_minute_notice(self):
        row = self._prepare()
        self._seat(self.event, "verified@example.invalid")
        self._seat(
            self.event, "unverified@example.invalid", EventRegistration.Status.PENDING_VERIFICATION
        )
        self._seat(self.other, "different-occurrence@example.invalid")
        with patch("event_livestream.dapier.call") as provider:
            response = self._post(self._read()["if_match"])
            self.assertEqual(response.status_code, 202, response.content)
            self.event.refresh_from_db()
            self.assertTrue(
                _notice(row, self.event, self.event.start_datetime - timedelta(minutes=10))
            )
            provider.assert_not_called()
        self.assertEqual(JobIntent.objects.filter(handler=HANDLER).count(), 1)
        self.assertEqual(self.event.location, WATCH)
        self.assertContains(self.client.get(event_page_url(self.event)), WATCH)
        self.assertNotEqual(self.other.location, WATCH)
        intent = JobIntent.objects.get(pk=response.json()["job_id"])
        initial = self._read()["job"]
        self.assertEqual(initial["status"], "pending")
        self.assertEqual(initial["relay_accepted"], 0)
        self.assertTrue(initial["matches_current_join"])

        MailTemplatePublication.objects.create(key=PURPOSE, version=1)
        relay = FakeRelay()
        relay_client = RelayMailClient(
            "https://relay.example.invalid", relay.api_key, transport=relay
        )
        with (
            self.settings(
                COMMUNITY_BASE={
                    **settings.COMMUNITY_BASE,
                    "MAIL_BACKEND": "relay",
                    "RELAY_AUDIENCE": "dtc",
                    "RELAY_CLIENT": "dtc-website",
                }
            ),
            patch(
                "community_base.mail.backends.relay.configured_client", return_value=relay_client
            ),
        ):
            relay.error = ConnectionError("synthetic transport failure")
            self.assertEqual(run_intent(intent.pk), "failed")
            failed = self._read()["job"]
            self.assertEqual(failed["status"], "failed")
            self.assertTrue(failed["last_error_code"])
            self.assertEqual(failed["delivery_states"]["pending"], 1)
            self.assertEqual(failed["relay_accepted"], 0)
            self.assertEqual(failed["delivery_failed"], 0)
            relay.error = None
            JobIntent.objects.filter(pk=intent.pk).update(available_at=intent.available_at)
            self.assertEqual(run_intent(intent.pk), "succeeded")

        (batch,) = relay.batches
        self.assertEqual(
            [member["email"] for member in batch["members"]], ["verified@example.invalid"]
        )
        self.assertEqual(batch["context"]["stream_url"], WATCH)
        qna = public_qna_link(self.event)
        assert qna is not None
        self.assertEqual(batch["context"]["qna_url"], f"{site_url()}{qna.path}")
        accepted = self._read()["job"]
        self.assertEqual(accepted["relay_accepted"], 1)
        self.assertEqual(accepted["delivery_states"]["queued"], 1)
        self.assertEqual(accepted["delivery_states"]["provider_accepted"], 0)
        self.assertEqual(accepted["delivery_states"]["delivered"], 0)
        deliveries = EmailDelivery.objects.filter(job=intent)
        for state in (EmailDelivery.State.DELIVERED, EmailDelivery.State.HARD_BOUNCED):
            deliveries.update(state=state)
            status = self._read()["job"]
            self.assertEqual(status["relay_accepted"], 1)
            self.assertEqual(status["delivery_states"][state], 1)
            self.assertEqual(
                status["delivery_failed"], int(state == EmailDelivery.State.HARD_BOUNCED)
            )

    def test_ten_minute_notice_then_cli_reuses_canonical_link(self):
        row = self._prepare()
        # The notice publishes only a broadcast YouTube reports ready.
        row.provider_ready = True
        self.assertTrue(_notice(row, self.event, self.event.start_datetime - timedelta(minutes=10)))
        status = self._read()
        response = self._post(
            status["if_match"], {"confirmed": True, "youtube_url": "https://youtu.be/abcDeFG1234"}
        )
        self.assertEqual(response.status_code, 202, response.content)
        self.assertFalse(response.json()["enqueued"])
        self.assertEqual(response.json()["job_id"], status["job"]["id"])
        self.assertEqual(JobIntent.objects.filter(handler=HANDLER).count(), 1)
