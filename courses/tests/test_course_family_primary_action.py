"""The family landing's primary action follows the upcoming cohort, never a finished one.

Owner feedback (2026-12): a signed-in learner whose only enrollment was the 2024
cohort saw "Continue in the 2024 cohort" while the 2027 cohort was announced.  The
rules are in courses/views/family_primary_action.py; these tests pin each one on
the rendered page, for anonymous and signed-in readers alike.
"""

from datetime import date, datetime, timedelta

from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from courses.models import (
    Course,
    CourseRegistration,
    Enrollment,
    RegistrationCampaign,
    User,
)
from courses.views.course_page_context import family_hero_facts
from test_support.course_catalog import make_cohort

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
        self.register_url = reverse("registration_campaign", args=[self.campaign.slug])
        self.url = reverse("course_family", args=[self.family.slug])
        self.user = User.objects.create_user(
            username="returning-learner", email="returning@example.invalid"
        )
        Enrollment.objects.create(student=self.user, course=self.old)

    def hero(self, response) -> str:
        body = response.content.decode()
        start = body.index('class="family-hero-actions"')
        return body[start : body.index('class="family-hero-art', start)]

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

        self.assertIn("You&#x27;re registered for the 2027 cohort", hero)
        self.assertIn("Course materials", hero)
        self.assertIn('href="https://github.com/example/de-zoomcamp"', hero)
        self.assertNotIn("Register for the 2027 cohort", hero)
        self.assertNotContains(response, "Continue in the 2024 cohort")

    def test_an_enrollment_in_the_upcoming_cohort_is_registered_too(self):
        Enrollment.objects.create(student=self.user, course=self.upcoming)
        self.client.force_login(self.user)

        hero = self.hero(self.client.get(self.url))

        self.assertIn("You&#x27;re registered for the 2027 cohort", hero)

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

        self.assertIn("You&#x27;re registered for the next cohort", hero)

    def test_the_closing_panel_draws_the_same_action(self):
        self.client.force_login(self.user)

        response = self.client.get(self.url)

        self.assertContains(response, "Register for the 2027 cohort", count=3)
        self.assertNotContains(response, "workspace")


class FamilyHeroFactsTests(TestCase):
    def setUp(self):
        self.family = Course.objects.create(
            slug="facts-course",
            title="Facts Course",
            github_repo_url="https://github.com/example/facts-course",
            weekly_commitment="10–15 hours a week",
            docs_url="https://datatalks.club/docs/courses/ai-dev-tools-zoomcamp/",
        )
        self.url = reverse("course_family", args=[self.family.slug])

    def facts(self, response) -> list[tuple[str, str]]:
        return [(fact.label, fact.value) for fact in response.context["family_facts"]]

    def test_next_cohort_reads_the_upcoming_cohort_and_docs_is_not_a_fact(self):
        start = timezone.localdate() + timedelta(days=43)
        make_cohort(self.family, start.year + 1, start_date=start)

        response = self.client.get(self.url)
        facts = self.facts(response)

        self.assertEqual([label for label, _ in facts], ["Cost", "Next cohort", "Format", "Time"])
        self.assertIn(("Next cohort", start.strftime("%b %-d, %Y")), facts)
        self.assertIn(("Time", "10–15 hours a week"), facts)
        body = response.content.decode()
        strip = body[body.index('class="spec-strip family-facts"') :]
        strip = strip[: strip.index("</dl>")]
        self.assertNotIn("Docs", strip)
        self.assertNotIn("docs", strip)

    def test_a_started_cohort_is_not_the_next_cohort(self):
        make_cohort(self.family, 2026, start_date=timezone.localdate() - timedelta(days=5))

        labels = [label for label, _ in self.facts(self.client.get(self.url))]

        self.assertNotIn("Next cohort", labels)


class FamilyHeroFactsUnitTests(SimpleTestCase):
    def test_time_is_stated_once_and_cost_once(self):
        facts = family_hero_facts(
            next_cohort=None,
            format_label="Live cohort or self-paced",
            syllabus_fact="7 modules, 71 lessons",
            weekly_commitment="10–15 hours a week",
        )

        self.assertEqual(
            [(fact.label, fact.value) for fact in facts],
            [
                ("Cost", "Free"),
                ("Format", "Live cohort or self-paced"),
                ("Syllabus", "7 modules, 71 lessons"),
                ("Time", "10–15 hours a week"),
            ],
        )
