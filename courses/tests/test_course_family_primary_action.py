"""The family landing's primary action follows the upcoming cohort, never a finished one.

Owner feedback (2026-12): a signed-in learner whose only enrollment was the 2024
cohort saw "Continue in the 2024 cohort" while the 2027 cohort was announced.  The
rules are in courses/views/family_primary_action.py; these tests pin each one on
the rendered page, for anonymous and signed-in readers alike.
"""

from datetime import date, datetime, timedelta
from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from courses.course_page_content import course_state_parts
from courses.course_state import course_date
from courses.models import (
    Course,
    CourseRegistration,
    Enrollment,
    RegistrationCampaign,
    User,
)
from test_support.course_catalog import make_cohort, make_shared_modules

CAMPAIGN_URL = "https://courses.datatalks.club/register/de-zoomcamp/"


class FamilyPrimaryActionTests(TestCase):
    def setUp(self):
        today = timezone.localdate()
        self.family = Course.objects.create(
            slug="de-zoomcamp",
            title="Data Engineering Zoomcamp",
            github_repo_url="https://github.com/example/de-zoomcamp",
            weekly_commitment="10–15 hours a week",
        )
        self.old = make_cohort(self.family, 2024, start_date=date(2024, 1, 15))
        self.old.end_date = date(2024, 5, 28)
        self.old.finished = True
        self.old.registration_url = CAMPAIGN_URL
        self.old.save(update_fields=["end_date", "finished", "registration_url"])
        self.upcoming = make_cohort(self.family, 2027, start_date=today + timedelta(days=43))
        # The family's campaign collects registrations for "the next cohort"
        # without promoting an edition (current_course unset), as on prod.
        self.campaign = RegistrationCampaign.objects.create(
            slug="de-zoomcamp", title="Data Engineering Zoomcamp"
        )
        # The course page hosts the registration: its button jumps to the
        # #register section, whose form posts to the campaign.
        self.register_url = "#register"
        self.url = reverse("course_family", args=[self.family.slug])
        self.user = User.objects.create_user(
            username="returning-learner", email="returning@example.invalid"
        )
        Enrollment.objects.create(student=self.user, course=self.old)

    def hero(self, response) -> str:
        body = response.content.decode()
        start = body.index('class="registration-hero-actions"')
        return body[start : body.index('class="course-hero-art"', start)]

    def register(self, **fields) -> CourseRegistration:
        return CourseRegistration.objects.create(
            campaign=self.campaign,
            email=self.user.email,
            user=self.user,
            name="Returning Learner",
            country="DE",
            region="Europe",
            **fields,
        )

    def test_anonymous_reader_registers_for_the_upcoming_cohort(self):
        hero = self.hero(self.client.get(self.url))

        self.assertIn("Register for the 2027 cohort", hero)
        self.assertIn(f'href="{self.register_url}"', hero)

    def test_a_finished_enrollment_never_drives_the_action(self):
        self.client.force_login(self.user)

        response = self.client.get(self.url)
        hero = self.hero(response)

        self.assertIn("Register for the 2027 cohort", hero)
        self.assertIn(f'href="{self.register_url}"', hero)
        self.assertNotContains(response, "Continue in the 2024 cohort")

    def test_a_registered_reader_sees_the_state_and_a_link_to_the_materials(self):
        self.register()
        self.client.force_login(self.user)

        response = self.client.get(self.url)
        hero = self.hero(response)

        self.assertIn("You're registered</span>", hero)
        self.assertIn("Course materials", hero)
        self.assertIn('href="https://github.com/example/de-zoomcamp"', hero)
        self.assertNotIn("Register for the 2027 cohort", hero)
        self.assertNotContains(response, "Continue in the 2024 cohort")

    def test_an_enrollment_in_the_upcoming_cohort_is_registered_too(self):
        Enrollment.objects.create(student=self.user, course=self.upcoming)
        self.client.force_login(self.user)

        hero = self.hero(self.client.get(self.url))

        self.assertIn("You're registered</span>", hero)

    def test_a_waiting_list_row_from_before_the_last_cohort_does_not_count(self):
        # One row per address per campaign: a row made before the 2024 cohort
        # started was a registration for that cohort, not the next one.
        registration = self.register()
        CourseRegistration.objects.filter(pk=registration.pk).update(
            created_at=timezone.make_aware(datetime(2023, 11, 1))
        )
        self.client.force_login(self.user)

        hero = self.hero(self.client.get(self.url))

        self.assertIn("Register for the 2027 cohort", hero)
        self.assertNotIn("registered for", hero)

    def test_an_enrollment_in_a_running_cohort_continues(self):
        today = timezone.localdate()
        running = make_cohort(self.family, 2026, start_date=today - timedelta(days=30))
        running.end_date = today + timedelta(days=30)
        running.save(update_fields=["end_date"])
        Enrollment.objects.create(student=self.user, course=running)
        self.client.force_login(self.user)

        hero = self.hero(self.client.get(self.url))

        self.assertIn("Continue in the 2026 cohort", hero)
        self.assertIn(f'href="{reverse("cohort", args=[self.family.slug, "2026"])}"', hero)

    def test_a_running_cohort_the_campaign_promotes_continues_rather_than_registered(self):
        today = timezone.localdate()
        self.upcoming.delete()
        running = make_cohort(self.family, 2026, start_date=today - timedelta(days=30))
        self.campaign.current_course = running
        self.campaign.save(update_fields=["current_course"])
        Enrollment.objects.create(student=self.user, course=running)
        self.register(course=running)
        self.client.force_login(self.user)

        hero = self.hero(self.client.get(self.url))

        self.assertIn("Continue in the 2026 cohort", hero)

    def test_a_hidden_upcoming_cohort_falls_back_to_the_open_campaign(self):
        # The 2027 edition exists but is unpublished, and the campaign promotes
        # it: the page still registers through the campaign -- without naming
        # the hidden edition -- and never falls back to the old enrollment.
        self.upcoming.visible = False
        self.upcoming.save(update_fields=["visible"])
        self.campaign.current_course = self.upcoming
        self.campaign.save(update_fields=["current_course"])
        for signed_in in (False, True):
            with self.subTest(signed_in=signed_in):
                if signed_in:
                    self.client.force_login(self.user)
                response = self.client.get(self.url)
                hero = self.hero(response)

                self.assertIn("Register for the next cohort", hero)
                self.assertIn(f'href="{self.register_url}"', hero)
                self.assertNotIn("2027", hero)
                self.assertNotContains(response, "Continue in the 2024 cohort")

    def test_registered_for_a_hidden_upcoming_cohort_says_the_next_cohort(self):
        self.upcoming.visible = False
        self.upcoming.save(update_fields=["visible"])
        self.campaign.current_course = self.upcoming
        self.campaign.save(update_fields=["current_course"])
        self.register(course=self.upcoming)
        self.client.force_login(self.user)

        hero = self.hero(self.client.get(self.url))

        self.assertIn("You're registered</span>", hero)

    def test_the_join_card_draws_the_same_action(self):
        # Hero and join card; the closing panel is gone (design review D5).
        self.client.force_login(self.user)

        response = self.client.get(self.url)

        # The hero button, the live-cohort card's button and the registration
        # section's heading: one decision, one wording.
        self.assertContains(response, "Register for the 2027 cohort", count=3)
        self.assertNotContains(response, 'id="close-heading"')


class FamilyHeroStateLineTests(TestCase):
    """The hero states its facts in one line above the action (design review D3)."""

    def setUp(self):
        self.family = Course.objects.create(
            slug="facts-course",
            title="Facts Course",
            github_repo_url="https://github.com/example/facts-course",
            weekly_commitment="Free. Plan for 10 to 15 hours a week during the cohort.",
            catalog_hours_per_week="10–15",
        )
        # Six modules and one project to pass: (6 + 1) + 3 = 10 weeks.
        make_shared_modules(self.family, 6)
        self.url = reverse("course_family", args=[self.family.slug])

    def hero(self, response) -> str:
        body = response.content.decode()
        start = body.index('class="registration-hero-body')
        return body[start : body.index('class="course-hero-art"', start)]

    def test_the_upcoming_cohort_leads_the_state_line(self):
        start = timezone.localdate() + timedelta(days=43)
        make_cohort(self.family, start.year + 1, start_date=start)

        response = self.client.get(self.url)
        hero = self.hero(response)

        # The state's hero line carries the date (courses/course_state.py);
        # the quiet line keeps the length, the weekly time and the price.
        self.assertIn(
            f"Next cohort starts {course_date(start)}. Registration is open.",
            hero,
        )
        self.assertIn('<p class="course-hero-state">10 weeks · 10–15 h/week · Free</p>', hero)
        # One line, not a grid, and never the weekly_commitment prose.
        self.assertNotContains(response, "family-facts")
        self.assertNotContains(response, "Plan for 10 to 15 hours")
        self.assertLess(hero.index("course-hero-state"), hero.index("registration-hero-actions"))

    def test_a_running_cohort_says_when_it_ends(self):
        today = timezone.localdate()
        cohort = make_cohort(self.family, 2026, start_date=today - timedelta(days=5))
        cohort.end_date = today + timedelta(days=60)
        cohort.save(update_fields=["end_date"])

        hero = self.hero(self.client.get(self.url))

        self.assertIn("The 2026 cohort is running. Week 1 of 9. You can still join.", hero)
        # The family's length (10 weeks), not the cohort's span (65 days).
        self.assertIn('<p class="course-hero-state">10 weeks', hero)
        self.assertNotIn("Starts", hero)


class CourseStatePartsUnitTests(SimpleTestCase):
    def test_the_family_length_not_the_cohort_span_is_the_length(self):
        # ML Zoomcamp 2026 runs 14 Sep - 25 Jan (19 weeks); its family's 16 is said.
        # A cohort whose span is its family's length arrives as that length
        # (``Course.duration_weeks``), never computed here.
        cohort = SimpleNamespace(start_date=date(2026, 9, 14), end_date=date(2027, 1, 25))

        self.assertEqual(
            course_state_parts(next_cohort=cohort, duration_weeks=16),
            # The schedule's own date format, so the hero and the program agree.
            ("Starts Mon 14 Sep 2026", "16 weeks", "free"),
        )

    def test_the_registered_count_leads_a_line_that_says_when_a_running_cohort_ends(self):
        # Production AI Agents for Generative Media 2026 on 2026-12-11: 1,843
        # registered, running to 5 Feb 2027 (owner: "Y registered · ends on X · ...").
        cohort = SimpleNamespace(start_date=date(2026, 11, 16), end_date=date(2027, 2, 5))

        self.assertEqual(
            course_state_parts(
                running_cohort=cohort, duration_weeks=8, hours_per_week="8–10", registered=1843
            ),
            ("1,843 registered", "ends on Fri 5 Feb 2027", "8 weeks", "8–10 h/week", "free"),
        )
        # Without a campaign count the line simply does not say one.
        self.assertEqual(course_state_parts(duration_weeks=8), ("8 weeks", "free"))

    def test_only_backed_parts_are_said(self):
        self.assertEqual(course_state_parts(), ("free",))
        self.assertEqual(
            course_state_parts(duration_weeks=1, hours_per_week=" 8–10 "),
            ("1 week", "8–10 h/week", "free"),
        )
