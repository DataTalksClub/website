"""A signed-in applicant sees their application's real state, separate from enrollment.

Learner report (intake 73dffed9): the old platform said "application pending
review"; the new one only said "registered", and the course was missing from the
member's course overview.  ``CourseRegistration.status`` (pending / approved /
rejected) and ``Enrollment`` are separate records, and an approval gate lives on
either the campaign (``requires_approval``) or the cohort
(``requires_registration_approval``).  These tests pin, on the rendered pages:

* the family landing and cohort page name the application state -- under
  review, accepted (not yet enrolled), not accepted -- and an enrollment
  separately, whichever of the two flags gates the offer;
* the member home lists a pending application under "Your courses" as an
  application, never as a course card, even without a bound cohort;
* open campaigns, imported historical rows (status left at its pending
  default on a non-approval campaign) and closed or retargeted campaigns keep
  the old wording;
* eligibility is untouched: a pending applicant still cannot enroll.
"""

from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from courses.models import Course, CourseRegistration, Enrollment, RegistrationCampaign
from courses.registration_wall import registration_wall_blocks_user
from test_support.course_catalog import make_cohort

PENDING = CourseRegistration.Status.PENDING
APPROVED = CourseRegistration.Status.APPROVED
REJECTED = CourseRegistration.Status.REJECTED


class ApplicationStatusFixture(TestCase):
    def setUp(self):
        today = timezone.localdate()
        self.family = Course.objects.create(
            slug="genmedia-agents",
            title="Generative Media Agents",
            github_repo_url="https://github.com/example/genmedia-agents",
        )
        self.cohort = make_cohort(self.family, 2026, start_date=today + timedelta(days=20))
        self.campaign = RegistrationCampaign.objects.create(
            slug="genmedia-agents",
            title="Generative Media Agents",
            current_course=self.cohort,
            requires_approval=True,
        )
        self.user = get_user_model().objects.create_user(
            username="applicant", email="applicant@example.invalid"
        )
        self.family_url = reverse("course_family", args=[self.family.slug])
        self.cohort_url = reverse("cohort", args=[self.family.slug, self.cohort.identifier])

    def gate_cohort(self):
        self.cohort.requires_registration_approval = True
        self.cohort.save(update_fields=["requires_registration_approval"])

    def apply(self, status=PENDING, *, campaign=None, course="default", confirmed=True):
        registration = CourseRegistration.objects.create(
            campaign=campaign or self.campaign,
            email=self.user.email,
            user=self.user,
            name="Applicant",
            country="DE",
            region="Europe",
            status=status,
            email_confirmed=confirmed,
        )
        if course != "default":
            CourseRegistration.objects.filter(pk=registration.pk).update(course=course)
            registration.refresh_from_db()
        return registration

    def hero(self, response) -> str:
        body = response.content.decode()
        start = body.index('class="registration-hero-actions"')
        return body[start : body.index('class="course-hero-art"', start)]

    def family_card(self, response) -> str:
        body = response.content.decode()
        start = body.index('class="featured-actions family-card-actions"')
        return body[start : body.index("</article>", start)]


class FamilyLandingApplicationStatusTests(ApplicationStatusFixture):
    def test_pending_behind_a_gated_cohort_says_under_review_in_the_hero(self):
        self.gate_cohort()
        self.apply(PENDING)
        self.client.force_login(self.user)

        response = self.client.get(self.family_url)
        hero = self.hero(response)

        self.assertIn("Your application for the 2026 cohort is under review", hero)
        self.assertNotIn("registered for", hero)
        self.assertNotIn("Apply for this course", hero)
        # The card keeps its fuller explanation, and no second apply button.
        self.assertContains(response, "Application pending review")
        self.assertNotContains(response, "Apply for this course")

    def test_pending_on_an_approval_campaign_whose_cohort_is_not_flagged_is_not_registered(self):
        # The campaign asks for approval but the promoted cohort carries no
        # wall flag (a campaign set up after the 0028 backfill).
        self.apply(PENDING)
        self.client.force_login(self.user)

        response = self.client.get(self.family_url)

        self.assertIn("Your application for the 2026 cohort is under review", self.hero(response))
        self.assertIn(
            "Your application for the 2026 cohort is under review", self.family_card(response)
        )
        self.assertNotContains(response, "You&#x27;re registered")

    def test_pending_unbound_application_for_an_unannounced_cohort_is_under_review(self):
        # An approval campaign collecting applications before it promotes an
        # edition: the row has no cohort, the family's upcoming cohort names
        # the campaign in its registration_url.
        self.campaign.current_course = None
        self.campaign.save(update_fields=["current_course"])
        self.cohort.registration_url = (
            f"https://courses.datatalks.club/register/{self.campaign.slug}/"
        )
        self.cohort.save(update_fields=["registration_url"])
        self.apply(PENDING, course=None)
        self.client.force_login(self.user)

        hero = self.hero(self.client.get(self.family_url))

        self.assertIn("Your application for the 2026 cohort is under review", hero)
        self.assertNotIn("registered for", hero)

    def test_rejected_says_not_accepted(self):
        self.gate_cohort()
        self.apply(REJECTED)
        self.client.force_login(self.user)

        response = self.client.get(self.family_url)

        self.assertIn("Your application for the 2026 cohort was not accepted", self.hero(response))
        self.assertNotContains(response, "Apply for this course")

    def test_approved_without_enrollment_says_accepted_and_not_enrolled(self):
        self.gate_cohort()
        self.apply(APPROVED)
        self.client.force_login(self.user)

        hero = self.hero(self.client.get(self.family_url))

        self.assertIn("Application accepted for the 2026 cohort · not enrolled yet", hero)
        self.assertNotIn("registered for", hero)
        self.assertIn("Course materials", hero)

    def test_approved_and_enrolled_says_enrolled(self):
        self.gate_cohort()
        self.apply(APPROVED)
        Enrollment.objects.create(student=self.user, course=self.cohort)
        self.client.force_login(self.user)

        hero = self.hero(self.client.get(self.family_url))

        self.assertIn("You&#x27;re enrolled in the 2026 cohort", hero)
        self.assertNotIn("not enrolled", hero)

    def test_approved_and_enrolled_in_a_running_cohort_continues(self):
        today = timezone.localdate()
        self.cohort.start_date = today - timedelta(days=10)
        self.cohort.end_date = today + timedelta(days=30)
        self.cohort.save(update_fields=["start_date", "end_date"])
        self.gate_cohort()
        self.apply(APPROVED)
        Enrollment.objects.create(student=self.user, course=self.cohort)
        self.client.force_login(self.user)

        hero = self.hero(self.client.get(self.family_url))

        self.assertIn("Continue in the 2026 cohort", hero)

    def test_open_campaign_keeps_registered_even_with_a_legacy_pending_status(self):
        # Imported historical rows keep the column's pending default on a
        # campaign that never asked for approval: that is a registration.
        self.campaign.requires_approval = False
        self.campaign.save(update_fields=["requires_approval"])
        self.apply(PENDING)
        self.client.force_login(self.user)

        response = self.client.get(self.family_url)

        self.assertIn("You&#x27;re registered for the 2026 cohort", self.hero(response))
        self.assertNotContains(response, "under review")

    def test_anonymous_reader_still_gets_the_apply_button(self):
        self.gate_cohort()

        response = self.client.get(self.family_url)

        self.assertContains(response, "Apply for this course")
        self.assertNotContains(response, "under review")


class CohortPageApplicationStatusTests(ApplicationStatusFixture):
    def test_approved_without_enrollment_is_not_called_registered(self):
        self.gate_cohort()
        self.apply(APPROVED)
        self.client.force_login(self.user)

        response = self.client.get(self.cohort_url)

        self.assertContains(response, "Your application is accepted")
        self.assertContains(response, "not enrolled yet")
        self.assertNotContains(response, "You are registered")

    def test_pending_on_an_unflagged_cohort_is_not_called_registered(self):
        self.apply(PENDING)
        self.client.force_login(self.user)

        response = self.client.get(self.cohort_url)

        self.assertContains(response, "Application pending review")
        self.assertNotContains(response, "You are registered")

    def test_pending_behind_the_wall_keeps_the_existing_panel(self):
        self.gate_cohort()
        self.apply(PENDING)
        self.client.force_login(self.user)

        response = self.client.get(self.cohort_url)

        self.assertContains(response, "Application pending review")
        self.assertNotContains(response, "Apply for this course")

    def test_open_registration_keeps_you_are_registered(self):
        self.campaign.requires_approval = False
        self.campaign.save(update_fields=["requires_approval"])
        self.apply(APPROVED)
        self.client.force_login(self.user)

        response = self.client.get(self.cohort_url)

        self.assertContains(response, "You are registered")
        self.assertNotContains(response, "Your application")


class EligibilityUnchangedTests(ApplicationStatusFixture):
    def test_the_wall_still_blocks_pending_and_rejected_and_admits_approved(self):
        self.gate_cohort()
        registration = self.apply(PENDING)
        self.assertTrue(registration_wall_blocks_user(self.cohort, self.user))
        registration.status = REJECTED
        registration.save(update_fields=["status"])
        self.assertTrue(registration_wall_blocks_user(self.cohort, self.user))
        registration.status = APPROVED
        registration.save(update_fields=["status"])
        self.assertFalse(registration_wall_blocks_user(self.cohort, self.user))

    def test_a_pending_applicant_cannot_enroll_from_the_landing(self):
        self.gate_cohort()
        self.apply(PENDING)
        self.client.force_login(self.user)

        self.client.post(
            reverse("cohort_enrollment", args=[self.family.slug, self.cohort.identifier]), {}
        )

        self.assertFalse(Enrollment.objects.exists())


class MemberHomeApplicationTests(ApplicationStatusFixture):
    def section(self, body: str) -> str:
        start = body.index('id="your-courses-heading"')
        return body[start : body.index("</section>", start)]

    def test_a_pending_unbound_application_is_listed_as_an_application(self):
        self.campaign.current_course = None
        self.campaign.save(update_fields=["current_course"])
        self.apply(PENDING, course=None)
        self.client.force_login(self.user)

        body = self.client.get(reverse("home")).content.decode()
        section = self.section(body)

        self.assertIn("Generative Media Agents", section)
        self.assertIn("Under review", section)
        self.assertIn('data-course-application="pending"', section)
        self.assertNotIn("your-course-row", section)

    def test_a_pending_bound_application_is_not_a_course_card(self):
        self.gate_cohort()
        self.apply(PENDING)
        self.client.force_login(self.user)

        section = self.section(self.client.get(reverse("home")).content.decode())

        self.assertIn("Under review", section)
        self.assertIn(reverse("course_family", args=[self.family.slug]), section)
        self.assertNotIn("your-course-row", section)

    def test_a_course_applied_to_is_not_suggested_again(self):
        self.gate_cohort()
        self.apply(PENDING)
        self.client.force_login(self.user)

        body = self.client.get(reverse("home")).content.decode()
        start = body.find('id="discover-courses-heading"')
        discover = body[start : body.index("</section>", start)] if start >= 0 else ""

        self.assertNotIn("Generative Media Agents", discover)

    def test_an_open_course_is_still_suggested_before_applying(self):
        self.client.force_login(self.user)

        body = self.client.get(reverse("home")).content.decode()
        start = body.index('id="discover-courses-heading"')

        self.assertIn("Generative Media Agents", body[start : body.index("</section>", start)])

    def test_a_rejected_application_says_not_accepted(self):
        self.gate_cohort()
        self.apply(REJECTED)
        self.client.force_login(self.user)

        section = self.section(self.client.get(reverse("home")).content.decode())

        self.assertIn("Not accepted", section)
        self.assertNotIn("your-course-row", section)

    def test_an_approved_application_is_a_course_and_not_an_application(self):
        self.gate_cohort()
        self.apply(APPROVED)
        self.client.force_login(self.user)

        section = self.section(self.client.get(reverse("home")).content.decode())

        self.assertIn("your-course-row", section)
        self.assertNotIn("data-course-application", section)

    def test_an_open_registration_with_a_legacy_pending_status_stays_a_course(self):
        self.campaign.requires_approval = False
        self.campaign.save(update_fields=["requires_approval"])
        self.apply(PENDING)
        self.client.force_login(self.user)

        section = self.section(self.client.get(reverse("home")).content.decode())

        self.assertIn("your-course-row", section)
        self.assertNotIn("data-course-application", section)

    def test_a_closed_campaign_or_finished_cohort_drops_a_stale_application(self):
        self.campaign.current_course = None
        self.campaign.is_active = False
        self.campaign.save(update_fields=["current_course", "is_active"])
        self.apply(PENDING, course=None)
        old = make_cohort(self.family, 2024, start_date=date(2024, 1, 15))
        old.finished = True
        old.requires_registration_approval = True
        old.save(update_fields=["finished", "requires_registration_approval"])
        other = RegistrationCampaign.objects.create(
            slug="genmedia-agents-2024", title="Old run", requires_approval=True, is_active=False
        )
        self.apply(PENDING, campaign=other, course=old)
        self.client.force_login(self.user)

        body = self.client.get(reverse("home")).content.decode()

        self.assertNotIn("data-course-application", body)

    def test_an_unconfirmed_application_stays_in_the_confirm_email_block_only(self):
        self.campaign.current_course = None
        self.campaign.save(update_fields=["current_course"])
        self.apply(PENDING, course=None, confirmed=False)
        self.client.force_login(self.user)

        body = self.client.get(reverse("home")).content.decode()

        self.assertNotIn("data-course-application", body)
