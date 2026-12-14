"""The public course surfaces read the database, not a checked projection.

Issue #307: ``core.home_content.course_catalog`` and the featured panel used to read
``content/public_projection/courses.json``, so the homepage kept advertising the pinned
2025 cohorts while the database held live 2026 ones.  These tests build cohorts directly
rather than through ``courses.services.local_course_seed``, whose rows come from the same
pinned upstream revision that built the artefact and would therefore hide the defect.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from django.db import OperationalError, connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from content import catalogue
from core.home_content import course_band, course_catalog, featured_course
from courses.models.cohort import (
    CatalogLevel,
    Cohort,
    Course,
    DeliveryMode,
    RegistrationCampaign,
)
from courses.models.project import Project, ProjectSubmission
from test_support.course_catalog import (
    build_reviewed_catalog,
    drop_cohort,
    make_cohort,
    make_family,
    make_shared_modules,
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
#: The real checked projection now lives outside this repository, at
#: ~/prod/dtc-data/content-staging/ (see
#: _docs/architecture/database-only-content.md). This test only needs *a*
#: courses projection to exist and confirm nothing reads it -- the small
#: checked fixture courses/tests/fixtures/public_projection_courses.json
#: (a copy of what the real one holds for these same pinned editions) serves
#: that just as well without needing the external tree.
PROJECTION_COURSES = (
    REPOSITORY_ROOT / "courses" / "tests" / "fixtures" / "public_projection_courses.json"
)


class CourseCatalogSourceTests(TestCase):
    def test_the_checked_course_projection_has_no_runtime_reader(self) -> None:
        """The artefact stays in the tree, byte-identical, with nothing reading it."""

        self.assertTrue(PROJECTION_COURSES.exists())
        for module in (
            REPOSITORY_ROOT / "core/home_content.py",
            REPOSITORY_ROOT / "core/views.py",
            REPOSITORY_ROOT / "content/review_views.py",
        ):
            with self.subTest(module=module.name):
                source = module.read_text(encoding="utf-8")
                self.assertNotIn("catalogue.courses()", source)
                self.assertNotIn('review_projection()["course"]', source)

    def test_an_empty_database_renders_an_empty_catalogue_rather_than_raising(self) -> None:
        self.assertEqual(Cohort.objects.count(), 0)

        self.assertEqual(course_catalog(), ())

        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "data-featured-course")
        self.assertNotContains(response, 'class="card course-card')
        self.assertContains(response, "No free courses right now.")
        self.assertNotContains(response, "Active courses")

    def test_an_unreachable_database_still_answers_the_homepage(self) -> None:
        with mock.patch(
            "courses.services.public_course_catalog.visible_course_list_queryset",
            side_effect=OperationalError("unable to open database file"),
        ):
            self.assertEqual(course_catalog(), ())


class CourseCatalogProjectCountTests(TestCase):
    """The card counts distinct projects, the family page's semantics."""

    def _project(self, cohort: Cohort, slug: str, title: str) -> None:
        Project.objects.create(
            course=cohort,
            slug=slug,
            title=title,
            submission_due_date=timezone.now(),
            peer_review_due_date=timezone.now(),
        )

    def test_two_attempts_of_one_capstone_count_as_one_project(self) -> None:
        family = make_family("data-engineering-zoomcamp", "Data Engineering Zoomcamp")
        cohort = make_cohort(family, 2027)
        self._project(cohort, "capstone-1", "Capstone Project Attempt 1")
        self._project(cohort, "capstone-2", "Capstone Project Attempt 2")

        (card,) = course_catalog()

        self.assertEqual(card.project_count, 1)
        body = self.client.get(reverse("home")).content.decode()
        self.assertNotIn("2 projects", " ".join(body.split()))

    def test_distinct_projects_still_count_separately(self) -> None:
        family = make_family("ml-zoomcamp", "Machine Learning Zoomcamp")
        cohort = make_cohort(family, 2027)
        self._project(cohort, "midterm", "Midterm Project")
        self._project(cohort, "capstone-1", "Capstone Project Attempt 1")
        self._project(cohort, "capstone-2", "Capstone Project Attempt 2")

        (card,) = course_catalog()

        self.assertEqual(card.project_count, 2)


class CourseCatalogSelectionTests(TestCase):
    def test_homepage_catalogue_does_not_count_enrollments(self) -> None:
        make_cohort(make_family("unused-learner-count", "Sample course"), 2026)
        with CaptureQueriesContext(connection) as queries:
            self.assertTrue(course_catalog())
        self.assertFalse(any('"courses_enrollment"' in query["sql"] for query in queries))

    def test_each_family_shows_its_newest_visible_cohort(self) -> None:
        build_reviewed_catalog()

        by_family = {entry.family: entry for entry in course_catalog()}

        self.assertEqual(by_family["ml-zoomcamp"].public_path, "/courses/ml-zoomcamp/2026")
        self.assertEqual(by_family["ml-zoomcamp"].cohort_label, "2026 cohort")
        self.assertEqual(by_family["llm-zoomcamp"].public_path, "/courses/llm-zoomcamp/2026")
        self.assertEqual(by_family["de-zoomcamp"].public_path, "/courses/de-zoomcamp/2026")
        self.assertEqual(by_family["mlops-zoomcamp"].public_path, "/courses/mlops-zoomcamp/2025")
        self.assertEqual(by_family["sma-zoomcamp"].public_path, "/courses/sma-zoomcamp/2025")

    def test_the_ai_dev_tools_family_shows_one_2026_card(self) -> None:
        """Issue #308: AI Dev Tools used to arrive as two rows (``ai-dev-tools`` and
        ``ai-dev-tools-zoomcamp``); merged, one row shows its newest cohort like every
        other family."""

        build_reviewed_catalog()

        catalog = course_catalog()
        ai_dev_tools = [entry for entry in catalog if entry.family == "ai-dev-tools-zoomcamp"]

        self.assertEqual(len(ai_dev_tools), 1)
        self.assertEqual(ai_dev_tools[0].slug, "ai-dev-tools-zoomcamp-2026")
        self.assertEqual(ai_dev_tools[0].public_path, "/courses/ai-dev-tools-zoomcamp/2026")
        self.assertEqual(len(catalog), 6)
        self.assertEqual([entry.title for entry in catalog].count("AI Dev Tools Zoomcamp"), 1)

    def test_a_hidden_cohort_falls_back_to_the_previous_edition(self) -> None:
        family = make_family("solo-zoomcamp", "Solo Zoomcamp")
        make_cohort(family, 2025, start_date=date(2025, 3, 1))
        make_cohort(family, 2026, start_date=date(2026, 3, 1), visible=False)

        by_family = {entry.family: entry for entry in course_catalog()}

        self.assertEqual(by_family["solo-zoomcamp"].public_path, "/courses/solo-zoomcamp/2025")

    def test_a_hidden_course_leaves_the_catalogue_entirely(self) -> None:
        family = make_family("hidden-zoomcamp", "Hidden Zoomcamp", visible=False)
        make_cohort(family, 2026)

        self.assertEqual(course_catalog(), ())

    def test_a_family_absent_from_the_presentation_table_still_renders(self) -> None:
        family = make_family("newcomer-zoomcamp", "Newcomer Zoomcamp")
        make_cohort(family, 2026, start_date=date(2026, 4, 2), homework_count=2)

        catalog = course_catalog()

        self.assertEqual(len(catalog), 1)
        self.assertEqual(catalog[0].title, "Newcomer Zoomcamp")
        self.assertEqual(catalog[0].public_path, "/courses/newcomer-zoomcamp/2026")

    def test_two_cohorts_in_one_year_resolve_deterministically(self) -> None:
        family = make_family("twin-zoomcamp", "Twin Zoomcamp")
        make_cohort(family, 2025, start_date=date(2025, 1, 1))
        # Same family, same year is barred by a unique constraint, so the tie is between
        # the newest year and an older one that started later in the calendar.
        later = make_cohort(family, 2026, slug="twin-zoomcamp-b", start_date=date(2026, 1, 1))

        catalog = course_catalog()

        self.assertEqual(catalog[0].slug, later.slug)

    def test_only_visible_cohorts_of_visible_courses_are_counted(self) -> None:
        build_reviewed_catalog()

        catalog = course_catalog()

        visible = set(
            Cohort.objects.filter(visible=True, course__visible=True).values_list("slug", flat=True)
        )
        for entry in catalog:
            with self.subTest(entry=entry.slug):
                self.assertIn(entry.slug, visible)


class HomepageCourseRenderingTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        build_reviewed_catalog()

    def test_the_homepage_links_every_family_card_to_its_family_page(self) -> None:
        """The band's cards go where the ``/courses`` cards go: the family page.

        A card states the family's state, and the family page is the one that offers
        the matching registration whichever edition it is for; a cohort page could be
        a closed edition's.  No superseded cohort is linked either.
        """

        response = self.client.get(reverse("home"))
        body = response.content.decode()
        scroller = body[body.index('id="catalog-scroller"') :]
        scroller = scroller[: scroller.index("</section>")]

        self.assertEqual(response.status_code, 200)
        for family in (
            "ml-zoomcamp",
            "llm-zoomcamp",
            "de-zoomcamp",
            "mlops-zoomcamp",
            "sma-zoomcamp",
        ):
            with self.subTest(family=family):
                self.assertIn(f'href="/courses/{family}"', scroller)
        self.assertNotRegex(scroller, r'href="/courses/[a-z-]+/\d{4}"')
        for superseded in (
            "/courses/ml-zoomcamp/2025",
            "/courses/llm-zoomcamp/2025",
        ):
            with self.subTest(superseded=superseded):
                self.assertNotIn(f'href="{superseded}"', body)

    def test_every_course_link_on_the_homepage_resolves(self) -> None:
        body = self.client.get(reverse("home")).content.decode()

        for entry in course_catalog():
            # The featured family's panel and every other family's card alike
            # link the family page.  It answers 200.
            path = entry.family_path
            with self.subTest(path=path):
                self.assertTrue(path)
                self.assertEqual(self.client.get(path).status_code, 200)
                self.assertIn(f'href="{path}"', body)

    def test_the_featured_panel_omits_a_zero_project_count(self) -> None:
        response = self.client.get(reverse("home"))
        body = response.content.decode()

        featured = body[body.index("data-featured-course") :]
        featured = featured[: featured.index("catalog-scroller")]

        self.assertIn("4 homework assignments", " ".join(featured.split()))
        self.assertNotIn("0 project", featured)
        self.assertIn("certificate of completion", featured)
        self.assertEqual(body.count("data-featured-course"), 1)

    def test_the_featured_panel_counts_modules_from_the_database(self) -> None:
        """The advertised module count follows the cohort's imported curriculum.

        The panel's editorial summary once carried a hand-written "Six modules", taken
        from the previous edition's docs page, while the database held the 2026 cohort's
        four.  The count is a database fact now, so the two cannot disagree.
        """

        body = self.client.get(reverse("home")).content.decode()
        featured = body[body.index("data-featured-course") :]
        featured = " ".join(featured[: featured.index("catalog-scroller")].split())

        self.assertIn("4 modules ·", featured)
        self.assertNotIn("Six modules", featured)

    def test_the_featured_panel_omits_a_module_count_the_database_lacks(self) -> None:
        """A cohort whose curriculum is not imported yet claims no modules at all."""

        drop_cohort("ai-dev-tools-zoomcamp-2026")
        family = Course.objects.get(slug="ai-dev-tools-zoomcamp")
        make_cohort(family, 2026, start_date=date(2026, 8, 31), homework_count=4, featured=True)

        body = self.client.get(reverse("home")).content.decode()
        featured = body[body.index("data-featured-course") :]
        featured = " ".join(featured[: featured.index("catalog-scroller")].split())

        self.assertNotIn("0 module", featured)
        self.assertNotIn("module", featured)
        self.assertIn("4 homework assignments", featured)

    def test_the_featured_panel_makes_a_single_count_singular(self) -> None:
        drop_cohort("ai-dev-tools-zoomcamp-2026")
        family = Course.objects.get(slug="ai-dev-tools-zoomcamp")
        make_cohort(
            family,
            2026,
            start_date=date(2026, 8, 31),
            homework_count=1,
            project_count=1,
            featured=True,
        )

        body = self.client.get(reverse("home")).content.decode()
        featured = body[body.index("data-featured-course") :]
        featured = " ".join(featured[: featured.index("catalog-scroller")].split())

        self.assertIn("1 homework assignment ·", featured)
        self.assertIn("1 project ·", featured)

    def test_no_course_or_cohort_description_markup_reaches_the_page(self) -> None:
        family = Course.objects.get(slug="ai-dev-tools-zoomcamp")
        family.description = (
            '<img src="https://example.invalid/banner.png"> '
            "See https://courses.datatalks.club/ai-dev-tools-zoomcamp/"
        )
        family.save(update_fields=["description"])
        cohort = Cohort.objects.get(slug="ai-dev-tools-zoomcamp-2026")
        cohort.description = "The 2026 live delivery of AI Dev Tools Zoomcamp."
        cohort.save(update_fields=["description"])

        body = self.client.get(reverse("home")).content.decode()

        # The planted canary is the full banner URL: the synthetic testimonial
        # attributions legitimately carry other example.invalid links.
        self.assertNotIn("example.invalid/banner.png", body)
        self.assertNotIn("courses.datatalks.club", body)
        self.assertNotIn("live delivery of AI Dev Tools Zoomcamp", body)

    def test_the_closing_line_counts_the_cards_it_stands_under(self) -> None:
        body = self.client.get(reverse("home")).content.decode()

        rendered_cards = body.count('class="card course-card')
        featured = 1 if "data-featured-course" in body else 0
        self.assertEqual(rendered_cards + featured, 6)
        text = " ".join(body.split())
        self.assertIn("Free courses, 155,000+ subscribers and 100,000+ people in Slack", text)
        self.assertNotIn("people learning with you", text)
        # The subscriber count also stays under the newsletter heading.
        self.assertIn("Join 155,000+ subscribers to our weekly newsletter.", text)
        self.assertIn("Open the newsletter page →", text)
        self.assertNotIn("or open the newsletter page →", text)
        self.assertNotIn("One weekly email with community news, events, and courses.", text)


def _edit(cohort: Cohort, **fields: object) -> Cohort:
    for name, value in fields.items():
        setattr(cohort, name, value)
    cohort.save(update_fields=list(fields))
    return cohort


def _campaign(slug: str, *, current_course: Cohort | None = None) -> RegistrationCampaign:
    return RegistrationCampaign.objects.create(
        slug=slug,
        title=slug,
        edition_label="next cohort",
        current_course=current_course,
    )


def _registration_url(slug: str) -> str:
    return f"https://courses.datatalks.club/register/{slug}/"


class HomepageCourseStateTests(TestCase):
    """Each band card says the family's state as ``/courses`` reads it, and its facts.

    Dates are set around today rather than frozen: the state is a reading of the
    records against the current date, so the fixtures say "ended last month" the way
    production rows do.
    """

    def setUp(self) -> None:
        super().setUp()
        self.today = timezone.localdate()

    def _entry(self, family_slug: str):
        return next(entry for entry in course_catalog() if entry.family == family_slug)

    def _day(self, offset: int) -> date:
        return self.today + timedelta(days=offset)

    @staticmethod
    def _written(value: date) -> str:
        return f"{value:%B} {value.day}, {value:%Y}"

    def test_a_running_cohort_says_so_and_names_its_end_date(self) -> None:
        family = make_family("running-zoomcamp", "Running Zoomcamp")
        make_cohort(family, self.today.year, start_date=self._day(-30))
        _edit(Cohort.objects.get(course=family), end_date=self._day(40))

        entry = self._entry("running-zoomcamp")

        self.assertEqual(entry.state, "active")
        self.assertEqual(
            entry.state_label,
            f"Running now \u00b7 ends {self._written(self._day(40))}",
        )

    def test_a_running_cohort_without_an_end_date_omits_the_date_clause(self) -> None:
        family = make_family("open-ended-zoomcamp", "Open Ended Zoomcamp")
        make_cohort(family, self.today.year, start_date=self._day(-30))

        self.assertEqual(self._entry("open-ended-zoomcamp").state_label, "Running now")

    def test_open_registration_with_a_real_date_names_the_start(self) -> None:
        family = make_family("upcoming-zoomcamp", "Upcoming Zoomcamp")
        cohort = make_cohort(family, self._day(37).year, start_date=self._day(37))
        _campaign("upcoming-zoomcamp", current_course=cohort)
        _edit(cohort, registration_url=_registration_url("upcoming-zoomcamp"))

        entry = self._entry("upcoming-zoomcamp")

        self.assertEqual(entry.state, "open_dated")
        self.assertEqual(entry.state_label, f"Starts {self._written(self._day(37))}")

    def test_an_open_campaign_for_an_undated_next_cohort_says_register_now(self) -> None:
        family = make_family("waiting-zoomcamp", "Waiting Zoomcamp")
        cohort = make_cohort(family, self._day(-200).year, start_date=self._day(-200))
        _campaign("waiting-zoomcamp")
        _edit(
            cohort,
            end_date=self._day(-90),
            finished=True,
            registration_url=_registration_url("waiting-zoomcamp"),
        )

        entry = self._entry("waiting-zoomcamp")

        self.assertEqual(entry.state, "open_undated")
        self.assertEqual(entry.state_label, "Next cohort: register now")
        # The card goes to the family page, which offers that registration; the
        # finished cohort's own page would open on a closed edition.
        self.assertEqual(entry.family_path, "/courses/waiting-zoomcamp")
        body = self.client.get(reverse("home")).content.decode()
        scroller = body[body.index('id="catalog-scroller"') :]
        self.assertIn('href="/courses/waiting-zoomcamp"', scroller)
        self.assertNotIn(f'href="{entry.public_path}"', scroller)

    def test_a_self_paced_family_says_self_paced(self) -> None:
        family = make_family("solo-zoomcamp", "Solo Zoomcamp")
        cohort = make_cohort(family, self._day(-400).year, start_date=self._day(-400))
        _edit(cohort, delivery_mode=DeliveryMode.SELF_PACED.value)

        entry = self._entry("solo-zoomcamp")

        self.assertEqual(entry.state, "self_paced")
        self.assertEqual(entry.state_label, "Self-paced")

    def test_a_finished_family_with_nothing_open_says_finished(self) -> None:
        family = make_family("done-zoomcamp", "Done Zoomcamp")
        cohort = make_cohort(family, self._day(-200).year, start_date=self._day(-200))
        _edit(cohort, end_date=self._day(-90), finished=True)

        entry = self._entry("done-zoomcamp")

        self.assertEqual(entry.state, "archived")
        self.assertEqual(entry.state_label, "Finished \u00b7 materials open")

    def test_an_ended_cohort_nobody_flagged_finished_is_not_called_running(self) -> None:
        """``finished`` is set by hand upstream; a past end date speaks for itself."""

        family = make_family("unflagged-zoomcamp", "Unflagged Zoomcamp")
        cohort = make_cohort(family, self._day(-200).year, start_date=self._day(-200))
        _edit(cohort, end_date=self._day(-90))

        entry = self._entry("unflagged-zoomcamp")

        self.assertEqual(entry.state_label, "Finished \u00b7 materials open")
        self.assertNotIn("Running", entry.state_label)

    def test_a_listed_cohort_that_has_not_started_is_not_called_running(self) -> None:
        family = make_family("announced-zoomcamp", "Announced Zoomcamp")
        make_cohort(family, self._day(20).year, start_date=self._day(20))

        self.assertEqual(
            self._entry("announced-zoomcamp").state_label,
            f"Starts {self._written(self._day(20))}",
        )

    def test_the_facts_line_shows_what_the_records_hold_and_nothing_else(self) -> None:
        full = make_family("full-zoomcamp", "Full Zoomcamp")
        full.catalog_level = CatalogLevel.choices[0][0]
        full.save(update_fields=["catalog_level"])
        # Five modules, one project to pass: (5 + 1) + 3 = 9 weeks.
        make_shared_modules(full, 5)
        make_cohort(full, self.today.year, start_date=self._day(-30))
        partial = make_family("partial-zoomcamp", "Partial Zoomcamp")
        make_shared_modules(partial, 1)
        _edit(
            make_cohort(partial, self._day(-200).year, start_date=self._day(-200)),
            end_date=self._day(-90),
            finished=True,
        )
        bare = make_family("bare-zoomcamp", "Bare Zoomcamp")
        _edit(
            make_cohort(bare, self._day(-200).year, start_date=self._day(-200)),
            end_date=self._day(-90),
            finished=True,
        )

        self.assertEqual(
            self._entry("full-zoomcamp").facts,
            (CatalogLevel.choices[0][1], "9 weeks", "Live cohort running"),
        )
        # A finished live cohort and none announced: the family's state
        # (courses/course_state.py) is "between cohorts".
        self.assertEqual(
            self._entry("partial-zoomcamp").facts, ("5 weeks", "Self-paced until the next cohort")
        )
        self.assertEqual(self._entry("bare-zoomcamp").facts, ("Self-paced until the next cohort",))

        body = self.client.get(reverse("home")).content.decode()
        cards = {
            title: card
            for card in body.split('<article class="card course-card')[1:]
            for title in re.findall(r"<h3>([^<]+)</h3>", card.split("</article>")[0])
        }
        full_card = " ".join(cards["Full Zoomcamp"].split("</article>")[0].split())
        self.assertIn(
            f"<span>{CatalogLevel.choices[0][1]}</span> <span>9 weeks</span> "
            "<span>Live cohort running</span>",
            full_card,
        )
        self.assertIn('<p class="course-cohort">Running now</p>', full_card)
        bare_card = cards["Bare Zoomcamp"].split("</article>")[0]
        self.assertIn("<span>Self-paced until the next cohort</span>", " ".join(bare_card.split()))
        self.assertNotIn("weeks", bare_card)
        self.assertNotIn("None", bare_card)

    def test_a_recorded_family_says_its_cohorts_span_on_its_card(self) -> None:
        # DE Zoomcamp 2027: its six modules would say 10 weeks, but it runs 12
        # (18 Jan to 12 Apr, through the final review) and is recorded to say so.
        family = make_family("de-zoomcamp", "Data Engineering Zoomcamp")
        family.catalog_duration_from_cohort_dates = True
        family.save(update_fields=["catalog_duration_from_cohort_dates"])
        make_shared_modules(family, 6)
        _edit(
            make_cohort(family, self._day(20).year, start_date=self._day(20)),
            end_date=self._day(20 + 84),
        )

        self.assertIn("12 weeks", self._entry("de-zoomcamp").facts)

    def test_the_homepage_facts_are_the_courses_catalogue_cards_facts(self) -> None:
        """One reading: the band and ``/courses`` cannot disagree about a family."""

        build_reviewed_catalog()
        family = Course.objects.get(slug="ml-zoomcamp")
        family.catalog_level = CatalogLevel.choices[0][0]
        family.github_repo_url = "https://github.com/DataTalksClub/machine-learning-zoomcamp"
        family.save(update_fields=["catalog_level", "github_repo_url"])
        make_shared_modules(family, 9)

        home = {entry.family: entry for entry in course_catalog()}
        catalogue_cards = self.client.get(reverse("course_list")).context["catalog_cards"]

        self.assertEqual(len(catalogue_cards), len(home))
        for card in catalogue_cards:
            with self.subTest(family=card.family.slug):
                self.assertEqual(home[card.family.slug].facts, card.facts)
                self.assertEqual(home[card.family.slug].state, card.kind)
        self.assertEqual(len(home["ml-zoomcamp"].facts), 3)

    def test_the_band_no_longer_prints_a_bare_cohort_year(self) -> None:
        build_reviewed_catalog()

        body = self.client.get(reverse("home")).content.decode()
        scroller = body[body.index('id="catalog-scroller"') :]
        scroller = scroller[: scroller.index("</section>")]

        self.assertIn('<h2 id="courses-heading">Free courses</h2>', body)
        self.assertNotIn("Active courses", body)
        self.assertNotRegex(scroller, r"\d{4} cohort")
        self.assertEqual(scroller.count('class="course-cohort"'), 5)


class HomepageCourseOrderTests(TestCase):
    """The band reads in the ``/courses`` order, with the featured cohort lifted out."""

    def setUp(self) -> None:
        super().setUp()
        today = timezone.localdate()
        self.today = today

        def day(offset: int) -> date:
            return today + timedelta(days=offset)

        # Reviewed family order is ai-dev-tools, de, llm, ml, mlops, sma; the states are
        # dealt so that order and the state order disagree.
        finished = make_cohort(
            make_family("de-zoomcamp", "Data Engineering Zoomcamp"),
            day(-300).year,
            start_date=day(-300),
        )
        _edit(finished, end_date=day(-200), finished=True)
        running = make_cohort(
            make_family("llm-zoomcamp", "LLM Zoomcamp"), day(-20).year, start_date=day(-20)
        )
        _edit(running, end_date=day(50))
        undated = make_cohort(
            make_family("ml-zoomcamp", "Machine Learning Zoomcamp"),
            day(-300).year,
            start_date=day(-300),
        )
        _campaign("ml-zoomcamp")
        _edit(
            undated,
            end_date=day(-200),
            finished=True,
            registration_url=_registration_url("ml-zoomcamp"),
        )
        self_paced = make_cohort(
            make_family("mlops-zoomcamp", "MLOps Zoomcamp"), day(-500).year, start_date=day(-500)
        )
        _edit(self_paced, delivery_mode=DeliveryMode.SELF_PACED.value)
        dated = make_cohort(
            make_family("sma-zoomcamp", "Stock Markets Analytics Zoomcamp"),
            day(30).year,
            start_date=day(30),
        )
        _campaign("sma-zoomcamp", current_course=dated)
        _edit(dated, registration_url=_registration_url("sma-zoomcamp"))
        make_cohort(
            make_family("newcomer-zoomcamp", "Newcomer Zoomcamp"),
            day(-10).year,
            start_date=day(-10),
        )

    def test_open_registration_first_then_running_then_self_paced_and_finished(self) -> None:
        catalog = course_catalog()

        band = course_band(catalog, featured_course(catalog))

        self.assertEqual(
            [(entry.family, entry.state, entry.display_state) for entry in band],
            [
                ("ml-zoomcamp", "open_undated", "open"),
                ("sma-zoomcamp", "open_dated", "open"),
                ("llm-zoomcamp", "active", "running"),
                ("newcomer-zoomcamp", "active", "running"),
                ("mlops-zoomcamp", "self_paced", "self_paced"),
                ("de-zoomcamp", "archived", "finished"),
            ],
        )

    def test_an_ended_cohort_nobody_flagged_finished_sorts_after_a_running_one(self) -> None:
        """The band is ordered by the words on the card, not by ``kind`` alone.

        Data Engineering comes before LLM in the reviewed family order and both are
        ``active`` to ``/courses``; the one whose end date has passed prints
        "Finished" and so stands with the finished families, after everything running.
        """

        Cohort.objects.filter(course__slug="de-zoomcamp").update(finished=False)

        catalog = course_catalog()
        band = course_band(catalog, featured_course(catalog))
        by_family = {entry.family: entry for entry in band}
        families = [entry.family for entry in band]

        self.assertEqual(by_family["de-zoomcamp"].state, "active")
        self.assertEqual(by_family["llm-zoomcamp"].state, "active")
        self.assertEqual(by_family["de-zoomcamp"].state_label, "Finished \u00b7 materials open")
        self.assertEqual(by_family["de-zoomcamp"].display_state, "finished")
        self.assertLess(families.index("llm-zoomcamp"), families.index("de-zoomcamp"))
        self.assertLess(families.index("newcomer-zoomcamp"), families.index("de-zoomcamp"))
        self.assertEqual(families[-1], "de-zoomcamp")

    def test_only_the_finished_state_line_is_muted(self) -> None:
        body = self.client.get(reverse("home")).content.decode()
        scroller = body[body.index('id="catalog-scroller"') :]
        scroller = scroller[: scroller.index("</section>")]

        self.assertEqual(
            re.findall(r'<p class="(course-cohort[^"]*)">([^<]+)</p>', scroller)[-2:],
            [
                ("course-cohort", "Self-paced"),
                ("course-cohort course-cohort-finished", "Finished \u00b7 materials open"),
            ],
        )
        self.assertEqual(scroller.count("course-cohort-finished"), 1)

    def test_the_rendered_cards_follow_that_order(self) -> None:
        body = self.client.get(reverse("home")).content.decode()
        scroller = body[body.index('id="catalog-scroller"') :]
        scroller = scroller[: scroller.index("</section>")]

        self.assertEqual(
            re.findall(r"<h3>([^<]+)</h3>", scroller),
            [
                "Machine Learning Zoomcamp",
                "Stock Markets Analytics Zoomcamp",
                "LLM Zoomcamp",
                "Newcomer Zoomcamp",
                "MLOps Zoomcamp",
                "Data Engineering Zoomcamp",
            ],
        )

    def test_the_featured_cohort_keeps_its_panel_and_leaves_the_cards(self) -> None:
        Cohort.objects.filter(course__slug="llm-zoomcamp").update(featured=True)

        catalog = course_catalog()
        featured = featured_course(catalog)
        band = course_band(catalog, featured)
        body = self.client.get(reverse("home")).content.decode()
        scroller = body[body.index('id="catalog-scroller"') :]
        scroller = scroller[: scroller.index("</section>")]

        assert featured is not None
        self.assertEqual(featured.family, "llm-zoomcamp")
        self.assertNotIn("llm-zoomcamp", [entry.family for entry in band])
        self.assertEqual(len(band), len(catalog) - 1)
        self.assertEqual(body.count("data-featured-course"), 1)
        self.assertNotIn("LLM Zoomcamp", scroller)
        self.assertIn(
            "Free courses, 155,000+ subscribers and 100,000+ people in Slack",
            " ".join(body.split()),
        )

    def test_the_catalogue_costs_the_same_however_many_families_exist(self) -> None:
        def queries() -> int:
            with CaptureQueriesContext(connection) as captured:
                course_catalog()
            return len(captured.captured_queries)

        before = queries()
        for index in range(5):
            family = make_family(f"extra-{index}-zoomcamp", f"Extra {index} Zoomcamp")
            make_cohort(family, self.today.year - 1)
            make_cohort(family, self.today.year)

        # Cohorts, their build items, every family's campaigns, every
        # cohort's last deadline, and every family's modules and homework for
        # its length, and every cohort's project titles (attempts of one project
        # count once): seven reads, none of them per family.
        self.assertEqual(before, 7)
        self.assertEqual(queries(), before)

    def test_a_failed_state_read_leaves_the_cards_without_their_state_lines(self) -> None:
        with mock.patch(
            "courses.services.course_catalog_cards.active_campaigns_for_cohorts",
            side_effect=OperationalError("no such table"),
        ):
            catalog = course_catalog()
            response = self.client.get(reverse("home"))

        self.assertEqual(len(catalog), 6)
        self.assertEqual({entry.state_label for entry in catalog}, {""})
        self.assertEqual({entry.facts for entry in catalog}, {()})
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'class="course-cohort"')
        self.assertContains(response, 'class="card course-card', count=6)


class CourseSitemapSourceTests(TestCase):
    """The courses sitemap has always been database-backed; keep it that way."""

    def test_no_course_sitemap_entry_comes_from_the_checked_projection(self) -> None:
        build_reviewed_catalog()
        projection_paths = {str(record["public_path"]) for record in catalogue.courses()}
        self.assertTrue(projection_paths)

        response = self.client.get("/sitemaps/courses.xml")
        self.assertEqual(response.status_code, 200)
        locations = set(
            re.findall(r"<loc>https://datatalks\.club([^<]*)</loc>", response.content.decode())
        )

        self.assertTrue(locations)
        self.assertEqual(locations & projection_paths, set())
        # Every course entry is a family path the database supplied; none is a
        # `<family>/<year>` path taken from the artefact, and none is a hardcoded
        # per-cohort route.
        family_slugs = set(
            Cohort.objects.filter(visible=True, course__visible=True).values_list(
                "course__slug", flat=True
            )
        )
        gallery_slugs = set(
            ProjectSubmission.objects.filter(
                passed=True,
                volunteer_review_only=False,
                project__course__visible=True,
                project__course__course__visible=True,
            ).values_list("project__course__course__slug", flat=True)
        )
        # One gallery, /courses/projects; no per-course gallery entries.
        galleries = {"/courses/projects"} if gallery_slugs else set()
        self.assertEqual(
            locations,
            {"/courses"} | {f"/courses/{slug}" for slug in family_slugs} | galleries,
        )
