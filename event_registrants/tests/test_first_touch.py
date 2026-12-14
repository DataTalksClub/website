"""Event registration is the website's one first touch (intake 223bd9d8).

The address decides, as for a course registration
(``courses.services.email_verification``): an unconfirmed address -- typed
into the email form or a signed-in member's own -- holds a pending seat and
gets exactly one kind of email, the confirmation link.  The "you're
registered" email, reminders and the newsletter wait for the click.  A
confirmed address continues as before.  Every message here goes to
``example.invalid`` and stays in the test outbox.
"""

from __future__ import annotations

from community_base.events.models import EventRegistration, EventReminder
from community_base.mail.models import EmailDelivery
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from courses.models.email_verification import EmailVerification
from courses.services import email_verification
from event_registrants.models import EventRegistrationMeta
from event_registrants.tests.test_registrant_mail import RegistrantMailTestCase
from onboarding.tests.helpers import answered_member

VERIFY = "event-registration-verify"
NEWSLETTER_CONFIRM = "newsletter-confirm"


class FirstTouchTests(RegistrantMailTestCase):
    def purposes(self, email: str) -> list[str]:
        return sorted(
            EmailDelivery.objects.filter(recipient_email=email).values_list("purpose", flat=True)
        )

    def member(self, email: str, **fields):
        user = get_user_model().objects.create_user(username=email, email=email, password="pw")
        if fields:
            get_user_model().objects.filter(pk=user.pk).update(**fields)
            user.refresh_from_db()
        # A signed-in member takes a seat with one click (t4430u): confirmed
        # when the address is verified, pending until the seat's own
        # confirmation link is clicked otherwise.
        answered_member(user)
        self.client.force_login(user)
        return user

    def click(self, email: str) -> None:
        verify_url = (
            EmailDelivery.objects.filter(purpose=VERIFY, recipient_email=email)
            .latest("pk")
            .context_data["verify_url"]
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.client.get(verify_url[verify_url.index("/events/") :])

    def seat_of(self, email: str) -> EventRegistration:
        return EventRegistration.objects.get(event=self.event, normalized_email=email)

    def test_unconfirmed_member_gets_only_the_link_then_everything_after_the_click(self):
        email = "fresh-member@example.invalid"
        user = self.member(email)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f"{self.path}/register", {"newsletter_consent": "on"})
        # Retry / double click: still one pending seat, still only links.
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(f"{self.path}/register", {"newsletter_consent": "on"})

        self.assertNotIn("registered=ok", response["Location"])
        seat = self.seat_of(email)
        self.assertEqual(seat.status, EventRegistration.Status.PENDING_VERIFICATION)
        self.assertEqual(seat.user_id, user.pk)
        self.assertEqual(set(self.purposes(email)), {VERIFY})
        self.assertFalse(EventReminder.objects.filter(registration=seat).exists())
        user.refresh_from_db()
        self.assertFalse(user.newsletter_subscribed)
        self.assertIsNone(user.newsletter_confirmation_sent_at)
        page = self.client.get(self.path).content.decode()
        self.assertIn("event-register-pending", page)
        self.assertNotIn("Create a free DataTalks.Club account", page)

        self.click(email)
        self.click(email)  # replayed link: nothing new

        seat.refresh_from_db()
        self.assertEqual(seat.status, EventRegistration.Status.CONFIRMED)
        self.assertEqual(self.purposes(email).count(registrant_mail_purpose()), 1)
        self.assertNotIn(NEWSLETTER_CONFIRM, self.purposes(email))
        user.refresh_from_db()
        self.assertTrue(user.newsletter_subscribed)
        self.assertTrue(email_verification.is_confirmed(email))
        self.assertEqual(
            EmailVerification.objects.get(email_normalized=email).confirmed_by,
            EmailVerification.Method.EVENT_LINK,
        )

    def test_a_member_decision_is_never_changed_by_the_click(self):
        email = "said-no@example.invalid"
        user = self.member(
            email, newsletter_subscribed=False, newsletter_preference_changed_at=timezone.now()
        )

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(f"{self.path}/register")
        self.assertEqual(set(self.purposes(email)), {VERIFY})
        self.click(email)

        user.refresh_from_db()
        self.assertFalse(user.newsletter_subscribed)
        self.assertIsNone(self.seat_of(email).newsletter_consent)
        self.assertEqual(self.seat_of(email).status, EventRegistration.Status.CONFIRMED)

    def test_confirmed_member_continues_in_one_click(self):
        email = "known-member@example.invalid"
        EmailVerification.objects.create(email_normalized=email, confirmed_at=timezone.now())
        self.member(email, newsletter_subscribed=True)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f"{self.path}/register")

        self.assertIn("registered=ok", response["Location"])
        self.assertEqual(self.seat_of(email).status, EventRegistration.Status.CONFIRMED)
        self.assertEqual(self.purposes(email), [registrant_mail_purpose()])

    def test_confirmed_member_retry_writes_metadata_only_when_answers_change(self):
        email = "confirmed-retry@example.invalid"
        EmailVerification.objects.create(email_normalized=email, confirmed_at=timezone.now())
        self.member(email, newsletter_subscribed=True)
        config = self.event.operator_config
        config.collect_company = True
        config.save(update_fields=["collect_company"])
        path = f"{self.path}/register"
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(path, {"company": "First company"})
        seat = self.seat_of(email)
        meta = EventRegistrationMeta.objects.get(registration=seat)

        with CaptureQueriesContext(connection) as captured:
            response = self.client.post(path, {"company": "First company"})
        self.assertIn("registered=ok", response["Location"])
        self.assertFalse(
            any(
                query["sql"].startswith('UPDATE "event_registrants_eventregistrationmeta"')
                for query in captured.captured_queries
            )
        )
        self.assertEqual(self.purposes(email), [registrant_mail_purpose()])

        self.client.post(path, {"company": "New company"})
        meta.refresh_from_db()
        self.assertEqual(meta.company, "New company")

    def test_email_form_confirms_at_once_for_a_confirmed_address(self):
        # Typing an address proves nothing about who typed it, but the address
        # itself decides (intake 223bd9d8): an already confirmed one takes a
        # confirmed seat at once, with the confirmation email.
        email = "known-guest@example.invalid"
        EmailVerification.objects.create(email_normalized=email, confirmed_at=timezone.now())

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"{self.path}/register", {"email": email, "newsletter_consent": "on"}
            )

        self.assertNotIn("registered=ok", response["Location"])
        seat = self.seat_of(email)
        self.assertEqual(seat.status, EventRegistration.Status.CONFIRMED)
        self.assertIsNone(seat.user_id)
        self.assertEqual(self.purposes(email), [registrant_mail_purpose()])

    def test_member_retry_sends_only_links_within_the_cap(self):
        email = "retrying-member@example.invalid"
        self.member(email)
        for _ in range(7):
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(f"{self.path}/register", {"newsletter_consent": "on"})

        self.assertEqual(self.seat_of(email).status, EventRegistration.Status.PENDING_VERIFICATION)
        purposes = self.purposes(email)
        self.assertEqual(set(purposes), {VERIFY})
        self.assertLessEqual(len(purposes), 5)

    def test_one_click_confirms_every_first_touch_waiting_on_the_address(self):
        email = "two-places@example.invalid"
        self.member(email)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(f"{self.path}/register", {"newsletter_consent": "on"})
        self.assertEqual(self.seat_of(email).status, EventRegistration.Status.PENDING_VERIFICATION)

        # A course (or account) confirmation click proves the address too.
        with (
            CaptureQueriesContext(connection) as captured,
            self.captureOnCommitCallbacks(execute=True),
        ):
            done = email_verification.confirm_address(
                email, method=EmailVerification.Method.PENDING_LINK
            )

        self.assertFalse(
            any(
                'FROM "event_registrants_eventoperatorconfig"' in query["sql"] for query in captured
            )
        )
        self.assertEqual(done["event_seats"], [str(self.seat_of(email).pk)])
        self.assertEqual(self.seat_of(email).status, EventRegistration.Status.CONFIRMED)
        self.assertEqual(self.purposes(email).count(registrant_mail_purpose()), 1)
        # A second click finds nothing left to confirm.
        again = email_verification.confirm_address(
            email, method=EmailVerification.Method.PENDING_LINK
        )
        self.assertEqual(again["event_seats"], [])


def registrant_mail_purpose() -> str:
    from event_registrants import registrant_mail

    return registrant_mail.CONFIRMED_PURPOSE
