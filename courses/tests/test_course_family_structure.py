"""The family page adopts the registration page's hero and sections (design review D3/D6).

One hero partial (courses/_course_hero.html), one section partial
(courses/_course_sections.html) over one section shape, built from the campaign
copy where it has it and from the family and cohort records otherwise.  The
spec strip, the About chapter, the Tools chapter, the mono syllabus card and
the closing panel are gone; instructors are the events' people block.
"""

from datetime import date, timedelta
from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from django.utils import timezone

from courses.course_page_content import FamilySyllabusRow, family_course_sections
from courses.models import Course, RegistrationCampaign, SharedCurriculum, SharedModule
from courses.views.course_page_context import _family_instructors
from courses.views.registration_marketing import registration_marketing
from test_support.course_catalog import make_cohort


class FamilyInstructorsTests(SimpleTestCase):
    def test_instructors_become_event_speakers_from_their_profiles(self):
        from unittest import mock

        family = SimpleNamespace(
            instructors=[
                {"name": "Ada Lovelace", "url": "https://example.com/ada"},
                {"name": "No Profile", "url": "https://example.com/none"},
            ]
        )
        ada = {
            "slug": "ada-lovelace",
            "title": "Ada Lovelace",
            "public_path": "/people/ada-lovelace/",
            "image_path": "/images/people/ada.jpg",
            "media_available": True,
            "summary": "Ada is a mathematician at the Analytical Engine.",
            "blocks": [{"kind": "paragraph", "text": "Ada wrote the first program."}],
            "links": [{"label": "LinkedIn", "url": "https://linkedin.com/in/ada"}],
        }
        with (
            mock.patch("content.catalogue.chip_people_by_slug", return_value={"ada-lovelace": ada}),
            mock.patch(
                "content.catalogue.chip_people_by_path",
                return_value={"/people/ada-lovelace/": ada},
            ),
        ):
            instructors = _family_instructors(family)

        self.assertEqual(len(instructors), 2)
        ada_record, none_record = instructors
        self.assertEqual(ada_record["key"], "ada-lovelace")
        self.assertEqual(ada_record["public_path"], "/people/ada-lovelace/")
        self.assertEqual(ada_record["role"], "Mathematician at the Analytical Engine")
        # The role already distils the bio's first sentence: nothing more.
        self.assertEqual(ada_record["line"], "")
        self.assertNotIn("bio_blocks", ada_record)
        self.assertNotIn("profile_links", ada_record)
        # No profile: the name, unlinked, no line.
        self.assertEqual(none_record["name"], "No Profile")
        self.assertEqual(none_record["public_path"], "")
        self.assertEqual(none_record["line"], "")

    def test_line_is_one_short_opening_sentence_only_without_a_role(self):
        from courses.views.course_page_context import _instructor_line

        def record(text, role=""):
            return {"role": role, "bio_blocks": ({"kind": "paragraph", "text": text},)}

        self.assertEqual(
            _instructor_line(record("Builds data tools. Also teaches.")), "Builds data tools."
        )
        self.assertEqual(_instructor_line(record("Builds data tools.", role="Engineer")), "")
        self.assertEqual(_instructor_line(record("A" * 200 + ". Short.")), "")
        self.assertEqual(_instructor_line({"role": "", "bio_blocks": ()}), "")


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
                summary="Build a pipeline.",
                url="/cohort/project",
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
        # The project is a program step with its one-line summary and no link
        # into the cohort (owner feedback 2026-12-06).
        self.assertEqual(
            [(row.label, row.value, row.url) for row in program.rows],
            [("Docker", "Containers.", ""), ("Project", "Build a pipeline.", "")],
        )

    def test_campaign_copy_supplies_only_the_intro(self):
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
        # ONE timeline from records (t4333u): the campaign's Dates copy is
        # never preferred -- only the cohort's own start/end renders, under
        # its own heading. Its "who this is for" prose is the family page's
        # own chapter, never repeated.
        self.assertEqual([section.heading for section in built.sections], ["Dates (2026 cohort)"])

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
        # The action names the cohort: the state-driven hero draws no pill.
        self.assertNotContains(response, '<span class="chip">')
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

    def test_instructors_are_the_compact_shared_people_block_in_a_grid(self):
        response = self.client.get(self.url)
        body = response.content.decode()
        section = body[body.index('class="family-chapter family-instructors"') :]
        section = section[: section.index("</section>")]

        # The shared people block (public/_person_about.html) events and
        # podcast guests use, compact: no bio, topics or outside links.
        self.assertIn(
            '<div class="card-grid card-grid-3 person-about-list family-instructor-grid">', section
        )
        self.assertEqual(section.count('<article class="person-about">'), 2)
        self.assertEqual(section.count('class="person-chip-lead person-about-credit"'), 2)
        self.assertNotIn("person-about-links", section)
        # Without a published profile: initials disc, plain name, no outside link.
        self.assertIn('<span class="person-chip-name">Ada Lovelace</span>', section)
        self.assertIn('<span class="person-chip-name">Alan Turing</span>', section)
        self.assertIn('person-chip-initials" aria-hidden="true">AT</span>', section)
        self.assertNotIn("https://example.com/ada", section)
