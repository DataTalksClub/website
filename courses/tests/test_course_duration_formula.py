"""A course family's length: (modules x 1 + 1) + (projects to pass x 3) weeks.

Owner, 2026-12-09: the /courses cards said 19 weeks for ML Zoomcamp (its
cohort's calendar span) and nothing for MLOps.  Every surface now says the one
number ``Course.duration_weeks`` computes from the records.

Owner, 2026-12-10: a cohort confirmed to run from its start date to its end
date is its family's length instead (``Course.catalog_duration_from_cohort_dates``):
DE Zoomcamp 2027 runs 12 weeks, 18 Jan to 12 Apr, through the final review,
where its curriculum alone would say 10.  Every other family keeps the formula.
"""

from __future__ import annotations

from datetime import date

from django.test import SimpleTestCase, TestCase

from courses.catalog_facets import course_duration_weeks
from courses.course_state import span_weeks
from courses.models import Cohort, Course
from test_support.course_catalog import make_cohort, make_family, make_shared_modules


class CourseDurationFormulaTests(SimpleTestCase):
    def test_a_week_per_module_plus_one_and_three_per_project_to_pass(self) -> None:
        # ML Zoomcamp: 9 modules, 2 of 3 projects to pass.
        self.assertEqual(course_duration_weeks(9, 2), 16)
        # DE Zoomcamp's curriculum: 6 modules, one project.
        self.assertEqual(course_duration_weeks(6, 1), 10)

    def test_no_modules_is_no_length(self) -> None:
        self.assertIsNone(course_duration_weeks(0, 1))


class SpanWeeksTests(SimpleTestCase):
    def test_whole_weeks_from_the_start_date_to_the_end_date(self) -> None:
        # DE Zoomcamp 2027: Monday 18 January to Monday 12 April.
        self.assertEqual(span_weeks(date(2027, 1, 18), date(2027, 4, 12)), 12)
        # Rounded to the week it mostly is, as the running hero's total is.
        self.assertEqual(span_weeks(date(2026, 9, 1), date(2026, 11, 5)), 9)

    def test_no_span_without_both_dates_in_order(self) -> None:
        self.assertIsNone(span_weeks(None, date(2027, 4, 12)))
        self.assertIsNone(span_weeks(date(2027, 1, 18), None))
        self.assertIsNone(span_weeks(date(2027, 4, 12), date(2027, 1, 18)))
        self.assertIsNone(span_weeks(date(2027, 1, 18), date(2027, 1, 18)))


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


def _recorded_for_cohort_dates(family: Course) -> None:
    Course.objects.filter(pk=family.pk).update(catalog_duration_from_cohort_dates=True)


class FamilyCohortSpanTests(TestCase):
    def test_a_recorded_family_says_its_cohorts_span_and_needs_no_curriculum(self) -> None:
        family = make_family("de-zoomcamp", "Data Engineering Zoomcamp")
        make_cohort(family, 2027, start_date=date(2027, 1, 18))
        Cohort.objects.filter(course=family).update(end_date=date(2027, 4, 12))
        _recorded_for_cohort_dates(family)
        # No module and no homework on record: the curriculum has no length to give.
        self.assertEqual(Course.objects.get(pk=family.pk).duration_weeks, 12)

        # With the six modules that would say 10 weeks, the span is still what is said.
        make_shared_modules(family, 6)
        self.assertEqual(Course.objects.get(pk=family.pk).duration_weeks, 12)

    def test_without_both_dates_the_curriculum_length_is_said(self) -> None:
        family = make_family("de-zoomcamp", "Data Engineering Zoomcamp")
        make_shared_modules(family, 6)
        make_cohort(family, 2027, start_date=date(2027, 1, 18))
        _recorded_for_cohort_dates(family)

        self.assertEqual(Course.objects.get(pk=family.pk).duration_weeks, 10)

    def test_the_span_is_the_reference_cohorts_the_newest_one_not_finished(self) -> None:
        family = make_family("de-zoomcamp", "Data Engineering Zoomcamp")
        make_cohort(family, 2026, start_date=date(2026, 1, 19))
        Cohort.objects.filter(course=family).update(end_date=date(2026, 4, 13), finished=True)
        make_cohort(family, 2027, start_date=date(2027, 1, 18))
        Cohort.objects.filter(course=family, year=2027).update(end_date=date(2027, 5, 3))
        _recorded_for_cohort_dates(family)

        self.assertEqual(Course.objects.get(pk=family.pk).duration_weeks, 15)

    def test_a_family_without_the_record_keeps_the_curriculum_length(self) -> None:
        # ML Zoomcamp 2026 runs 19 weeks by its dates; the family says its 16.
        family = make_family("ml-zoomcamp", "ML Zoomcamp")
        make_shared_modules(family, 9)
        make_cohort(family, 2026, start_date=date(2026, 9, 14))
        Cohort.objects.filter(course=family).update(
            end_date=date(2027, 1, 25), min_projects_to_pass=2
        )

        self.assertEqual(Course.objects.get(pk=family.pk).duration_weeks, 16)
        self.assertFalse(Course.objects.get(pk=family.pk).catalog_duration_from_cohort_dates)
