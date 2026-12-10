"""A member who already answered the newsletter question is not asked again.

Owner direction 2026-12-06: "if I'm already in and I'm already subscribed (or
not subscribed), then I'm not sure it makes sense anymore."  A recorded
decision hides the box on course and event registration, and registering
never changes it.  An undecided member keeps the box, required per the
2026-09-02 ruling (``UNDECIDED_REGISTRATION_CONSENT_REQUIRED``).
"""

from __future__ import annotations

from datetime import timedelta

from community_base.events.models import EventRegistration
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from accounts.services.newsletter_consent import (
    has_newsletter_decision,
    registration_asks_newsletter,
)
from courses.models.cohort import CourseRegistration, RegistrationCampaign
from events.identity import create_event_identity
from onboarding.tests.helpers import answered_member
from test_support.event_pictures import TEST_EVENT_PICTURE


def _user(email: str, **fields):
    user = get_user_model().objects.create_user(username=email, email=email, password="x")
    if fields:
        get_user_model().objects.filter(pk=user.pk).update(**fields)
        user.refresh_from_db()
    return user


class HasNewsletterDecisionTests(TestCase):
    def test_a_new_account_has_no_decision(self):
        user = _user("new@example.invalid")
        self.assertFalse(has_newsletter_decision(user))
        self.assertTrue(registration_asks_newsletter(user))

    def test_subscribed_is_a_decision(self):
        self.assertTrue(
            has_newsletter_decision(_user("s@example.invalid", newsletter_subscribed=True))
        )

    def test_pending_confirmation_is_a_decision(self):
        user = _user("p@example.invalid", newsletter_confirmation_sent_at=timezone.now())
        self.assertTrue(has_newsletter_decision(user))

    def test_a_local_opt_out_is_a_decision(self):
        user = _user(
            "o@example.invalid",
            newsletter_subscribed=False,
            newsletter_preference_changed_at=timezone.now(),
        )
        self.assertTrue(has_newsletter_decision(user))
        self.assertFalse(registration_asks_newsletter(user))

    def test_an_earlier_ticked_course_registration_is_a_decision(self):
        user = _user("c@example.invalid")
        campaign = RegistrationCampaign.objects.create(
            slug="decided", title="Decided", is_active=True
        )
        CourseRegistration.objects.create(
            campaign=campaign, email="C@example.invalid", accepted_newsletter=True
        )
        self.assertTrue(has_newsletter_decision(user))

    def test_an_earlier_ticked_event_registration_is_a_decision(self):
        user = _user("e@example.invalid")
        event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            title="Decision event",
            event_type="webinar",
            speakers=[("janedoe", "Jane Doe")],
            description="x",
            starts_at=timezone.now() + timedelta(days=3),
        )
        EventRegistration.objects.create(
            event=event,
            original_email=user.email,
            normalized_email=user.email,
            status=EventRegistration.Status.CONFIRMED,
            newsletter_consent=True,
        )
        self.assertTrue(has_newsletter_decision(user))

    def test_an_unticked_earlier_registration_is_not_a_decision(self):
        user = _user("u@example.invalid")
        campaign = RegistrationCampaign.objects.create(slug="unticked", title="U", is_active=True)
        CourseRegistration.objects.create(
            campaign=campaign, user=user, email=user.email, accepted_newsletter=False
        )
        self.assertFalse(has_newsletter_decision(user))

    def test_anonymous_has_no_decision(self):
        from django.contrib.auth.models import AnonymousUser

        self.assertFalse(has_newsletter_decision(AnonymousUser()))


class EventRegistrationNewsletterTests(TestCase):
    def setUp(self):
        self.event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            title="Newsletter event",
            event_type="webinar",
            speakers=[("janedoe", "Jane Doe")],
            description="x",
            starts_at=(timezone.now() + timedelta(days=3)).replace(microsecond=0),
        )
        self.path = f"/events/{self.event.public_id}/{self.event.slug}"

    def test_unsubscribed_member_with_a_decision_registers_without_the_box(self):
        member = _user(
            "no@example.invalid",
            newsletter_subscribed=False,
            newsletter_preference_changed_at=timezone.now(),
        )
        from courses.models.email_verification import EmailVerification

        EmailVerification.objects.create(email_normalized=member.email, confirmed_at=timezone.now())
        self.client.force_login(answered_member(member))
        page = self.client.get(self.path).content.decode()
        self.assertNotIn('name="newsletter_consent"', page)

        response = self.client.post(f"{self.path}/register")

        self.assertIn("registered=ok", response["Location"])
        member.refresh_from_db()
        self.assertFalse(member.newsletter_subscribed)
        seat = EventRegistration.objects.get(event=self.event, normalized_email=member.email)
        self.assertIsNone(seat.newsletter_consent)

    def test_undecided_member_still_must_tick_the_box(self):
        member = _user("undecided@example.invalid")
        self.client.force_login(answered_member(member))
        page = self.client.get(self.path).content.decode()
        self.assertIn('name="newsletter_consent"', page)

        response = self.client.post(f"{self.path}/register")

        self.assertIn("registered=newsletter_required", response["Location"])
        self.assertFalse(EventRegistration.objects.filter(event=self.event).exists())
