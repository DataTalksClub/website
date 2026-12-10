"""A course family's length: (modules x 1 + 1) + (projects to pass x 3) weeks.

Owner, 2026-12-09: the /courses cards said 19 weeks for ML Zoomcamp (its
cohort's calendar span) and nothing for MLOps.  Every surface now says the one
number ``Course.duration_weeks`` computes from the records.
"""

from __future__ import annotations

from datetime import date

from django.test import SimpleTestCase, TestCase

from courses.catalog_facets import course_duration_weeks
from courses.models import Cohort, Course
from test_support.course_catalog import make_cohort, make_family, make_shared_modules


class CourseDurationFormulaTests(SimpleTestCase):
    def test_a_week_per_module_plus_one_and_three_per_project_to_pass(self) -> None:
        # ML Zoomcamp: 9 modules, 2 of 3 projects to pass.
        self.assertEqual(course_duration_weeks(9, 2), 16)
        # DE Zoomcamp: 6 modules, one project.
        self.assertEqual(course_duration_weeks(6, 1), 10)

    def test_no_modules_is_no_length(self) -> None:
        self.assertIsNone(course_duration_weeks(0, 1))


class FamilyDurationWeeksTests(TestCase):
    def test_shared_modules_and_the_open_cohorts_pass_rule(self) -> None:
        family = make_family("ml-zoomcamp", "ML Zoomcamp")
        # An unpublished module is not counted.
        make_shared_modules(family, 9, unpublished=1)
        finished = make_cohort(family, 2025, start_date=date(2025, 9, 1))
        Cohort.objects.filter(pk=finished.pk).update(finished=True, min_projects_to_pass=1)
        current = make_cohort(family, 2026, start_date=date(2026, 9, 14))
        Cohort.objects.filter(pk=current.pk).update(min_projects_to_pass=2)

        # The cohort's calendar span (19 weeks) does not matter.
        self.assertEqual(Course.objects.get(pk=family.pk).duration_weeks, 16)

    def test_a_family_without_shared_modules_counts_its_cohorts_homework(self) -> None:
        family = make_family("sma-zoomcamp", "Stock Markets Analytics Zoomcamp")
        make_cohort(family, 2026, homework_count=5)

        self.assertEqual(Course.objects.get(pk=family.pk).duration_weeks, 9)

    def test_a_family_with_nothing_on_record_has_no_length(self) -> None:
        family = make_family("bare-zoomcamp", "Bare Zoomcamp")

        self.assertIsNone(Course.objects.get(pk=family.pk).duration_weeks)
