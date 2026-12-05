from django.test import SimpleTestCase

from courses.models.cohort import Cohort, Course
from courses.views.course_homepage import get_course_outcome


class CourseHomepageOutcomeTests(SimpleTestCase):
    def test_uses_model_outcome_before_description(self):
        course = Cohort(
            slug="ml-2026",
            title="Machine Learning 2026",
            description="The model description.",
            outcome="The model outcome.",
        )

        self.assertEqual(get_course_outcome(course), "The model outcome.")

    def test_falls_back_to_model_description_when_outcome_is_blank(self):
        course = Cohort(
            slug="de-2026",
            title="Data Engineering 2026",
            description="The model description.",
            outcome="",
        )

        self.assertEqual(get_course_outcome(course), "The model description.")

    def test_does_not_invent_outcome_from_slug(self):
        course = Cohort(
            slug="llm-2026",
            title="LLM Zoomcamp 2026",
            description="",
            outcome="",
        )

        self.assertEqual(get_course_outcome(course), "")

    def test_skips_a_derived_description_for_the_family_outcome(self):
        family = Course(
            slug="de-zoomcamp",
            title="Data Engineering Zoomcamp",
            outcome="Build a data pipeline from scratch.",
        )
        # The importer's placeholder, in its current wording and in the one
        # earlier imports stored.
        for description in (
            "Data Engineering Zoomcamp 2027 cohort.",
            "Data Engineering Zoomcamp self-paced edition.",
            "The 2027 live delivery of Data Engineering Zoomcamp.",
            "The self-paced delivery of Data Engineering Zoomcamp.",
        ):
            with self.subTest(description=description):
                course = Cohort(
                    slug="de-zoomcamp-2027",
                    title="Data Engineering Zoomcamp 2027",
                    description=description,
                    outcome="",
                    course=family,
                )

                self.assertEqual(get_course_outcome(course), "Build a data pipeline from scratch.")

    def test_skips_a_derived_description_for_the_family_description(self):
        course = Cohort(
            slug="de-zoomcamp-2027",
            title="Data Engineering Zoomcamp 2027",
            description="The 2027 live delivery of Data Engineering Zoomcamp.",
            outcome="",
            course=Course(
                slug="de-zoomcamp",
                title="Data Engineering Zoomcamp",
                description="A free course on data engineering.",
            ),
        )

        self.assertEqual(get_course_outcome(course), "A free course on data engineering.")

    def test_a_derived_description_is_no_outcome_on_its_own(self):
        course = Cohort(
            slug="de-zoomcamp-2027",
            title="Data Engineering Zoomcamp 2027",
            description="The 2027 live delivery of Data Engineering Zoomcamp.",
            outcome="",
        )

        self.assertEqual(get_course_outcome(course), "")

    def test_uses_the_cohort_outcome_before_skipping_a_derived_description(self):
        course = Cohort(
            slug="de-zoomcamp-2027",
            title="Data Engineering Zoomcamp 2027",
            description="The 2027 live delivery of Data Engineering Zoomcamp.",
            outcome="The cohort outcome.",
            course=Course(
                slug="de-zoomcamp",
                title="Data Engineering Zoomcamp",
                outcome="The family outcome.",
            ),
        )

        self.assertEqual(get_course_outcome(course), "The cohort outcome.")

    def test_keeps_an_authored_description_ahead_of_the_family_outcome(self):
        course = Cohort(
            slug="de-zoomcamp-2027",
            title="Data Engineering Zoomcamp 2027",
            description="The authored cohort description.",
            outcome="",
            course=Course(
                slug="de-zoomcamp",
                title="Data Engineering Zoomcamp",
                outcome="The family outcome.",
            ),
        )

        self.assertEqual(get_course_outcome(course), "The authored cohort description.")
