"""MediaGen's next-edition and teach-out mail (intake 86d65727).

Owner instruction: "for mediagen - let's let people join before the project
starts".  Applications stay open; this only corrects, ahead of the cutoff,
the mail a MediaGen sign-up gets once ``stop_registration`` has cleared the
campaign's cohort.  The historical ``requires_approval`` policy stays, so
the generic templates would call that sign-up an application under review
and a self-paced start a gap between cohorts.

Every case is a fake fixture rendered by the native SES renderer (HTML and
plain text): a delivery row is written, nothing is transported.
"""

from __future__ import annotations

from datetime import timedelta

from allauth.account.models import EmailAddress
from community_base.mail.backends.ses_local import render_delivery
from community_base.mail.models import EmailDelivery
from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import User
from course_management.package_mail import send_registration_confirmation_mail
from courses.genmedia_policy import CAMPAIGN_SLUG
from courses.models import Cohort, Course, CourseRegistration, RegistrationCampaign
from courses.models.cohort import DeliveryMode
from courses.models.learner_profile import LearnerProfile
from courses.registration_confirmation import issue_confirmation_token
from courses.services import email_verification, self_paced
from courses.services import registration_flow as flow
from courses.services.registration_campaigns import stop_registration
from onboarding.registry import get_handler

PENDING = "course-registration-pending"
CONFIRMATION = "course-registration-confirmation"
REGISTERED = "course-registered"
SELF_PACED = "course-registered-self-paced"
ONBOARDING_VERIFY = "onboarding-verify"

#: Wording that promises what a next-edition sign-up is not: a review, a
#: seat in a cohort, a date, a place in it.
PROMISES = (
    "application",
    "apply for",
    "Confirm and apply",
    "reserve a seat",
    "reviewed",
    "starts ",
    "No live cohort is running",
    "we'll move you into it",
)


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=True)
class MediaGenMailBase(TestCase):
    slug = CAMPAIGN_SLUG
    title = "Production AI Agents for Generative Media"

    def setUp(self):
        today = timezone.localdate()
        self.family = Course.objects.create(slug=self.slug, title=self.title)
        self.live = Cohort.objects.create(
            course=self.family,
            slug=f"{self.slug}-2026",
            identifier="2026",
            title=f"{self.title} 2026",
            description="x",
            year=2026,
            start_date=today - timedelta(days=30),
            end_date=today + timedelta(days=30),
        )
        self.self_paced = Cohort.objects.create(
            course=self.family,
            slug=f"{self.slug}-self-paced",
            identifier="self-paced",
            title=f"{self.title} self-paced",
            description="x",
            year=2025,
            delivery_mode=DeliveryMode.SELF_PACED,
        )
        self.campaign = RegistrationCampaign.objects.create(
            slug=self.slug,
            title=self.title,
            current_course=self.live,
            is_active=True,
            requires_approval=True,
        )

    def close_registration(self):
        with self.captureOnCommitCallbacks(execute=True):
            stop_registration(self.campaign, actor_ref="system:test")
        self.campaign.refresh_from_db()
        self.assertIsNone(self.campaign.current_course_id)
        self.assertTrue(self.campaign.requires_approval)

    def member(self, email, *, confirmed=True):
        account = User.objects.create_user(username=email, email=email, password="pw")
        EmailAddress.objects.create(user=account, email=email, verified=confirmed, primary=True)
        LearnerProfile.objects.update_or_create(
            user=account,
            defaults={
                "certificate_name": "Member Person",
                "country": "Canada",
                "region": "North America",
                "registration_role": CourseRegistration.Role.DATA_SCIENTIST,
                "profile_confirmed_at": timezone.now() - timedelta(days=1),
            },
        )
        if confirmed:
            # An address confirmed before registers confirmed at once.
            email_verification.confirm_address(email, method="registration_link")
        return account

    def start_self_paced(self, account, *, intent, rollover=True):
        with self.captureOnCommitCallbacks(execute=True):
            return self_paced.start_self_paced(
                account, self.campaign, intent=intent, rollover=rollover
            )

    def pending_sign_up(self, email):
        with self.captureOnCommitCallbacks(execute=True):
            flow.start_pending_registration(self.campaign, email, {"name": "New Person"})

    def confirmed_application(self, account, email):
        """A confirmed address registering the way an emailed link does."""
        with transaction.atomic(), self.captureOnCommitCallbacks(execute=True):
            email_verification.lock_address(email)
            return flow.register_confirmed_address(
                self.campaign,
                account,
                email=email,
                payload={},
                now=timezone.now(),
                overwrite_profile=False,
            ).registration

    def member_confirmation(self, account, email):
        """The unverified member's "confirm your registration" email."""
        registration = CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.campaign.current_course,
            user=account,
            email=email,
            name="Member Person",
            status=CourseRegistration.Status.PENDING,
        )
        issue_confirmation_token(registration)
        with self.captureOnCommitCallbacks(execute=True):
            send_registration_confirmation_mail(registration)
        return registration

    def render(self, template_key, email):
        """The one delivery to ``email``, rendered natively: no transport."""
        delivery = EmailDelivery.objects.get(template_key=template_key, recipient_email=email)
        rendered = render_delivery(delivery, delivery.context_data)
        self.assertIn("DataTalks.Club", rendered.html)
        return delivery, rendered

    @staticmethod
    def both_parts(rendered):
        """HTML and plain text, soft line breaks joined (the source wraps lines)."""
        return (" ".join(rendered.html.split()), " ".join(rendered.plain_text.split()))

    def action_title(self):
        """The onboarding engine's name for the action: its verification mail."""
        handler = get_handler("course")
        assert handler is not None
        return handler.describe({"campaign": self.slug})

    def assert_both_parts(self, rendered, *present, absent=()):
        for part in self.both_parts(rendered):
            for text in present:
                self.assertIn(text, part)
            for text in (*absent, *PROMISES, "{{", "{%"):
                self.assertNotIn(text, part)

    def assert_wording(self, rendered, *present):
        """Unchanged wording, in both parts."""
        for part in self.both_parts(rendered):
            for text in present:
                self.assertIn(text, part)


class NotifyOnlyTests(MediaGenMailBase):
    def setUp(self):
        super().setUp()
        self.close_registration()

    def test_pending_sign_up_describes_next_edition_interest(self):
        self.pending_sign_up("new.person@example.com")

        delivery, rendered = self.render(PENDING, "new.person@example.com")
        # The historical policy is untouched; the mail follows the status.
        self.assertTrue(delivery.context_data["requires_approval"])
        self.assertIs(delivery.context_data["notify_only"], True)
        self.assertEqual(delivery.context_data["start_date"], "")
        self.assertEqual(rendered.subject, f"Confirm your email for {self.title}")
        self.assert_both_parts(
            rendered,
            "signing up to hear about the next cohort of",
            self.title,
            "Confirm your email",
        )

    def test_confirmed_sign_up_describes_next_edition_interest(self):
        account = self.member("member@example.com")
        registration = self.start_self_paced(account, intent=self_paced.INTENT_NOTIFY)

        self.assertIsNone(registration.course)
        self.assertEqual(registration.status, CourseRegistration.Status.PENDING)
        delivery, rendered = self.render(REGISTERED, "member@example.com")
        self.assertTrue(delivery.context_data["requires_approval"])
        self.assertIs(delivery.context_data["notify_only"], True)
        self.assertEqual(delivery.context_data["start_date"], "")
        self.assert_both_parts(
            rendered,
            "your email is confirmed",
            "You asked to hear about the next cohort of",
            self.title,
            "Join DataTalks.Club Slack",
        )

    def test_unverified_members_confirmation_describes_next_edition_interest(self):
        account = self.member("member@example.com", confirmed=False)
        registration = CourseRegistration.objects.create(
            campaign=self.campaign,
            user=account,
            email=account.email,
            name="Member Person",
            status=CourseRegistration.Status.PENDING,
        )
        issue_confirmation_token(registration)
        with self.captureOnCommitCallbacks(execute=True):
            send_registration_confirmation_mail(registration)

        delivery, rendered = self.render(CONFIRMATION, "member@example.com")
        self.assertIs(delivery.context_data["notify_only"], True)
        self.assert_both_parts(
            rendered,
            "asking to hear about the next cohort of",
            "confirm your email address",
        )

    def test_a_registration_still_on_a_cohort_is_an_application(self):
        # A mail job that runs after the cutoff for an application made
        # before it must not turn that application into next-edition interest.
        registration = CourseRegistration(campaign=self.campaign, course=self.live)
        self.assertFalse(flow.notify_only_sign_up(self.campaign, registration))

    def test_the_visitors_verification_mail_names_the_next_cohort(self):
        # The onboarding engine's one verification mail is the new visitor's
        # main path; its action title is the course handler's description.
        title = self.action_title()
        self.assertEqual(title, f"hear about the next cohort of {self.title}")
        rendered = render_delivery(
            EmailDelivery(template_key=ONBOARDING_VERIFY, recipient_email="new.person@example.com"),
            {
                "action_title": title,
                "confirm_url": "https://datatalks.club/onboarding/confirm/SYNTHETIC/",
            },
        )
        self.assert_both_parts(
            rendered,
            "confirm your email address to hear about the next cohort of",
            self.title,
        )


class TeachOutTests(MediaGenMailBase):
    def setUp(self):
        super().setUp()
        self.close_registration()

    def test_self_paced_beside_a_running_cohort_says_how_to_begin(self):
        account = self.member("member@example.com")
        registration = self.start_self_paced(account, intent=self_paced.INTENT_SELF_PACED)

        enrollment = self_paced.self_paced_enrollment(registration)
        assert enrollment is not None
        self.assertEqual(enrollment.course, self.self_paced)
        delivery, rendered = self.render(SELF_PACED, "member@example.com")
        self.assertIs(delivery.context_data["teach_out"], True)
        self.assertTrue(delivery.context_data["rollover"])
        self.assert_both_parts(
            rendered,
            "is already running and closed to new registrations",
            "Start module 1",
            "practice only",
            "You also asked to be enrolled in the next cohort",
        )

    def test_without_the_next_cohort_box_it_says_so(self):
        account = self.member("member@example.com")
        self.start_self_paced(account, intent=self_paced.INTENT_SELF_PACED, rollover=False)

        delivery, rendered = self.render(SELF_PACED, "member@example.com")
        self.assertIs(delivery.context_data["teach_out"], True)
        self.assertFalse(delivery.context_data["rollover"])
        self.assert_both_parts(
            rendered,
            "closed to new registrations",
            "Start module 1",
            "We won't move you into the next cohort",
        )

    def test_teach_out_ends_with_the_cohort(self):
        self.assertTrue(self_paced.is_teaching_out(self.campaign))
        Cohort.objects.filter(pk=self.live.pk).update(finished=True)
        self.assertFalse(self_paced.is_teaching_out(self.campaign))
        Cohort.objects.filter(pk=self.live.pk).update(finished=False, end_date=None)
        self.assertTrue(self_paced.is_teaching_out(self.campaign))
        Cohort.objects.filter(pk=self.live.pk).update(
            end_date=timezone.localdate() - timedelta(days=1)
        )
        self.assertFalse(self_paced.is_teaching_out(self.campaign))


class DormantWhileApplicationsAreOpenTests(MediaGenMailBase):
    """Today's MediaGen: applications are open and their mail is unchanged."""

    def test_an_applicants_verification_mail_still_names_the_application(self):
        self.assertEqual(self.action_title(), f"apply for {self.title}")

    def test_pending_application_is_still_an_application(self):
        self.pending_sign_up("applicant@example.com")

        delivery, rendered = self.render(PENDING, "applicant@example.com")
        self.assertIs(delivery.context_data["notify_only"], False)
        starts_on = self.live.start_date
        assert starts_on is not None
        started = f"{starts_on:%B {starts_on.day}, %Y}"
        self.assertEqual(delivery.context_data["start_date"], started)
        self.assert_wording(
            rendered, "your application for", "Confirm and apply", f"(starts {started}"
        )

    def test_confirmed_application_is_still_an_application(self):
        account = self.member("member@example.com")
        self.confirmed_application(account, "member@example.com")

        delivery, rendered = self.render(REGISTERED, "member@example.com")
        self.assertIs(delivery.context_data["notify_only"], False)
        # The application branch never printed a date; the context keeps it.
        self.assertTrue(delivery.context_data["start_date"])
        self.assert_wording(rendered, "your application for", "submitting does not reserve a seat")

    def test_unverified_applicants_confirmation_still_waits_for_review(self):
        account = self.member("member@example.com", confirmed=False)
        self.member_confirmation(account, "member@example.com")

        delivery, rendered = self.render(CONFIRMATION, "member@example.com")
        self.assertIs(delivery.context_data["notify_only"], False)
        self.assert_wording(rendered, "wait for review", "complete your registration")


class AnotherCourseTests(MediaGenMailBase):
    """Another application course in the same closed state keeps its wording."""

    slug = "flow-zoomcamp"
    title = "Flow Zoomcamp"

    def setUp(self):
        super().setUp()
        self.close_registration()

    def test_closed_registration_mail_keeps_the_application_wording(self):
        self.assertFalse(flow.notify_only_sign_up(self.campaign))
        self.assertEqual(self.action_title(), f"apply for {self.title}")
        self.pending_sign_up("new.person@example.com")
        account = self.member("member@example.com")
        self.start_self_paced(account, intent=self_paced.INTENT_NOTIFY)

        for template_key in (PENDING, REGISTERED):
            with self.subTest(template_key=template_key):
                delivery = EmailDelivery.objects.get(template_key=template_key)
                self.assertIs(delivery.context_data["notify_only"], False)
        _pending, pending = self.render(PENDING, "new.person@example.com")
        self.assert_wording(pending, "your application for", "Confirm and apply")
        _registered, registered = self.render(REGISTERED, "member@example.com")
        self.assert_wording(
            registered, "your application for", "submitting does not reserve a seat"
        )

    def test_self_paced_welcome_keeps_its_between_cohorts_wording(self):
        account = self.member("member@example.com")
        self.start_self_paced(account, intent=self_paced.INTENT_SELF_PACED)

        self.assertFalse(self_paced.is_teaching_out(self.campaign))
        delivery, rendered = self.render(SELF_PACED, "member@example.com")
        self.assertIs(delivery.context_data["teach_out"], False)
        self.assert_wording(
            rendered,
            "No live cohort is running right now",
            "we'll move you into it",
            "practice only until a live cohort starts",
        )
        for part in self.both_parts(rendered):
            self.assertNotIn("closed to new registrations", part)
