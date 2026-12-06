"""The family page adopts the registration page's hero and sections (design review D3/D6).

One hero partial (courses/_course_hero.html), one section partial
(courses/_course_sections.html) over one section shape, built from the campaign
copy where it has it and from the family and cohort records otherwise.  The
spec strip, the About chapter, the Tools chapter, the mono syllabus card and
the closing panel are gone; instructors are person chips.
"""

from datetime import date, timedelta
from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from courses.course_page_content import FamilySyllabusRow, family_course_sections
from courses.models import Course, RegistrationCampaign, SharedCurriculum, SharedModule
from courses.views.registration_marketing import registration_marketing
from test_support.course_catalog import make_cohort


class FamilyCourseSectionsTests(SimpleTestCase):
    def test_records_fill_the_intro_dates_and_program(self):
        cohort = SimpleNamespace(
            identifier="2027", start_date=date(2027, 1, 18), end_date=date(2027, 4, 12)
        )
        rows = (
            FamilySyllabusRow(index="01", title="Docker", summary="Containers.", url="/m/1"),
            FamilySyllabusRow(
                index="",
                title="Project",
                is_project=True,
                brief_url="https://example.com/brief.md",
                summary="Build a pipeline.",
            ),
        )

        built = family_course_sections(
            overview="A <b>free</b> course.\n\nTen weeks.",
            schedule_cohort=cohort,
            schedule_items=[("Homework 1", date(2027, 1, 25))],
            syllabus_rows=rows,
            tools=("Docker", "dbt"),
        )

        self.assertIn("<p>A &lt;b&gt;free&lt;/b&gt; course.</p>", str(built.intro_html))
        dates, program = built.sections
        self.assertEqual(dates.heading, "Dates (2027 cohort)")
        self.assertEqual(
            [(row.label, row.value) for row in dates.rows],
            [
                ("Course starts", "Mon 18 Jan 2027"),
                ("Homework 1", "Mon 25 Jan 2027"),
                ("Course ends", "Mon 12 Apr 2027"),
            ],
        )
        self.assertEqual((program.heading, program.kind), ("Program", "features"))
        self.assertEqual(program.subline, "Docker, dbt")
        self.assertEqual(program.rows[0].label, "Docker")
        self.assertIn('href="https://example.com/brief.md"', str(program.rows[1].value))

    def test_campaign_copy_wins_for_what_it_has(self):
        marketing = registration_marketing(
            "Intro from the campaign.\n\n## Dates\n\n"
            "- Course starts: Mon 16 Nov\n- Course ends: Sun 20 Dec\n"
            "\n## Who this is for\n\nEngineers.\n",
            title="X",
        )

        built = family_course_sections(
            campaign_marketing=marketing,
            overview="Family overview.",
            schedule_cohort=SimpleNamespace(
                identifier="2026", start_date=date(2026, 11, 16), end_date=None
            ),
        )

        self.assertIn("Intro from the campaign.", str(built.intro_html))
        self.assertNotIn("Family overview", str(built.intro_html))
        # The campaign's schedule, not one built from the cohort; its "who
        # this is for" prose is the family page's own chapter, never repeated.
        self.assertEqual([section.heading for section in built.sections], ["Dates"])

    def test_nothing_to_say_is_nothing_drawn(self):
        self.assertFalse(family_course_sections())


class FamilyPageStructureTests(TestCase):
    def setUp(self):
        self.family = Course.objects.create(
            slug="structure-course",
            title="Structure Course",
            description="An overview of the course.",
            outcome="Ship a working data pipeline.",
            prerequisites="Python.",
            catalog_tools=["Docker", "Spark"],
            instructors=[
                {"name": "Ada Lovelace", "url": "https://example.com/ada"},
                {"name": "Alan Turing", "url": ""},
            ],
            github_repo_url="https://github.com/example/structure-course",
        )
        start = timezone.localdate() + timedelta(days=40)
        self.cohort = make_cohort(self.family, start.year + 1, start_date=start)
        curriculum = SharedCurriculum.objects.create(course=self.family)
        SharedModule.objects.create(
            curriculum=curriculum, position=0, slug="intro", title="Intro", summary="Start."
        )
        RegistrationCampaign.objects.create(
            slug="structure-course", title="Structure Course", current_course=self.cohort
        )
        self.url = reverse("course_family", args=[self.family.slug])

    def test_page_follows_the_registration_page_order(self):
        response = self.client.get(self.url)
        body = response.content.decode()

        order = [
            'id="family-heading"',
            'class="course-hero-state"',
            'id="registration-about-heading"',
            'id="course-dates"',
            'id="course-program"',
            'id="audience-heading"',
            'id="instructors-heading"',
            'id="faq-heading"',
            'id="register-heading"',
        ]
        positions = [body.index(marker) for marker in order]
        self.assertEqual(positions, sorted(positions))
        self.assertContains(response, '<span class="chip">', count=1)
        self.assertContains(response, "Docker, Spark")

    def test_dropped_chapters_are_gone(self):
        response = self.client.get(self.url)

        for gone in (
            'id="about-heading"',
            'id="tools-heading"',
            'id="close-heading"',
            'id="syllabus-heading"',
            "family-syllabus-index",
            "family-facts",
        ):
            self.assertNotContains(response, gone)

    def test_instructors_are_person_chips(self):
        response = self.client.get(self.url)

        self.assertContains(response, 'class="person-chip"', count=2)
        self.assertContains(response, 'href="https://example.com/ada" target="_blank"')
        self.assertContains(
            response, '<span class="person-chip-name">Alan Turing</span>', html=True
        )
