"""What the native family page states about its cohort and publishes as schema.

Owner, 2026-12-10 (intake 763286ac): DE Zoomcamp 2027 runs 12 weeks, 18 Jan to
12 Apr, through the final review, and its page said 10 in two places.  A family
recorded with ``Course.catalog_duration_from_cohort_dates`` states that span
wherever it states a length; every other family keeps the curriculum formula.
The page also publishes the cohort it advertises as a ``CourseInstance`` with
the same canonical dates, once, through the site's page-schema contract.
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from courses.models import Cohort, Course, RegistrationCampaign
from test_support.course_catalog import make_cohort, make_family, make_shared_modules

_SCRIPT = re.compile(r'<script type="application/ld\+json">\s*(.*?)\s*</script>', re.DOTALL)
_CANONICAL = re.compile(r'<link rel="canonical" href="([^"]+)"')
_DESCRIPTION = re.compile(r'<meta name="description" content="([^"]*)"')
_TRAIL = re.compile(r"<nav[^>]*class=\"[^\"]*breadcrumbs[^\"]*\"[^>]*>(.*?)</nav>", re.DOTALL)


def _record(family: Course) -> None:
    Course.objects.filter(pk=family.pk).update(catalog_duration_from_cohort_dates=True)


def _first_group(pattern: re.Pattern[str], body: str) -> str:
    found = pattern.search(body)
    assert found is not None, pattern.pattern
    return found.group(1)


def _nodes(body: str) -> list[dict]:
    """Every JSON-LD script of the page, in document order."""

    return [json.loads(script) for script in _SCRIPT.findall(body)]


def _course_graphs(body: str) -> list[dict]:
    """The page-schema scripts: the ones that carry a ``@graph``."""

    return [node["@graph"] for node in _nodes(body) if "@graph" in node]


def _state_text(body: str) -> str:
    """The hero's state line as read: each fact is its own span (8f9ff0f3)."""

    line = re.search(r'<p class="course-hero-state">(.*?)</p>', body, re.S)
    assert line, "no hero state line"
    return " ".join(re.sub(r"<[^>]+>", "", line.group(1)).split())


class _FamilyPage(TestCase):
    """One family with a finished edition, an announced one and its campaign."""

    def setUp(self) -> None:
        self.today = today = timezone.localdate()
        self.family = Course.objects.create(
            slug="de-zoomcamp",
            title="Data Engineering Zoomcamp",
            outcome="Learn data engineering from scratch.",
            instructors=[
                {"name": "Alexey Grigorev", "url": "https://linkedin.com/in/agrigorev"},
                {"name": "Michael Shoemaker", "url": ""},
            ],
        )
        # Six modules and one project to pass: the curriculum alone says 10 weeks.
        make_shared_modules(self.family, 6)
        old = make_cohort(self.family, 2024, start_date=date(2024, 1, 15))
        Cohort.objects.filter(pk=old.pk).update(end_date=date(2024, 5, 28), finished=True)
        self.start = today + timedelta(days=43)
        self.end = self.start + timedelta(days=84)
        upcoming = make_cohort(self.family, 2027, start_date=self.start)
        Cohort.objects.filter(pk=upcoming.pk).update(end_date=self.end)
        RegistrationCampaign.objects.create(
            slug="de-zoomcamp", title="Data Engineering Zoomcamp", current_course=upcoming
        )
        self.url = reverse("course_family", args=[self.family.slug])

    def page(self) -> str:
        return self.client.get(self.url).content.decode()


class FamilyPageLengthTests(_FamilyPage):
    def test_until_its_cohort_is_confirmed_the_page_states_the_curriculum_length(self):
        body = self.page()

        state = _state_text(body)
        self.assertTrue(state.startswith("10 weeks · Free"), state)
        # The live-cohort card says the length alone (owner 2026-12-11).
        self.assertIn('<p class="family-way-facts">10 weeks</p>', body)

    def test_a_confirmed_cohort_is_stated_by_its_span_where_the_page_states_a_length(self):
        _record(self.family)

        body = self.page()

        state = _state_text(body)
        self.assertTrue(state.startswith("12 weeks · Free"), state)
        # The live-cohort card says the length alone (owner 2026-12-11).
        self.assertIn('<p class="family-way-facts">12 weeks</p>', body)
        self.assertNotIn("10 weeks", body)

    def test_a_confirmed_cohort_keeps_its_span_while_it_runs(self):
        start = self.today - timedelta(days=6)
        Cohort.objects.filter(course=self.family, year=2027).update(
            start_date=start, end_date=start + timedelta(days=84)
        )
        _record(self.family)

        body = self.page()

        self.assertIn("The 2027 cohort is running. Week 1 of 12. You can still join.", body)
        self.assertIn('<p class="course-hero-state">12 weeks · Free', body)

    def test_a_family_without_the_record_keeps_the_curriculum_length(self):
        # ML Zoomcamp 2026 runs 19 weeks by its dates; its page says 16.
        family = make_family("ml-zoomcamp", "ML Zoomcamp")
        make_shared_modules(family, 9)
        cohort = make_cohort(family, 2026, start_date=date(2026, 9, 14))
        Cohort.objects.filter(pk=cohort.pk).update(
            end_date=date(2027, 1, 25), min_projects_to_pass=2
        )
        RegistrationCampaign.objects.create(
            slug="ml-zoomcamp", title="ML Zoomcamp", current_course=cohort
        )

        body = self.client.get(reverse("course_family", args=[family.slug])).content.decode()

        state = _state_text(body)
        self.assertTrue(state.startswith("16 weeks · Free"), state)
        self.assertNotIn("19 weeks", body)


class FamilyPageSchemaTests(_FamilyPage):
    def test_the_page_publishes_its_course_with_the_cohort_once(self):
        _record(self.family)

        body = self.page()
        url = _first_group(_CANONICAL, body)
        (graph,) = _course_graphs(body)
        organization = next(node for node in _nodes(body) if node.get("@type") == "Organization")
        course, trail = graph
        self.assertEqual(course.pop("hasCourseInstance"), [self._instance(url)])
        self.assertEqual(
            course,
            {
                "@id": url,
                "@type": "Course",
                "name": "Data Engineering Zoomcamp",
                "description": _first_group(_DESCRIPTION, body),
                "url": url,
                "provider": {"@id": organization["@id"]},
            },
        )
        origin = url[: -len("/courses/de-zoomcamp")]
        self.assertEqual(
            trail,
            {
                "@type": "BreadcrumbList",
                "itemListElement": [
                    {"@type": "ListItem", "position": 1, "name": "Home", "item": f"{origin}/"},
                    {
                        "@type": "ListItem",
                        "position": 2,
                        "name": "Courses",
                        "item": f"{origin}/courses",
                    },
                    {
                        "@type": "ListItem",
                        "position": 3,
                        "name": "Data Engineering Zoomcamp",
                        "item": url,
                    },
                ],
            },
        )
        # The shell's node and the FAQ block's are referred to or left alone, never repeated.
        self.assertEqual(body.count('"@type":"Organization"'), 1)
        self.assertEqual(body.count('"@type": "FAQPage"'), 1)
        self.assertEqual(body.count('"@type": "Course"'), 1)
        self.assertNotIn("Offer", body)

    def _instance(self, url: str) -> dict:
        return {
            "@type": "CourseInstance",
            "courseMode": "Online",
            "startDate": self.start.isoformat(),
            "endDate": self.end.isoformat(),
            "location": {"@type": "VirtualLocation", "url": url},
            "instructor": [
                {
                    "@type": "Person",
                    "name": "Alexey Grigorev",
                    "url": "https://linkedin.com/in/agrigorev",
                },
                {"@type": "Person", "name": "Michael Shoemaker"},
            ],
        }

    def test_the_schema_publishes_the_dates_the_page_shows_without_any_record(self):
        (graph,) = _course_graphs(self.page())

        self.assertEqual([node["@type"] for node in graph], ["Course", "BreadcrumbList"])
        instance = graph[0]["hasCourseInstance"][0]
        self.assertEqual(instance["startDate"], self.start.isoformat())
        self.assertEqual(instance["endDate"], self.end.isoformat())

    def test_the_published_trail_keeps_the_page_and_the_drawn_one_does_not(self):
        trail = _first_group(_TRAIL, self.page())

        self.assertEqual(re.findall(r"<a[^>]*>(.*?)</a>", trail), ["Courses"])

    def test_a_family_with_no_published_dated_cohort_publishes_no_course(self):
        Cohort.objects.filter(course=self.family, year=2027).update(visible=False)

        body = self.page()

        self.assertEqual(_course_graphs(body), [])
        self.assertNotIn('"@type": "Course"', body)


class LLMZoomcampSchemaTests(TestCase):
    def test_self_paced_page_publishes_the_course_without_an_advertised_cohort(self):
        family = make_family("llm-zoomcamp", "LLM Zoomcamp")
        family.outcome = "Build, evaluate, and monitor production LLM applications."
        family.save(update_fields=["outcome"])
        make_shared_modules(family, 7)
        past = make_cohort(family, 2024, start_date=date(2024, 1, 15))
        Cohort.objects.filter(pk=past.pk).update(end_date=date(2024, 4, 1), finished=True)

        body = self.client.get(reverse("course_family", args=[family.slug])).content.decode()

        url = _first_group(_CANONICAL, body)
        description = _first_group(_DESCRIPTION, body)
        self.assertEqual(
            description,
            "LLM Zoomcamp is a free 11-week course. "
            "Build, evaluate, and monitor production LLM applications.",
        )
        (graph,) = _course_graphs(body)
        course, trail = graph
        organization = next(node for node in _nodes(body) if node.get("@type") == "Organization")
        self.assertEqual(
            course,
            {
                "@id": url,
                "@type": "Course",
                "name": "LLM Zoomcamp",
                "description": description,
                "url": url,
                "provider": {"@id": organization["@id"]},
            },
        )
        self.assertEqual(trail["itemListElement"][-1]["item"], url)


class ApplicationCourseSchemaTests(TestCase):
    def test_an_application_course_keeps_its_curated_page(self):
        """An approval course keeps its curated hero; it publishes no cohort either."""

        family = make_family("media-agents", "Production AI Agents for Generative Media")
        today = timezone.localdate()
        cohort = Cohort.objects.create(
            course=family,
            identifier="2026",
            slug="media-agents-2026",
            title="Media 2026",
            year=2026,
            description="",
            start_date=today - timedelta(days=30),
            end_date=today + timedelta(days=30),
            requires_registration_approval=True,
        )
        RegistrationCampaign.objects.create(
            slug="media-agents", title="Media", current_course=cohort, requires_approval=True
        )

        body = self.client.get(reverse("course_family", args=[family.slug])).content.decode()

        self.assertEqual(_course_graphs(body), [])
