"""GET /events/registration/verify: never shared-cached, few primary round trips.

The confirmation link carries a signed registration token and its response
writes this browser's session (intake 2a3f03c4, AC3 carried from 534e270c):
no response for it may be stored in, or served from, the anonymous page cache
or any shared cache, whatever the token's outcome.  The confirmation also runs
on the primary database, so its round trips are pinned (intake 2a3f03c4 AC1).
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from django.conf import settings
from django.db import connection
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext

from content.tests.test_event_register_form import EventRegisterPostQueryBudgetTests
from core import page_cache
from core.page_cache import PAGE_CACHE_TABLE, reset_page_cache_state

VERIFY_PATH = "/events/registration/verify"
#: Confirm path with its after-commit callbacks (was 25).  Twelve are the
#: request's own; the last five store the page cache's "counts changed" mark,
#: which this harness keeps in a database table and production in Redis.
BUDGET = 17


def _relay() -> Any:
    relay_cfg = {**settings.COMMUNITY_BASE, "JOBS_BACKEND": "relay", "RELAY_SUBMIT_ASYNC": True}
    return override_settings(COMMUNITY_BASE=relay_cfg)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class EventRegistrationVerifyIsolationTests(EventRegisterPostQueryBudgetTests):
    # Inherit only the fixture; the parent's POST tests run in their own class.
    test_warm_anonymous_post_stays_within_query_budget_and_preserves_verification = None  # type: ignore[assignment]
    test_warm_authenticated_post_stays_within_query_budget_and_is_idempotent = None  # type: ignore[assignment]

    def setUp(self) -> None:
        super().setUp()
        reset_page_cache_state()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _pending_token(self, client: Client, email: str) -> str:
        from community_base.events.models import EventRegistration
        from community_base.events.tokens import generate_registration_token
        from django.utils import timezone

        from events.registration import EVENT_VERIFICATION_TTL

        # A guest seat whose link the email form sent before issue #670: such
        # links keep working until they expire.
        registration = EventRegistration.objects.create(
            event=self.event,
            original_email=email,
            normalized_email=email,
            display_name="Reader",
            status=EventRegistration.Status.PENDING_VERIFICATION,
            verification_expires_at=timezone.now() + EVENT_VERIFICATION_TTL,
            newsletter_consent=True,
            newsletter_consent_version="synthetic",
            newsletter_consent_source="event-registration",
            newsletter_consented_at=timezone.now(),
        )
        session = client.session
        session["event_email_registrations"] = {
            str(self.event.pk): {"registration": str(registration.pk), "email": email}
        }
        session.save()
        return generate_registration_token(registration, action="verify")

    def _stored_page_keys(self) -> list[str]:
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT cache_key FROM {PAGE_CACHE_TABLE}")  # noqa: S608 -- constant table
            return [row[0] for row in cursor.fetchall()]

    def test_verify_view_is_not_a_cacheable_page(self) -> None:
        self.assertNotIn(
            "content.public_views.event_registration_verify", page_cache.CACHEABLE_VIEWS
        )

    def test_no_verify_outcome_is_stored_or_served_from_the_page_cache(self) -> None:
        with _relay(), patch("community_base.jobs.backends.relay.submit_async", return_value=True):
            client = Client()
            token = self._pending_token(client, "reader@example.com")
            responses = [
                client.get(VERIFY_PATH, {"token": token}),  # confirms
                client.get(VERIFY_PATH, {"token": token}),  # replay
                Client().get(VERIFY_PATH, {"token": token}),  # another browser, no session
                Client().get(VERIFY_PATH, {"token": "not-a-token"}),  # rendered 400 page
                Client().get(VERIFY_PATH),
            ]

        for response in responses:
            with self.subTest(status=response.status_code):
                self.assertNotIn("X-Page-Cache", response.headers)
                directives = response.headers.get("Cache-Control", "")
                self.assertTrue(
                    "no-store" in directives or "private" in directives,
                    f"verify response must not be shareable, got {directives!r}",
                )
                self.assertNotIn("public", directives)
        self.assertEqual(responses[0].status_code, 302)
        self.assertEqual(responses[3].status_code, 400)
        self.assertFalse(
            [key for key in self._stored_page_keys() if "registration" in key],
            "a verify response reached the anonymous page cache",
        )

    def test_confirmation_stays_within_primary_round_trip_budget(self) -> None:
        from community_base.events.models import EventRegistration

        with _relay(), patch("community_base.jobs.backends.relay.submit_async", return_value=True):
            warm = Client()
            warm.get(VERIFY_PATH, {"token": self._pending_token(warm, "warm@example.com")})
            client = Client()
            token = self._pending_token(client, "reader@example.com")
            # The after-commit callbacks run inside the count: the request
            # pays for them too (the old after-commit newsletter job did not
            # show here).
            with (
                CaptureQueriesContext(connection) as confirm,
                self.captureOnCommitCallbacks(execute=True),
            ):
                response = client.get(VERIFY_PATH, {"token": token})
            with CaptureQueriesContext(connection) as replay:
                client.get(VERIFY_PATH, {"token": token})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], f"/events/{self.event.public_id}/{self.event.slug}")
        registration = EventRegistration.objects.get(
            event=self.event, normalized_email="reader@example.com"
        )
        self.assertEqual(registration.status, EventRegistration.Status.CONFIRMED)
        # Was 16 / 8, then 14 / 7: the event, its series and the account
        # arrive with the locked seat read, the redirect reuses the loaded
        # event, and one durable intent replaces the mail outbox rows and the
        # after-commit newsletter job (the worker writes those).
        self.assertLessEqual(
            len(confirm), BUDGET, [q["sql"][:120] for q in confirm.captured_queries]
        )
        self.assertLessEqual(len(replay), 7, [q["sql"][:120] for q in replay.captured_queries])

    def test_confirmation_job_queues_the_mail_and_consent_once(self) -> None:
        from community_base.events.models import EventRegistration
        from community_base.jobs.models import JobIntent
        from community_base.mail.models import EmailDelivery

        from event_registrants.newsletter_contacts import HANDLER as CONSENT_HANDLER
        from event_registrants.registrant_mail import (
            CONFIRMED_HANDLER,
            CONFIRMED_PURPOSE,
            send_registration_confirmed_followups,
        )

        client = Client()
        token = self._pending_token(client, "reader@example.com")
        with self.captureOnCommitCallbacks(execute=True):
            response = client.get(VERIFY_PATH, {"token": token})
        with self.captureOnCommitCallbacks(execute=True):
            client.get(VERIFY_PATH, {"token": token})  # replay

        self.assertEqual(response.status_code, 302)
        registration = EventRegistration.objects.get(
            event=self.event, normalized_email="reader@example.com"
        )
        self.assertEqual(registration.status, EventRegistration.Status.CONFIRMED)
        self.assertEqual(JobIntent.objects.filter(handler=CONFIRMED_HANDLER).count(), 1)
        deliveries = EmailDelivery.objects.filter(purpose=CONFIRMED_PURPOSE)
        self.assertEqual(deliveries.count(), 1)
        self.assertEqual(deliveries.get().recipient_email, "reader@example.com")
        self.assertEqual(JobIntent.objects.filter(handler=CONSENT_HANDLER).count(), 1)
        # A job for an older version (cancelled or re-registered since) sends nothing.
        self.assertEqual(
            send_registration_confirmed_followups(str(registration.pk), registration.version + 1),
            "registration_changed",
        )
        self.assertEqual(deliveries.count(), 1)

    def test_email_registration_marks_the_browser_and_its_card_follows_the_seat(self) -> None:
        """Intake 7e1c92f6: the shared page plus this browser's own card."""

        page_path = f"/events/{self.event.public_id}/{self.event.slug}"
        card_path = f"/events/{self.event.public_id}/registration-card"
        with _relay(), patch("community_base.jobs.backends.relay.submit_async", return_value=True):
            stranger = Client()
            stranger.get(page_path)
            client = Client()
            # A guest seat from the email form before issue #670 (new visitors
            # now go through onboarding): this browser remembers it.
            token = self._pending_token(client, "reader@example.com")
            page = client.get(page_path)
            self.assertNotContains(page, "reader@example.com")
            self.assertContains(page, f'data-registration-card-url="{card_path}"')
            pending = client.get(card_path)
            self.assertContains(pending, "reader@example.com")
            self.assertContains(pending, "One last step")

            verified = client.get(VERIFY_PATH, {"token": token})
            self.assertEqual(verified.cookies["dtc_event_reg"].value, "1")
            self.assertFalse(verified.cookies["dtc_event_reg"]["httponly"])
            confirmed = client.get(card_path)
            self.assertContains(confirmed, "registered for this event.")
            self.assertContains(confirmed, "Create my free account")
            self.assertNotContains(stranger.get(card_path), "reader@example.com")
            self.assertNotContains(stranger.get(page_path), "reader@example.com")
