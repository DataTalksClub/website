"""The family page adopts the registration page's hero and sections (design review D3/D6).

One hero partial (courses/_course_hero.html), one section partial
(courses/_course_sections.html) over one section shape, built from the campaign
copy where it has it and from the family and cohort records otherwise.  The
spec strip, the About chapter, the Tools chapter, the mono syllabus card and
the closing panel are gone; instructors are the events' people block.
"""

from datetime import date, timedelta
from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from courses.course_page_content import (
    FamilyProjectAttempt,
    FamilySyllabusRow,
    ProgramUnit,
    family_course_sections,
)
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

    def test_instructor_role_distills_short_role_from_bio_without_role(self):
        from courses.views.course_page_context import _instructor_role

        record = {
            "name": "Mikhail Rozhkov",
            "role": "",
            "bio_blocks": (
                {
                    "kind": "paragraph",
                    "text": (
                        "Mikhail Rozhkov is Senior Product Manager for Serverless AI at Nebius "
                        "and an instructor of Production AI Agents for Generative Media."
                    ),
                },
            ),
        }
        self.assertEqual(
            _instructor_role(record), "Senior Product Manager for Serverless AI at Nebius"
        )


class FamilyCourseSectionsTests(SimpleTestCase):
    def test_records_fill_the_intro_and_the_one_program_and_schedule(self):
        cohort = SimpleNamespace(
            identifier="2027", start_date=date(2027, 1, 18), end_date=date(2027, 4, 12)
        )
        project = FamilySyllabusRow(
            index="",
            title="Project",
            is_project=True,
            attempts=(
                FamilyProjectAttempt(
                    title="Project",
                    url="/p/1",
                    submission_due=date(2027, 3, 22),
                    peer_review_due=date(2027, 3, 29),
                ),
            ),
        )

        built = family_course_sections(
            overview="A <b>free</b> course.\n\nTen weeks.",
            schedule_cohort=cohort,
            today=date(2027, 1, 1),
            modules=(ProgramUnit("Docker", "Containers.", "/m/1", date(2027, 1, 25)),),
            projects=(project,),
            tools=("Docker", "dbt"),
        )

        self.assertIn("<p>A &lt;b&gt;free&lt;/b&gt; course.</p>", str(built.intro_html))
        (program,) = built.sections
        self.assertEqual(
            (program.heading, program.slug, program.kind),
            ("Program and schedule", "course-program", "program_schedule"),
        )
        self.assertEqual(program.subline, "2027 cohort · 18 Jan 2027 – 12 Apr 2027 · Docker, dbt")
        self.assertEqual(
            [(row.kind, row.title, row.number) for row in program.rows],
            [
                ("milestone", "Course starts", ""),
                ("module", "Docker", "1"),
                ("project", "Project", ""),
                ("milestone", "Course ends", ""),
            ],
        )
        module = program.rows[1]
        self.assertEqual((module.url, module.summary), ("/m/1", "Containers."))
        self.assertEqual((module.when.label, module.when.text), ("Homework due", "Mon 25 Jan"))
        self.assertEqual(program.rows[2].url, "/p/1")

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
        # never preferred -- only the cohort's own start/end renders, in the
        # one program-and-schedule list. Its "who this is for" prose is the family page's
        # own chapter, never repeated.
        self.assertEqual([section.heading for section in built.sections], ["Program and schedule"])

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

    def test_the_intro_carries_a_facts_card_from_the_records(self):
        response = self.client.get(self.url)
        body = response.content.decode()
        start = body.index('<dl class="card course-facts">')
        card = body[start : body.index("</dl>", start)]

        self.assertLess(body.index('id="registration-about-heading"'), start)
        self.assertIn("<dt>Format</dt>", card)
        # The hero's one line says the length, the hours and the price, and
        # the card stays compact beside the intro (owner 2026-12-11: drop
        # Modules and Projects).
        for label in ("Length", "Time", "Modules", "Projects"):
            self.assertNotIn(f"<dt>{label}</dt>", card)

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


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class CourseFamilyViewerQueryBudgetTests(TestCase):
    """The logged-in family landing reads the learner's rows from the shared value.

    The public half is shared-cached (built by the background refresher), so a
    warm render is the session, the user and the shared-cache reads.  The
    learner's own rows -- enrollments, registrations, the invite code -- come
    from the per-learner value with no per-learner statement; the invitee
    count stays a live aggregate and runs only once the code exists.
    """

    #: Warm render budget: session + user + the shared-cache reads, with
    #: headroom for the process-local count TTLs.
    FAMILY_BUDGET = 4

    def test_done_state_renders_within_budget_and_without_repeated_reads(self):
        from django.contrib.auth import get_user_model
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from courses.models import CourseRegistration, Enrollment
        from test_support.cache_calls import count_cache_calls
        from test_support.course_catalog import make_family

        family = make_family("budget-zoomcamp", "Budget Zoomcamp")
        cohort = make_cohort(family, 2026, start_date=date(2026, 1, 6), homework_count=1)
        campaign = RegistrationCampaign.objects.create(
            slug="budget-zoomcamp",
            title="Budget Zoomcamp",
            current_course=cohort,
            is_active=True,
        )
        member = get_user_model().objects.create_user(
            username="budget-member@example.invalid", email="budget-member@example.invalid"
        )
        Enrollment.objects.create(student=member, course=cohort)
        CourseRegistration.objects.create(
            campaign=campaign,
            course=cohort,
            user=member,
            email=member.email,
            email_normalized=member.email.lower(),
            name="Budget Member",
            country="Germany",
            role=CourseRegistration.Role.DATA_ENGINEER,
            email_confirmed=True,
            email_confirmation_confirmed_at=timezone.now(),
        )
        self.client.force_login(member)
        url = reverse("course_family", kwargs={"course_slug": family.slug})
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.get(url).status_code, 200)
        with CaptureQueriesContext(connection) as captured, count_cache_calls() as calls:
            self.assertEqual(self.client.get(url).status_code, 200)
        sql = [query["sql"] for query in captured.captured_queries]
        registration_reads = [s for s in sql if 'FROM "courses_courseregistration"' in s]
        # The learner's own rows come from the shared value: no registration,
        # enrollment or invite-code statement on a warm render.  (The
        # confirmed-invitee count runs only once the invite code exists, which
        # this fixture never mints.)
        self.assertEqual(registration_reads, [], sql)
        self.assertFalse(any('"courses_invitecode"' in s for s in sql), sql)
        # A signed-in family GET never writes: any data-changing statement
        # would route the rest of the render to the primary and pin the
        # member's next requests there (``core.db_router``).
        from core.db_router import _is_write_sql

        self.assertEqual([s for s in sql if _is_write_sql(s)], [], sql)
        self.assertLessEqual(len(captured), self.FAMILY_BUDGET, sql)
        self.assertLessEqual(calls.total, 6, calls)
