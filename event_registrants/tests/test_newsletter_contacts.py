"""An event registration's newsletter consent reaches Relay ``dtc`` once confirmed.

Consent from an unconfirmed address is not consent (email-audience-merge.md
rule 4), and a registration without consent is never an unsubscribe (rule 6).
"""

from __future__ import annotations

from unittest.mock import patch

from community_base.events.models import EventRegistration
from community_base.jobs.models import JobIntent
from community_base.mail.models import EmailDelivery
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.utils import timezone

from accounts.services.newsletter_relay import CONSENT_HANDLER, OPT_OUT_HANDLER
from accounts.tests.relay_fixtures import (
    CONTACTS_URL,
    NEWSLETTER_KEY,
    RELAY_SETTINGS,
    TRANSPORT,
    relay_calls,
    relay_reply,
)
from event_registrants.newsletter_contacts import (
    HANDLER,
    queue_event_newsletter_consent,
    sync_event_newsletter_consent,
)
from event_registrants.tests.test_registrant_mail import RegistrantMailTestCase
from onboarding.tests.helpers import answered_member


@override_settings(COMMUNITY_BASE=RELAY_SETTINGS, RELAY_NEWSLETTER_API_KEY=NEWSLETTER_KEY)
@patch(TRANSPORT, side_effect=relay_reply)
class EventNewsletterContactsTests(RegistrantMailTestCase):
    def post(self, path, **data):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(path, data=data)

    def get(self, path):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.get(path)

    def member(self, *, subscribed: bool):
        user = get_user_model().objects.create_user(
            username="member", email="Member@Example.invalid", password="pw"
        )
        user.newsletter_subscribed = subscribed
        user.save(update_fields=["newsletter_subscribed"])
        answered_member(user)
        self.client.force_login(user)
        return user

    def test_an_email_registration_is_pushed_only_after_its_link_is_clicked(self, request):
        # A visitor's email form goes through the onboarding questionnaire
        # (issue #670); a member whose address no link confirmed yet still
        # holds a pending seat that waits on the event's own link.
        guest = get_user_model().objects.create_user(
            username="guest", email="guest@example.invalid", password="pw"
        )
        answered_member(guest, verify=False)
        self.client.force_login(guest)
        self.post(f"{self.path}/register", newsletter_consent="on")

        registration = EventRegistration.objects.get()
        self.assertEqual(registration.status, EventRegistration.Status.PENDING_VERIFICATION)
        self.assertTrue(registration.newsletter_consent)
        request.assert_not_called()
        self.assertFalse(JobIntent.objects.filter(handler=HANDLER).exists())

        verify_url = EmailDelivery.objects.get(purpose="event-registration-verify").context_data[
            "verify_url"
        ]
        self.get(verify_url[verify_url.index("/events/") :])
        self.get(verify_url[verify_url.index("/events/") :])

        # The member's own account consent and the seat's consent both land
        # after the click, as the same subscribed contact.
        calls = relay_calls(request)
        self.assertTrue(calls)
        expected = (
            CONTACTS_URL,
            {
                "email": "guest@example.invalid",
                "audience": "dtc",
                "client": "dtc-newsletter",
                "status": "subscribed",
                "verified": True,
                "email_validation": {"status": "externally_validated"},
                "tags": ["consent-site", "consent-event-registration"],
            },
        )
        self.assertEqual([call for call in calls if call != expected], [])
        intent = JobIntent.objects.get(handler=HANDLER)
        self.assertEqual(intent.payload, {"registration_id": str(registration.pk)})
        self.assertEqual(intent.status, JobIntent.Status.SUCCEEDED)

    def test_a_verified_social_member_opts_into_newsletter_at_registration(self, request):
        from allauth.socialaccount.models import SocialAccount

        member = self.member(subscribed=False)
        SocialAccount.objects.create(user=member, provider="google", uid="g-event-member")

        self.post(f"{self.path}/register", newsletter_consent="on")
        seat = EventRegistration.objects.get()
        self.assertEqual(seat.status, EventRegistration.Status.CONFIRMED)
        member.refresh_from_db()
        self.assertTrue(member.newsletter_subscribed)
        self.assertIsNone(member.newsletter_confirmation_sent_at)
        self.assertFalse(
            EmailDelivery.objects.filter(
                purpose__in=["newsletter-confirm", "event-registration-verify"]
            ).exists()
        )
        calls = relay_calls(request)
        self.assertTrue(calls)
        for url, payload in calls:
            self.assertEqual(url, CONTACTS_URL)
            self.assertEqual(payload["status"], "subscribed")
            self.assertEqual(payload["tags"], ["consent-site", "consent-event-registration"])

        self.post(f"{self.path}/register", newsletter_consent="on")
        self.assertEqual(relay_calls(request), calls)

    def test_an_unticked_event_box_is_not_an_unsubscribe(self, request):
        # Email form: refused without the box, nothing reaches Relay.
        self.post(f"{self.path}/register", email="guest@example.invalid")
        self.assertFalse(EventRegistration.objects.exists())

        # A subscriber registering in one click is not asked; nothing is pushed.
        self.member(subscribed=True)
        self.post(f"{self.path}/register")
        registration = EventRegistration.objects.get()
        self.assertIsNone(registration.newsletter_consent)

        # A confirmed seat whose box was left unticked (an imported "no").
        declined = self.seat(
            "declined@example.invalid", newsletter_consent=False, verified_at=timezone.now()
        )
        with self.captureOnCommitCallbacks(execute=True):
            queue_event_newsletter_consent(declined)
        self.assertEqual(sync_event_newsletter_consent(str(declined.pk)), "skipped")

        request.assert_not_called()
        self.assertFalse(
            JobIntent.objects.filter(
                handler__in=[HANDLER, CONSENT_HANDLER, OPT_OUT_HANDLER]
            ).exists()
        )

    def test_a_seat_no_longer_confirmed_is_not_pushed_by_a_late_job(self, request):
        registration = self.seat("late@example.invalid", newsletter_consent=True)
        EventRegistration.objects.filter(pk=registration.pk).update(
            status=EventRegistration.Status.PENDING_VERIFICATION, verified_at=None
        )

        self.assertEqual(sync_event_newsletter_consent(str(registration.pk)), "skipped")
        request.assert_not_called()
