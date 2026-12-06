from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from courses.models import (
    Cohort,
    CourseRegistration,
    Homework,
    HomeworkState,
    RegistrationCampaign,
)
from courses.models.learner_profile import LearnerProfile


# These suites predate the §8.3 sign-in gate and describe the anonymous
# registration contract the gate's revert lever restores: the newsletter
# consent rulings in ``test_registration_campaigns`` are pinned against an
# anonymous POST and must keep exercising exactly that path.  The gate's own
# behaviour is covered by ``courses/tests/test_registration_account_gate.py``,
# which turns the setting back on.  They also run with the standalone campaign
# page as the registration page (``REGISTRATION_ON_COURSE_PAGE`` off); the
# course-page flow is ``courses/tests/test_registration_flow.py``.
@override_settings(REGISTRATION_REQUIRES_ACCOUNT=False, REGISTRATION_ON_COURSE_PAGE=False)
class RegistrationCampaignBase(TestCase):
    def setUp(self):
        # Registration UI tests must not depend on external DNS (mirror
        # of CMP c2f7d87): MX lookups are stubbed good by default;
        # individual tests override with NXDOMAIN/NoAnswer/timeout cases.
        from types import SimpleNamespace
        from unittest.mock import patch

        mx = patch(
            "courses.email_validation._mx_records_for_domain",
            return_value=[
                SimpleNamespace(exchange="mx.example.net.", preference=10)
            ],
        )
        mx.start()
        self.addCleanup(mx.stop)
        self.client = Client()
        self.course = Cohort.objects.create(
            slug="llm-zoomcamp-2026",
            title="LLM Zoomcamp 2026",
            description="LLM course",
        )
        self.campaign = RegistrationCampaign.objects.create(
            slug="llm-zoomcamp",
            title="LLM Zoomcamp",
            edition_label="2026 cohort",
            current_course=self.course,
            marketing_markdown="## Learn LLMs\n\nBuild useful apps.",
        )

    def registration_payload(self, email="Student@Example.com"):
        return {
            "email": email,
            "name": "Student One",
            "country": "Germany",
            "role": CourseRegistration.Role.DATA_ENGINEER,
            "comment": "Looking forward to it",
            "accepted_newsletter": "on",
        }

    def campaign_url(self):
        return reverse(
            "registration_campaign",
            kwargs={"campaign_slug": self.campaign.slug},
        )

    def course_url(self):
        return reverse(
            "cohort",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
            },
        )

    def create_signed_user(self):
        user = User.objects.create_user(
            username="signed",
            email="signed@example.com",
            password="test",
        )
        LearnerProfile.objects.update_or_create(
            user=user,
            defaults={
                "certificate_name": "Signed Student",
                "country": "Canada",
                "region": "North America",
                "registration_role": CourseRegistration.Role.DATA_SCIENTIST,
                # A member who already passed the learner-profile gate.
                "profile_confirmed_at": timezone.now(),
            },
        )
        return user

    def create_signed_blank_user(self):
        user = User.objects.create_user(
            username="signed-blank",
            email="signed-blank@example.com",
            password="test",
        )
        LearnerProfile.objects.update_or_create(
            user=user,
            defaults={
                "certificate_name": "Existing Name",
                "country": "Canada",
                "region": "North America",
                "registration_role": CourseRegistration.Role.DATA_SCIENTIST,
                # A member who already passed the learner-profile gate.
                "profile_confirmed_at": timezone.now(),
            },
        )
        return user

    def updated_account_payload(self):
        payload = self.registration_payload(email="other@example.com")
        payload["name"] = "Updated Certificate Name"
        payload["country"] = "Germany"
        payload["role"] = CourseRegistration.Role.DATA_ENGINEER
        return payload

    def blank_optional_logged_in_payload(self):
        return {
            "email": "ignored@example.com",
            "accepted_newsletter": "on",
        }

    def assert_signed_profile_shown(self, response):
        # One click: the member's name and account email as text, nothing
        # person-level asked again.
        self.assertContains(response, "Signed Student")
        self.assertContains(response, "signed@example.com")
        self.assertNotContains(response, 'name="name"')
        self.assertNotContains(response, 'name="country"')

    def assert_logged_in_registration(self, registration, user):
        self.assertEqual(registration.email_normalized, "signed@example.com")
        self.assertEqual(registration.user, user)

    def assert_signed_profile_unchanged(self, user):
        profile = LearnerProfile.objects.get(user=user)
        self.assertEqual(profile.certificate_name, "Signed Student")
        self.assertEqual(profile.country, "Canada")
        self.assertEqual(
            profile.registration_role,
            CourseRegistration.Role.DATA_SCIENTIST,
        )

    def assert_blank_logged_in_registration(self, registration, user):
        self.assertEqual(
            registration.email_normalized, "signed-blank@example.com"
        )
        # The profile answers the person fields the payload left out.
        self.assertEqual(registration.name, "Existing Name")
        self.assertEqual(registration.country, "Canada")
        self.assertEqual(registration.region, "North America")
        self.assertEqual(registration.role, CourseRegistration.Role.DATA_SCIENTIST)
        self.assertEqual(registration.user, user)

    def assert_signed_blank_profile_unchanged(self, user):
        profile = LearnerProfile.objects.get(user=user)
        self.assertEqual(profile.certificate_name, "Existing Name")
        self.assertEqual(profile.country, "Canada")
        self.assertEqual(profile.region, "North America")
        self.assertEqual(
            profile.registration_role,
            CourseRegistration.Role.DATA_SCIENTIST,
        )

    def create_registered_course_user(self):
        from django.utils import timezone as _tz

        user = User.objects.create_user(
            username="registered",
            email="registered@example.com",
            password="test",
        )
        CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.course,
            user=user,
            email=user.email,
            name="Registered Student",
            country="Germany",
            region="Europe",
            role=CourseRegistration.Role.DATA_ENGINEER,
            accepted_newsletter=True,
            email_confirmed=True,
            email_confirmation_confirmed_at=_tz.now(),
        )
        return user

    def create_intro_homework(self):
        due_date = timezone.now()
        return Homework.objects.create(
            course=self.course,
            slug="intro",
            title="Intro",
            description="",
            due_date=due_date,
            state=HomeworkState.OPEN.value,
        )
