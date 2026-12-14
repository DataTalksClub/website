"""Referral-gated event registration (``events.registration_rules``, intake 2c314a28).

A gated event keeps its title and description public, states its rule, and
seats only a signed-in member with ``threshold`` confirmed invites on the
rule's campaign -- on every path: the form, an address posted with it, the
emailed confirmation link, a course signup's auto-seat and the staff API.
An ordinary event behaves exactly as before.
"""

from __future__ import annotations

import re
import uuid
from datetime import timedelta

from community_base.events.models import Event
from community_base.events.models import EventRegistration as Seat
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from accounts.models import User
from courses.models import Cohort, CourseRegistration, RegistrationCampaign
from courses.services.invite_links import (
    confirmed_invite_counts,
    invite_code_for,
    invite_link_for_campaign,
)
from event_registrants.models import EventOperatorConfig, RegistrationRule
from event_registrants.signup_events import event_accepts_signup_seat
from events.admin_services import EventAdminError, create_speaker, update_event
from events.registration_rules import may_register, referral_rule
from onboarding.tests.helpers import answered_member

Status = CourseRegistration.Status


def _registration(campaign, email, *, user=None, confirmed=True, **extra) -> CourseRegistration:
    return CourseRegistration.objects.create(
        campaign=campaign,
        course=campaign.current_course,
        user=user,
        email=email,
        name="Learner",
        country="Germany",
        region="Europe",
        role=CourseRegistration.Role.DATA_ENGINEER,
        email_confirmed=confirmed,
        **extra,
    )


@override_settings(CANONICAL_ORIGIN="https://datatalks.club")
class ReferralGateBase(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.cohort = Cohort.objects.create(
            slug="de-zoomcamp-2027", title="Data Engineering Zoomcamp 2027"
        )
        self.campaign = RegistrationCampaign.objects.create(
            slug="de-zoomcamp-2027", title="Data Engineering Zoomcamp", current_course=self.cohort
        )
        other_cohort = Cohort.objects.create(slug="ml-zoomcamp-2027", title="ML Zoomcamp 2027")
        self.other_campaign = RegistrationCampaign.objects.create(
            slug="ml-zoomcamp-2027", title="ML Zoomcamp", current_course=other_cohort
        )
        self.learner = User.objects.create_user(
            username="learner", email="learner@example.com", password="x"
        )
        self.inviter = _registration(self.campaign, "learner@example.com", user=self.learner)
        # The registration's job creates the code; pages only read it (intake 8885c3d4).
        invite_code_for(self.learner)
        self.event = Event.objects.create(
            content_id=uuid.uuid4(),
            public_id=9731,
            slug="cdc-postgres-debezium",
            title="CDC with Postgres and Debezium",
            description="Change data capture, hands on.",
            status="upcoming",
            start_datetime=timezone.now() + timedelta(days=30),
        )
        self.config = EventOperatorConfig.objects.create(
            event=self.event,
            registration_rule=RegistrationRule.COURSE_REFERRALS,
            referral_campaign=self.campaign,
            referral_cohort=self.cohort,
            referral_threshold=3,
        )
        self.page = f"/events/{self.event.public_id}/{self.event.slug}"
        self.register_url = f"{self.page}/register"

    def invite(self, count: int, **extra) -> list[CourseRegistration]:
        start = CourseRegistration.objects.filter(referred_by=self.inviter).count()
        return [
            _registration(
                self.campaign,
                f"friend{start + index}@example.com",
                referred_by=self.inviter,
                **extra,
            )
            for index in range(count)
        ]

    def signed_in(self, user=None) -> Client:
        client = Client()
        client.force_login(answered_member(user or self.learner))
        return client

    def seat(self, email="learner@example.com") -> Seat | None:
        return Seat.objects.filter(event=self.event, normalized_email=email).first()


class ConfirmedInviteCountTests(ReferralGateBase):
    def count(self) -> int:
        return confirmed_invite_counts([self.inviter]).get(self.inviter.pk, 0)

    def test_counts_only_confirmed_same_campaign_registrations(self) -> None:
        self.assertEqual(self.count(), 0)
        self.invite(2)
        self.assertEqual(self.count(), 2)
        # Unconfirmed, rejected and cross-sell rows never count.
        self.invite(1, confirmed=False)
        self.invite(1, status=Status.REJECTED)
        self.invite(1, source="xsell-link")
        self.assertEqual(self.count(), 2)
        # A registration on another campaign pointing at this inviter is a cross-sell.
        _registration(self.other_campaign, "elsewhere@example.com", referred_by=self.inviter)
        self.assertEqual(self.count(), 2)
        self.invite(1)
        self.assertEqual(self.count(), 3)

    def test_only_the_rules_cohort_counts(self) -> None:
        # One campaign spans editions: an invite to last year's cohort is not this one's.
        last_year = Cohort.objects.create(slug="de-zoomcamp-2026", title="DE Zoomcamp 2026")
        CourseRegistration.objects.filter(pk__in=[row.pk for row in self.invite(2)]).update(
            course=last_year
        )
        self.assertEqual(self.count(), 0)
        self.invite(1)
        self.assertEqual(self.count(), 1)

    def test_self_referrals_never_count(self) -> None:
        _registration(
            self.campaign, "second-address@example.com", user=self.learner, referred_by=self.inviter
        )
        self.assertEqual(self.count(), 0)

    def test_the_invite_link_shows_the_same_count(self) -> None:
        self.invite(2)
        self.invite(1, confirmed=False)
        link = invite_link_for_campaign(self.learner, self.campaign)
        assert link is not None
        self.assertEqual(link.joined_count, 2)
        self.assertEqual(link.joined_count, self.count())


class MayRegisterTests(ReferralGateBase):
    def test_threshold_zero_two_three(self) -> None:
        self.assertFalse(may_register(self.learner, self.event))
        self.invite(2)
        self.assertFalse(may_register(self.learner, self.event))
        self.invite(1)
        self.assertTrue(may_register(self.learner, self.event))

    def test_signed_out_never_qualifies(self) -> None:
        from django.contrib.auth.models import AnonymousUser

        self.invite(3)
        self.assertFalse(may_register(AnonymousUser(), self.event))
        self.assertFalse(may_register(None, self.event))

    def test_an_unconfirmed_own_registration_cannot_invite(self) -> None:
        self.inviter.email_confirmed = False
        self.inviter.save(update_fields=["email_confirmed"])
        self.invite(3)
        self.assertFalse(may_register(self.learner, self.event))

    def test_an_open_event_lets_anyone_register(self) -> None:
        self.config.registration_rule = RegistrationRule.OPEN
        self.config.referral_campaign = None
        self.config.referral_cohort = None
        self.config.referral_threshold = None
        self.config.save()
        self.event.refresh_from_db()
        self.assertIsNone(referral_rule(self.event))
        self.assertTrue(may_register(None, self.event))


class GatedRegisterPostTests(ReferralGateBase):
    def test_signed_out_email_form_is_refused(self) -> None:
        response = Client().post(
            self.register_url, {"email": "friend@example.com", "newsletter_consent": "on"}
        )
        self.assertEqual(response["Location"], f"{self.page}?registered=sign_in_required")
        self.assertFalse(Seat.objects.filter(event=self.event).exists())

    def test_below_threshold_is_refused_without_a_seat(self) -> None:
        self.invite(2)
        response = self.signed_in().post(self.register_url, {"newsletter_consent": "on"})
        self.assertEqual(response["Location"], f"{self.page}?registered=not_eligible")
        self.assertIsNone(self.seat())

    def test_an_alternate_email_never_borrows_another_members_eligibility(self) -> None:
        eligible = User.objects.create_user(
            username="eligible", email="eligible@example.com", password="x"
        )
        own = _registration(self.campaign, "eligible@example.com", user=eligible)
        for index in range(3):
            _registration(self.campaign, f"e{index}@example.com", referred_by=own)
        response = self.signed_in().post(
            self.register_url, {"email": "eligible@example.com", "newsletter_consent": "on"}
        )
        self.assertEqual(response["Location"], f"{self.page}?registered=not_eligible")
        self.assertFalse(Seat.objects.filter(event=self.event).exists())

    def test_at_threshold_registers_with_the_account_address(self) -> None:
        from django.utils import timezone

        from courses.models.email_verification import EmailVerification

        EmailVerification.objects.create(
            email_normalized="learner@example.com", confirmed_at=timezone.now()
        )
        self.invite(3)
        response = self.signed_in().post(
            self.register_url, {"email": "other@example.com", "newsletter_consent": "on"}
        )
        self.assertEqual(response["Location"], f"{self.page}?registered=ok")
        seat = self.seat()
        assert seat is not None
        self.assertEqual(seat.status, Seat.Status.CONFIRMED)
        self.assertEqual(seat.user_id, self.learner.pk)
        self.assertIsNone(self.seat("other@example.com"))

    def test_a_cancelled_seat_stays_cancelled_below_threshold(self) -> None:
        Seat.objects.create(
            event=self.event,
            user=self.learner,
            original_email="learner@example.com",
            normalized_email="learner@example.com",
            status=Seat.Status.CANCELLED,
        )
        self.signed_in().post(self.register_url, {"newsletter_consent": "on"})
        seat = self.seat()
        assert seat is not None
        self.assertEqual(seat.status, Seat.Status.CANCELLED)

    def test_a_pending_email_seat_is_not_confirmed_by_its_link(self) -> None:
        from community_base.events.tokens import generate_registration_token

        seat = Seat.objects.create(
            event=self.event,
            original_email="friend@example.com",
            normalized_email="friend@example.com",
            status=Seat.Status.PENDING_VERIFICATION,
        )
        token = generate_registration_token(seat, action="verify")
        response = Client().get("/events/registration/verify", {"token": token})
        self.assertEqual(response["Location"], f"{self.page}?registered=not_eligible")
        seat.refresh_from_db()
        self.assertEqual(seat.status, Seat.Status.PENDING_VERIFICATION)


def _card(body: str) -> str:
    """The registration row's markup, up to its script."""

    start = body.index('aria-label="Registration"')
    return body[start : body.index("<script>", start)]


class GatedDetailPageTests(ReferralGateBase):
    def get(self, client: Client | None = None) -> str:
        response = (client or Client()).get(self.page)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_signed_out_sees_the_rule_and_only_log_in(self) -> None:
        body = self.get()
        self.assertIn("CDC with Postgres and Debezium", body)
        self.assertIn('data-testid="event-registration-rule"', body)
        self.assertIn("Registration opens once 3 friends you invite", body)
        self.assertIn("Data Engineering Zoomcamp 2027", body)
        self.assertIn("Log in to register", body)
        self.assertEqual(_card(body).count("cta-primary"), 1)
        self.assertNotIn('id="event-register-email-form"', body)
        self.assertNotIn("event-referral-progress", body)

    def test_below_threshold_sees_progress_and_their_invite_link(self) -> None:
        self.invite(2)
        self.invite(1, confirmed=False)
        body = self.get(self.signed_in())
        self.assertIn("2 of 3 confirmed", body)
        self.assertIn('aria-valuenow="2"', body)
        self.assertIn(f"?ref={invite_code_for(self.learner)}", body)
        self.assertIn("2 people have confirmed a registration through it so far.", body)
        card = _card(body)
        self.assertEqual(card.count("cta-primary"), 1)
        self.assertRegex(card, r'cta-primary interactive-lift"\s+data-invite-copy')
        self.assertNotIn(">Register</button>", body)

    def test_ineligible_without_a_link_is_sent_to_course_registration(self) -> None:
        stranger = User.objects.create_user(
            username="stranger", email="stranger@example.com", password="x"
        )
        body = self.get(self.signed_in(stranger))
        self.assertIn("0 of 3 confirmed", body)
        self.assertIn("Register for the course", body)
        self.assertIn('href="/courses/de-zoomcamp"', body)
        self.assertEqual(_card(body).count("cta-primary"), 1)
        self.assertNotIn("data-invite-copy", body)
        self.assertNotIn(">Register</button>", body)

    def test_at_threshold_sees_the_standard_register_action(self) -> None:
        self.invite(3)
        body = self.get(self.signed_in())
        self.assertIn("3 of 3 confirmed", body)
        self.assertIn(">Register</button>", body)
        # One visible primary action on the card: the Register trigger.  The
        # modal's own submit (1712262c) shows only once the dialog is open.
        card = _card(body)
        self.assertIn("<dialog", card)
        self.assertEqual(
            re.sub(r"<dialog\b.*?</dialog>", "", card, flags=re.S).count("cta-primary"), 1
        )
        self.assertNotIn("data-invite-copy", body)

    def test_a_registered_member_keeps_their_registered_state(self) -> None:
        Seat.objects.create(
            event=self.event,
            user=self.learner,
            original_email="learner@example.com",
            normalized_email="learner@example.com",
            status=Seat.Status.CONFIRMED,
        )
        body = self.get(self.signed_in())
        self.assertIn("You're registered for this event.", body)
        self.assertNotIn("event-referral-progress", body)

    def test_an_ordinary_event_is_unchanged(self) -> None:
        self.config.registration_rule = RegistrationRule.OPEN
        self.config.referral_campaign = None
        self.config.referral_cohort = None
        self.config.referral_threshold = None
        self.config.save()
        body = self.get()
        self.assertNotIn("event-registration-rule", body)
        self.assertIn('id="event-register-email-form"', body)
        response = Client().post(
            self.register_url, {"email": "friend@example.com", "newsletter_consent": "on"}
        )
        # An open event's email form holds a pending seat at once (t4430u):
        # no questionnaire, the seat's own verification email confirms it.
        self.assertNotIn("registered=ok", response["Location"])
        seat = self.seat("friend@example.com")
        self.assertIsNotNone(seat)
        assert seat is not None
        self.assertEqual(seat.status, Seat.Status.PENDING_VERIFICATION)


class OtherEntryPointTests(ReferralGateBase):
    def test_a_course_signup_never_auto_seats_a_gated_event(self) -> None:
        self.invite(3)
        self.assertFalse(event_accepts_signup_seat(self.event, self.learner))
        self.config.registration_rule = RegistrationRule.OPEN
        self.config.referral_campaign = None
        self.config.referral_cohort = None
        self.config.referral_threshold = None
        self.config.save()
        self.event = Event.objects.get(pk=self.event.pk)
        self.assertTrue(event_accepts_signup_seat(self.event, self.learner))

    def test_staff_set_and_clear_the_rule_through_the_admin_service(self) -> None:
        self.config.registration_rule = RegistrationRule.OPEN
        self.config.referral_campaign = None
        self.config.referral_cohort = None
        self.config.referral_threshold = None
        self.config.save()
        create_speaker({"short": "test-speaker", "name": "Test Speaker"})
        result = update_event(
            {
                # Every edit must leave a type and a speaker; this fixture had neither.
                "type": "workshop",
                "speakers": ["test-speaker"],
                "registration_rule": "course_referrals",
                "referral_campaign": "de-zoomcamp-2027",
                "referral_threshold": 3,
            },
            event_id=self.event.public_id,
        )["event"]
        self.assertEqual(result["registration_rule"], "course_referrals")
        self.assertEqual(result["referral_campaign"], "de-zoomcamp-2027")
        # The cohort defaults to the edition the campaign promotes, and is stored.
        self.assertEqual(result["referral_cohort"], "de-zoomcamp-2027")
        self.assertEqual(result["referral_threshold"], 3)
        result = update_event({"registration_rule": "open"}, event_id=self.event.public_id)["event"]
        self.assertEqual(result["registration_rule"], "open")
        self.config.refresh_from_db()
        self.assertIsNone(self.config.referral_campaign_id)

    def test_staff_input_is_validated(self) -> None:
        for payload, code in (
            ({"registration_rule": "invite_only"}, "invalid_registration_rule"),
            ({"referral_threshold": 0}, "referral_threshold_required"),
            ({"referral_campaign": "nope"}, "unknown_referral_campaign"),
            ({"referral_cohort": "nope"}, "unknown_referral_cohort"),
        ):
            with self.subTest(code=code), self.assertRaises(EventAdminError) as caught:
                update_event(payload, event_id=self.event.public_id)
            self.assertEqual(caught.exception.code, code)
