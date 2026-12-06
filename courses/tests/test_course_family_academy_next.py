from django.test import TestCase
from django.urls import reverse

from courses.models import Course
from test_support.course_catalog import make_cohort


class FamilyAcademyNextStepTests(TestCase):
    """One in-body sentence on five course hubs (internal-link brief, 2026-12-06)."""

    def page(self, slug: str) -> str:
        family = Course.objects.create(slug=slug, title=slug)
        make_cohort(family, 2026, project_count=1)
        return self.client.get(reverse("course_family", args=[slug])).content.decode()

    def test_four_hubs_point_to_ai_engineering(self):
        for slug in ("de-zoomcamp", "ml-zoomcamp", "mlops-zoomcamp", "llm-zoomcamp"):
            with self.subTest(slug=slug):
                page = self.page(slug)
                self.assertIn('<a href="/academy/ai-engineering/">AI Engineering</a>', page)
                self.assertIn("starts in April 2027", page)
                self.assertNotIn("/academy/agentic-engineering/", page)
                self.assertNotIn("data-academy-banner", page)

    def test_the_agentic_hub_points_to_agentic_engineering_only(self):
        page = self.page("ai-dev-tools-zoomcamp")
        self.assertIn('<a href="/academy/agentic-engineering/">Agentic Engineering</a>', page)
        self.assertNotIn("/academy/ai-engineering/", page)
        self.assertNotIn("data-academy-banner", page)

    def test_other_courses_carry_no_sentence(self):
        self.assertNotIn("family-academy-next", self.page("some-other-course"))
