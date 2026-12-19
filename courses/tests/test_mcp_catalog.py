from datetime import date, timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from courses.models import Cohort, Course, SharedCurriculum, SharedLesson, SharedModule
from courses.models.cohort import RegistrationCampaign


class MCPCatalogTests(TestCase):
    family: Course
    cohort: Cohort
    start_date: date

    @classmethod
    def setUpTestData(cls) -> None:
        cls.family = Course.objects.create(slug="mcp-course", title="Example Zoomcamp")
        cls.start_date = timezone.localdate() + timedelta(days=14)
        cls.cohort = Cohort.objects.create(
            course=cls.family,
            slug="mcp-next",
            identifier="next",
            title="Upcoming Example Zoomcamp",
            requires_registration_approval=True,
            start_date=cls.start_date,
        )
        Cohort.objects.create(
            course=cls.family,
            slug="mcp-private",
            year=2028,
            title="Private cohort",
            start_date=cls.start_date,
            visible=False,
        )
        hidden_course = Course.objects.create(slug="mcp-hidden", title="Hidden", visible=False)
        Cohort.objects.create(
            course=hidden_course,
            slug="mcp-hidden-cohort",
            title="Hidden course cohort",
            start_date=cls.start_date,
        )
        graph = SharedCurriculum.objects.create(course=cls.family, parser_version="test")
        module = SharedModule.objects.create(
            curriculum=graph,
            slug="03-warehousing",
            position=0,
            title="Data Warehousing",
        )
        SharedModule.objects.create(
            curriculum=graph,
            slug="04-private",
            position=1,
            title="Unpublished module",
            published=False,
        )
        SharedLesson.objects.create(module=module, position=0, slug="sql", title="SQL")
        SharedLesson.objects.create(
            module=module,
            position=1,
            slug="draft",
            title="Unpublished lesson",
            published=False,
        )
        RegistrationCampaign.objects.create(
            current_course=cls.cohort,
            slug="mcp-registration",
            title="Register",
        )

    def read(self, resource, **params):
        return self.client.get(f"/api/mcp/courses/{resource}", params)

    def test_list_and_schedule_use_public_records(self) -> None:
        catalog = self.read("list").json()["courses"]
        self.assertIn("mcp-course", [course["slug"] for course in catalog])
        self.assertNotIn("mcp-hidden", [course["slug"] for course in catalog])
        schedule = self.read("schedule").json()["cohorts"]
        self.assertEqual(len([row for row in schedule if row["title"] == self.cohort.title]), 1)
        self.assertNotIn("Hidden course cohort", [row["title"] for row in schedule])
        self.assertNotIn("Private cohort", [row["title"] for row in schedule])

    def test_course_details_match_public_cohort_and_syllabus(self) -> None:
        result = self.read("details", course=self.family.slug, module="3").json()
        self.assertEqual(result["next_cohort"]["start_date"], self.start_date.isoformat())
        self.assertEqual(result["next_cohort"]["cohort_path"], "/courses/mcp-course/next")
        self.assertEqual(result["registration"]["cohort"], "next")
        self.assertIs(result["registration"]["requires_approval"], True)
        self.assertEqual(result["syllabus"][0]["number"], 3)
        self.assertEqual([row["title"] for row in result["syllabus"][0]["lessons"]], ["SQL"])
        self.assertEqual(self.read("details", course="mcp-hidden").status_code, 404)
        self.assertEqual(self.client.post("/api/mcp/courses/list").status_code, 405)

    def test_faq_reads_the_public_course_faq(self) -> None:
        faq = {
            "public_path": "/courses/mcp-course/faq",
            "sections": [
                {
                    "title": "Registration",
                    "questions": [
                        {
                            "question": "Can I enroll late?",
                            "answer_text": "Check the current cohort.",
                        },
                        {"question": "What is SQL?", "answer_text": "A query language."},
                    ],
                }
            ],
        }
        with patch("courses.mcp_catalog.faq_course_for_family_slug", return_value=faq):
            result = self.read("enrollment-faq", course=self.family.slug).json()
        self.assertEqual(result["faq_path"], "/courses/mcp-course/faq")
        self.assertEqual(
            result["questions"],
            [
                {"question": "Can I enroll late?", "answer": "Check the current cohort."},
            ],
        )
