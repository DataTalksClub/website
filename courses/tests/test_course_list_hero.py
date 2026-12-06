"""The catalogue hero's action is choosing a course, never one course's registration.

Owner feedback (2026-12): "Register for the next cohort" on /courses opened the
Data Engineering Zoomcamp registration -- the first open campaign the view found --
though the catalogue has nothing to do with that course.  Registration belongs on
each course's own page.
"""

from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from courses.models import Course, Enrollment, RegistrationCampaign, User
from test_support.course_catalog import make_cohort


class CourseListHeroTests(TestCase):
    def setUp(self):
        family = Course.objects.create(slug="de-zoomcamp", title="Data Engineering Zoomcamp")
        cohort = make_cohort(family, 2027, start_date=timezone.localdate() + timedelta(days=43))
        cohort.featured = True
        cohort.save(update_fields=["featured"])
        RegistrationCampaign.objects.create(
            slug="de-zoomcamp", title=family.title, current_course=cohort
        )
        self.user = User.objects.create_user(username="catalogue-reader")
        Enrollment.objects.create(student=self.user, course=cohort)

    def hero(self, response) -> str:
        body = response.content.decode()
        start = body.index('class="hero-actions"')
        return body[start : body.index("</div>", start)]

    def test_hero_chooses_a_course_on_this_page_for_every_reader(self):
        for signed_in in (False, True):
            with self.subTest(signed_in=signed_in):
                if signed_in:
                    self.client.force_login(self.user)
                response = self.client.get(reverse("course_list"))
                hero = self.hero(response)

                self.assertIn('href="#catalog-heading">Choose a course</a>', hero)
                self.assertNotIn("/courses/register/", hero)
                self.assertNotIn("Register for", hero)
                self.assertContains(response, 'id="catalog-heading" tabindex="-1"')
