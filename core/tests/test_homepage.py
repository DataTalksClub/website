import json
import re
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.staticfiles.storage import staticfiles_storage
from django.db import OperationalError, connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse
from django.utils import timezone
from django.utils.html import escape

from core import views as core_views
from core.home_content import (
    COURSE_FAMILIES,
    course_catalog,
)
from courses.models.cohort import Cohort, Course
from courses.models.testimonial import Testimonial, TestimonialPlacement
from courses.services.testimonials import homepage_testimonials
from courses.views.course import course_view
from courses.views.course_aliases import legacy_course_redirect
from courses.views.course_list import course_list
from courses.views.family_primary_action import PROGRAM_ANCHOR
from test_support.cache_calls import count_cache_calls
from test_support.course_catalog import build_reviewed_catalog
from test_support.css_rules import foreign_stylesheets, links_the_design_system

FEATURED_FAMILY = "ai-dev-tools-zoomcamp"

REPO_ROOT = Path(__file__).resolve().parents[2]
ADOPTED_COURSE_LIST_TEMPLATE = (REPO_ROOT / "courses/templates/courses/course_list.html").resolve()
ADOPTED_COURSE_DETAIL_TEMPLATE = (REPO_ROOT / "courses/templates/courses/course.html").resolve()


class FeaturedBuildPanelTests(TestCase):
    """The mint "What you'll build" panel prints the featured cohort's own rows.

    Two generations of wrong copy shipped here while the words lived in Python.
    The first advertised a multi-agent/RAG curriculum and "small groups of 6-8
    people", which describes no DataTalks.Club course.  The second described the
    2025 edition because it had been copied from a course-wide docs page that
    still enumerates the 2025 modules.  Neither could be caught by looking at the
    panel, because nothing tied its sentences to the cohort they claimed to be
    about.

    The copy is now ``Cohort.delivery_format``, ``Cohort.promo_summary`` and the
    cohort's ordered ``CohortBuildItem`` rows, so the panel can only say what the
    cohort it advertises says.  What is checked here is exactly that: it prints
    those rows, and it prints nothing where there are none.
    """

    def setUp(self) -> None:
        super().setUp()
        self.cohorts = build_reviewed_catalog()
        self.featured = self.cohorts["ai-dev-tools-zoomcamp"]

    def _panel(self) -> str:
        response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        panel = body[body.index("data-featured-course") :]
        return panel[: panel.index("catalog-scroller")]

    def test_the_panel_prints_the_featured_cohort_s_own_summary(self) -> None:
        response = self.client.get(reverse("home"))

        self.assertContains(response, escape(self.featured.promo_summary))

    def test_the_panel_prints_every_build_item_in_the_cohort_s_order(self) -> None:
        items = [item.text for item in self.featured.build_items.order_by("position")]
        self.assertTrue(items)

        panel = self._panel()

        offsets = []
        for item in items:
            rendered = escape(item[0].upper() + item[1:])
            with self.subTest(item=item):
                self.assertIn(rendered, panel)
            offsets.append(panel.index(rendered))
        self.assertEqual(offsets, sorted(offsets))

    def test_the_summary_leaves_the_module_count_to_the_database(self) -> None:
        """A sentence stating its own count is what shipped the 2025 curriculum.

        The count is rendered beside the homework and project counts from
        ``CatalogCourse.module_count``, so it cannot drift from the curriculum
        the site holds.
        """

        self.assertNotIn("module", self.featured.promo_summary)
        self.assertEqual(
            next(
                entry.module_count for entry in course_catalog() if entry.family == FEATURED_FAMILY
            ),
            self.featured.modules.count(),
        )

    def test_a_cohort_with_no_promo_copy_draws_no_panel_copy(self) -> None:
        """The absent state is empty, never copy borrowed from somewhere else."""

        self.featured.build_items.all().delete()
        Cohort.objects.filter(pk=self.featured.pk).update(promo_summary="", delivery_format="")

        panel = self._panel()

        self.assertNotIn("build-note", panel)
        for item in (
            "a Django app built from a specification",
            "an observability stack",
            "AI-native development",
        ):
            with self.subTest(item=item):
                self.assertNotIn(item, panel)

    def test_the_panel_carries_no_retired_claim(self) -> None:
        panel = self._panel()

        for retired in (
            "small groups of 6-8 people",
            "six modules",
            "n8n",
            "multi-agent",
            "retrieval-augmented generation",
        ):
            with self.subTest(retired=retired):
                self.assertNotIn(retired, panel)


class CatalogCardTests(TestCase):
    """The catalogue cards carry the course title, not an uppercase category pill."""

    def setUp(self) -> None:
        # The cards are database rows now, so the families have to exist to be shown.
        super().setUp()
        build_reviewed_catalog()

    def test_catalog_cards_drop_the_category_pill_and_keep_the_new_cohort_chip(self) -> None:
        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        scroller = body[body.index('id="catalog-scroller"') :]
        scroller = scroller[: scroller.index("</section>")]

        self.assertNotIn("chip", scroller)
        self.assertNotIn("featured-badges", body)
        for family, title in COURSE_FAMILIES:
            if family == FEATURED_FAMILY:
                continue
            with self.subTest(family=family):
                self.assertIn(escape(title), scroller)

        # The featured cohort keeps its own chip; only the category pills went.
        self.assertIn('<span class="chip chip-ink">New cohort</span>', body)


class FeaturedFlagTests(TestCase):
    """The featured panel shows the cohort an editor flagged, and nothing else decides it."""

    def setUp(self) -> None:
        super().setUp()
        self.cohorts = build_reviewed_catalog()

    def _body(self) -> str:
        response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_no_flagged_cohort_draws_no_panel_and_keeps_every_family_a_card(self) -> None:
        Cohort.objects.update(featured=False)

        body = self._body()

        self.assertNotIn("data-featured-course", body)
        scroller = body[body.index('id="catalog-scroller"') :]
        scroller = scroller[: scroller.index("</section>")]
        for _family, title in COURSE_FAMILIES:
            with self.subTest(title=title):
                self.assertIn(escape(title), scroller)

    def test_the_flagged_cohort_is_featured_and_leaves_the_cards(self) -> None:
        Cohort.objects.update(featured=False)
        Cohort.objects.filter(pk=self.cohorts["de-zoomcamp"].pk).update(featured=True)

        body = self._body()

        panel = body[body.index("data-featured-course") :]
        panel, scroller = panel.split('id="catalog-scroller"', 1)
        self.assertIn("Data Engineering Zoomcamp", panel)
        cards = scroller.split("</section>")[0]
        self.assertNotIn("Data Engineering Zoomcamp", cards)
        self.assertIn("AI Dev Tools Zoomcamp", scroller)

    def test_only_one_cohort_can_be_featured(self) -> None:
        from django.db import IntegrityError, transaction

        with self.assertRaises(IntegrityError), transaction.atomic():
            Cohort.objects.filter(pk=self.cohorts["de-zoomcamp"].pk).update(featured=True)


class MainHomepageRoutingTests(TestCase):
    def test_member_stories_keep_titles_country_only_and_requested_order(self) -> None:
        """Every seeded row renders on the page, in the order the query returns it.

        The exact six names and attributions are the real reviewed corpus's own
        content (test_support/fixtures/reference/homepage_testimonials.json
        carries a small synthetic set instead in the ordinary test suite), so
        this checks the row-to-page contract structurally rather than pinning
        specific real names.
        """

        stories = homepage_testimonials()
        self.assertEqual(len(stories), 6)
        for story in stories:
            with self.subTest(position=story.position):
                self.assertTrue(story.name.strip())
                self.assertTrue(story.attribution.strip())

        response = self.client.get(reverse("home"))
        for story in stories:
            with self.subTest(name=story.name):
                self.assertContains(response, story.name)
                self.assertContains(response, escape(story.attribution))

    def test_jam_challenge_meta_tag_is_in_head(self) -> None:
        response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 200)
        head = response.content.decode().split("</head>", 1)[0]
        self.assertIn('<meta name="jam-challenge" content="jam-444e28b0f5">', head)

    def test_root_uses_the_shared_course_platform_shell(self) -> None:
        # The catalogue and featured panel read ``courses.Course`` / ``courses.Cohort``,
        # so the families this asserts are built here rather than taken from
        # ``courses.services.local_course_seed``, whose rows are pinned to one revision.
        build_reviewed_catalog()
        self.assertEqual(reverse("home"), "/")
        self.assertIs(resolve("/").func, core_views.home)
        # /unified/ is the deployment's rendered-page probe and serves the same
        # view, so production robots keeps it out of the index (core.views).
        self.assertIs(resolve("/unified/").func, core_views.home)
        self.assertIn("Disallow: /unified/\n", core_views.PRODUCTION_ROBOTS_BODY)

        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-Robots-Tag"], "noindex, nofollow")
        self.assertContains(response, "DataTalks.Club")
        self.assertContains(
            response,
            "Free courses and a community for learning data and AI",
        )
        self.assertContains(response, "Explore free courses")
        self.assertContains(response, "Create free account")
        self.assertContains(
            response,
            '<a class="cta cta-secondary interactive-lift" '
            f'href="{reverse("account_signup")}">Create free account</a>',
            html=True,
        )
        # The hero's fine print only repeated the lede (courses, homework, Slack).
        self.assertNotContains(
            response,
            "Free account: access to courses, homework submissions, and Slack.",
        )
        self.assertContains(response, "Subscribe")
        self.assertContains(response, "Get the weekly DataTalks.Club digest")
        self.assertContains(
            response,
            "<p>Join 155,000+ subscribers to our weekly newsletter. We'll keep you informed "
            "about our events, articles, courses, and everything else happening in the Club.</p>",
            html=True,
        )
        self.assertContains(response, "Open the newsletter page →")
        self.assertNotContains(
            response,
            "One weekly email with community news, events, and courses.",
        )
        self.assertNotContains(response, "and join our Slack")
        self.assertNotContains(response, "data-academy-cta")
        self.assertContains(response, "Three stages of a course")
        self.assertContains(
            response,
            "Upskil yourself for free in AI and data. "
            "Learn by doing with the supportive community.",
        )
        self.assertContains(response, "Pick an area to learn")
        self.assertContains(response, "Practice each lesson")
        self.assertNotContains(response, "Practice each lesson with help from the community")
        self.assertContains(response, "Finish with a working project")
        self.assertContains(response, "Courses")
        self.assertContains(response, "AI Dev Tools Zoomcamp")
        self.assertContains(response, "Starts August 31")
        # The featured panel's calls to action open the family page, the same route
        # the catalogue cards use; "View the syllabus" lands on its program list.
        featured = next(entry for entry in course_catalog() if entry.family == FEATURED_FAMILY)
        self.assertContains(response, f'href="{featured.family_path}{PROGRAM_ANCHOR}"')
        self.assertContains(response, "View the syllabus")
        self.assertContains(response, "see all courses →")
        self.assertEqual(
            len(re.findall(r"\sdata-featured-course(?=[\s>])", response.content.decode())),
            1,
        )
        self.assertContains(response, '<link rel="canonical" href="https://datatalks.club/">')
        self.assertNotContains(response, "/static/core/site.css")

    def test_featured_panel_opens_one_page_and_its_syllabus_section_exists(self) -> None:
        """Both calls to action open the family page; the syllabus one names a real section.

        The syllabus link used to open the cohort's own page, a different page from
        the one registration opens.
        """

        build_reviewed_catalog()
        body = self.client.get(reverse("home")).content.decode()
        panel = body[body.index("data-featured-course") :]
        panel = panel[: panel.index("catalog-scroller")]
        featured = next(entry for entry in course_catalog() if entry.family == FEATURED_FAMILY)

        self.assertIn(f'href="{featured.family_path}"', panel)
        self.assertIn(f'href="{featured.family_path}{PROGRAM_ANCHOR}"', panel)
        self.assertNotIn(f'href="{featured.public_path}"', panel)
        family_page = self.client.get(featured.family_path).content.decode()
        self.assertIn(f'id="{PROGRAM_ANCHOR.removeprefix("#")}"', family_page)

    def test_homepage_carries_its_own_stylesheet_and_loads_no_legacy_css(self) -> None:
        """Design system (issue #179) replaced the adopted shell with one inline stylesheet."""

        body = self.client.get(reverse("home")).content.decode()

        self.assertIn("<style>", body)
        for retired in (
            "/static/courses.css",
            "/static/core/site_shell.css",
            "/static/core/accessibility.css",
            "tailwindcss",
            "fontawesome",
        ):
            with self.subTest(asset=retired):
                self.assertNotIn(retired, body)
        self.assertEqual(foreign_stylesheets(body), [])
        self.assertTrue(links_the_design_system(body))

    def test_single_destination_cards_stretch_their_existing_semantic_links(self) -> None:
        # The course card is a database row now, so the catalogue has to hold one.
        build_reviewed_catalog()
        body = self.client.get(reverse("home")).content.decode()

        self.assertIn(
            'class="card course-card stretched-card-link interactive-card interactive-lift"',
            body,
        )
        # The latest-from-the-community band reuses the specialized pages' own
        # soft cards (the /podcast episode card, the blog archive row) rather
        # than a home-only card, so there is one card language.
        self.assertIn('<div class="latest-grid">', body)
        self.assertNotIn("latest-card", body)
        self.assertIn(
            ".stretched-card-link .course-link::after",
            (
                Path(__file__).resolve().parents[2] / "core/static/core/css/design-system.css"
            ).read_text(encoding="utf-8"),
        )
        self.assertIn(">View course</a>", body)
        self.assertNotIn(">View course →</a>", body)

    def test_homepage_leaks_no_unrendered_template_syntax(self) -> None:
        """A multi-line {# #} comment is not a comment, and reaches the reader as copy."""

        body = self.client.get(reverse("home")).content.decode()

        for leak in ("{#", "#}", "{%", "%}", "{{", "}}"):
            with self.subTest(token=leak):
                self.assertNotIn(leak, body)

    def test_homepage_renders_when_the_database_is_unavailable(self) -> None:
        """/unified/ is the container liveness gate, and that runtime has no database.

        The course catalogue is a database read now, so an unreachable database costs the
        page its course cards and its featured panel.  It must still answer 200 with the
        designed empty state rather than propagate the error.
        """

        with (
            mock.patch(
                "events.queries._combined_stamps",
                side_effect=OperationalError("unable to open database file"),
            ) as event_stamp,
            mock.patch(
                "courses.services.public_course_catalog.visible_course_list_queryset",
                side_effect=OperationalError("unable to open database file"),
            ),
            mock.patch.object(
                Testimonial.objects,
                "filter",
                side_effect=OperationalError("unable to open database file"),
            ),
        ):
            response = self.client.get(reverse("home"))
            unified = self.client.get("/unified/")

        self.assertEqual(event_stamp.call_count, 2)
        for rendered in (response, unified):
            self.assertEqual(rendered.status_code, 200)
            self.assertIn("no-store", rendered.headers["Cache-Control"])
            self.assertContains(rendered, "No upcoming events.")
            # The testimonial band is a database read too, so it drops out whole
            # rather than leaving an empty band behind.
            self.assertNotContains(rendered, 'id="stories-heading"')
            self.assertContains(
                rendered,
                "Free courses and a community for learning data and AI",
            )
            self.assertContains(rendered, "No free courses right now.")
            self.assertNotContains(rendered, "data-featured-course")
            self.assertContains(rendered, '<h2 id="wiki-heading">Wiki</h2>')

    def test_homepage_navigation_is_local_and_complete(self) -> None:
        response = self.client.get(reverse("home"))

        self.assertContains(response, 'aria-label="Primary navigation"')
        for route_name in (
            "events",
            "course_list",
            "articles",
            "podcast",
            "wiki-home",
            "books",
            "docs-home",
            "slack",
        ):
            with self.subTest(route_name=route_name):
                self.assertContains(response, f'href="{reverse(route_name)}"')

        self.assertNotContains(response, 'href="/people"')

        anchor_destinations = re.findall(
            r'<a\s[^>]*href="([^"]+)"',
            response.content.decode(),
        )
        for destination in anchor_destinations:
            self.assertFalse(destination.startswith("https://datatalks.club/"))
            self.assertFalse(destination.startswith("https://courses.datatalks.club/"))

    def test_cmp_account_is_the_only_shared_shell_login(self) -> None:
        anonymous_response = self.client.get(reverse("home"))
        self.assertContains(
            anonymous_response,
            f'href="{reverse("login")}?next=%2F"',
        )
        self.assertContains(anonymous_response, "Log in")

        user_model = get_user_model()
        user = user_model.objects.create(
            username="reviewer",
            email="reviewer@example.invalid",
        )
        self.client.force_login(user)
        authenticated_response = self.client.get(reverse("articles"))

        self.assertContains(authenticated_response, "reviewer@example.invalid")
        self.assertContains(
            authenticated_response,
            f'href="{reverse("account_settings")}"',
        )
        self.assertContains(
            authenticated_response,
            f'href="{reverse("account_logout")}"',
        )
        self.assertNotContains(authenticated_response, 'title="Login"')

    def test_course_operator_menu_uses_studio_as_the_management_entrypoint(self) -> None:
        from accounts.studio_roles import synchronize_studio_roles

        user = get_user_model().objects.create(
            username="operator",
            email="operator@example.invalid",
            is_staff=True,
        )
        groups = {group.name: group for group in synchronize_studio_roles()}
        user.groups.add(groups["course_operator"])
        self.client.force_login(user)

        response = self.client.get(reverse("home"))

        self.assertContains(response, f'href="{reverse("studio:home")}"')
        self.assertNotContains(
            response,
            f'href="{reverse("studio_courses_course_list")}"',
        )
        self.assertNotContains(response, "Course admin")

    def test_course_discovery_without_database_courses_uses_copied_cmp_empty_state(self) -> None:
        self.assertEqual(reverse("course_list"), "/courses")
        self.assertIs(resolve("/courses").func, course_list)
        self.assertFalse(Cohort.objects.exists())

        response = self.client.get(reverse("course_list"))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "courses/course_list.html")
        self.assertIn(
            ADOPTED_COURSE_LIST_TEMPLATE,
            {
                Path(template.origin.name).resolve()
                for template in response.templates
                if template.origin is not None
            },
        )
        self.assertContains(response, "Free data and AI courses")
        self.assertContains(response, "No active courses right now.")
        self.assertNotContains(response, "Data Engineering Zoomcamp 2026")
        self.assertRegex(
            response.content.decode(),
            r'class="band band-cream content-page-header\s+courses-hero\s*"',
        )
        self.assertContains(response, 'id="courses"')
        # One unified catalogue heading -- no "running now" / "self-paced" split.
        self.assertContains(response, "Course catalogue")
        self.assertNotContains(response, "data-course-row")
        self.assertNotContains(response, "md:grid-cols-2")
        self.assertNotContains(response, 'id="course-families-heading"')
        self.assertNotContains(response, "No active cohort coursework right now.")
        self.assertContains(
            response,
            '<link rel="canonical" href="https://datatalks.club/courses">',
        )

    def test_course_index_carries_its_own_stylesheet_and_loads_no_legacy_css(self) -> None:
        """Design system (issue #179) rebuilt /courses onto one inline stylesheet."""

        body = self.client.get(reverse("course_list")).content.decode()

        self.assertIn("<style>", body)
        for retired in (
            "/static/courses.css",
            "/static/core/site_shell.css",
            "/static/core/accessibility.css",
            "tailwindcss",
            "fontawesome",
        ):
            with self.subTest(asset=retired):
                self.assertNotIn(retired, body)
        self.assertEqual(foreign_stylesheets(body), [])
        self.assertTrue(links_the_design_system(body))
        for leak in ("{#", "#}", "{%", "%}", "{{", "}}"):
            with self.subTest(token=leak):
                self.assertNotIn(leak, body)

    def test_course_index_renders_all_sections_without_filters(self) -> None:
        """The course index shows the complete catalogue without filter controls."""

        today = timezone.localdate()
        Cohort.objects.create(
            title="Synthetic active course",
            slug="synthetic-active-course",
            description="A deterministic active course.",
            start_date=today - timedelta(days=7),
            end_date=today + timedelta(days=28),
            visible=True,
        )
        Cohort.objects.create(
            title="Synthetic registration course",
            slug="synthetic-registration-course",
            description="A deterministic registration course.",
            start_date=today + timedelta(days=14),
            end_date=today + timedelta(days=70),
            registration_url="https://example.invalid/register",
            visible=True,
        )

        everything = self.client.get(reverse("course_list"))
        # The shared design-system stylesheet still defines the primitive for
        # other catalogues. Assert that the course index does not render any
        # filter control, rather than rejecting the shared CSS definition.
        self.assertNotContains(everything, 'class="filter-pill')
        # One unified, plain catalogue -- no "running now" / "registration open"
        # sections or badges -- so both families render as identical cards in
        # the same list.
        self.assertContains(everything, "Course catalogue")
        self.assertContains(everything, "Synthetic active course")
        self.assertNotContains(everything, "registration open")
        self.assertContains(everything, "Synthetic registration course")

        # The index renders every band for every reader: the query string has
        # no filter to select with, so the full catalogue is served unchanged.
        filtered_url = self.client.get(reverse("course_list"), {"filter": "active"})
        self.assertEqual(filtered_url.status_code, 200)
        self.assertContains(filtered_url, "Synthetic registration course")

    def test_course_discovery_with_database_courses_uses_copied_cmp_composition(self) -> None:
        today = timezone.localdate()
        active = Cohort.objects.create(
            title="Synthetic active course",
            slug="synthetic-active-course",
            description="A deterministic active course.",
            start_date=today - timedelta(days=7),
            end_date=today + timedelta(days=28),
            visible=True,
        )
        registration = Cohort.objects.create(
            title="Synthetic registration course",
            slug="synthetic-registration-course",
            description="A deterministic registration course.",
            start_date=today + timedelta(days=14),
            end_date=today + timedelta(days=70),
            registration_url="https://example.invalid/register",
            visible=True,
        )
        archived = Cohort.objects.create(
            title="Synthetic archived course 2024",
            slug="synthetic-archived-course-2024",
            description="A deterministic archived course.",
            year=2024,
            finished=True,
            visible=True,
        )

        response = self.client.get(reverse("course_list"))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "courses/course_list.html")
        self.assertIn(
            ADOPTED_COURSE_LIST_TEMPLATE,
            {
                Path(template.origin.name).resolve()
                for template in response.templates
                if template.origin is not None
            },
        )
        content = response.content.decode()
        catalog = content[content.index('<div id="courses">') :]
        # One unified catalogue list now -- no "Registration open" / "Running now" /
        # "Self-paced anytime" section headings -- but it still reads top to bottom in
        # the same order those sections used to: the next edition you can register
        # for, then the cohort running right now, then the finished family whose
        # materials stay public.
        self.assertLess(catalog.index(registration.title), catalog.index(active.title))
        # The catalogue collapses editions into one family row.  The finished
        # card uses the family title while the edition identifier remains in
        # the action link's cohort path.
        self.assertLess(catalog.index(active.title), catalog.index(archived.course.title))
        # Every card links to its family page now -- the one place every family's
        # card links, whatever its state -- rather than a state badge or a direct
        # cohort route.
        self.assertIn(
            reverse("course_family", kwargs={"course_slug": archived.course.slug}),
            content,
        )
        self.assertNotContains(response, "registration open")
        self.assertNotContains(response, "self-paced")
        self.assertNotContains(response, 'id="course-families-heading"')
        self.assertNotContains(response, "No active cohort coursework right now.")
        self.assertContains(
            response,
            '<link rel="canonical" href="https://datatalks.club/courses">',
        )

    def test_database_backed_empty_visible_catalog_uses_cmp_empty_state(self) -> None:
        Cohort.objects.create(
            title="Synthetic hidden course",
            slug="synthetic-hidden-course",
            description="A deterministic hidden course.",
            visible=False,
        )

        response = self.client.get(reverse("course_list"))

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "courses/course_list.html")
        self.assertContains(response, "No active courses right now.")
        self.assertNotContains(response, "No active cohort coursework right now.")
        self.assertNotContains(response, "Synthetic hidden course")
        # The catalogue band head still publishes the empty state: it names the
        # unified catalogue even when no cohort occupies it.
        self.assertContains(response, "Course catalogue")

    @override_settings(ROOT_URLCONF="course_management.urls")
    def test_course_discovery_template_remains_compatible_with_copied_urlconf(self) -> None:
        response = self.client.get(reverse("course_list"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Free data and AI courses")
        self.assertNotContains(response, "AI Dev Tools Zoomcamp")

    def test_database_backed_course_family_and_cohort_paths_remain_intact(self) -> None:
        course = Cohort.objects.create(
            title="Compatibility course",
            slug="compatibility-course",
            description="Legacy inbound routing fixture",
            visible=True,
        )

        slash_alias = reverse("courses:course", kwargs={"course_slug": course.slug})
        family_path = reverse("course_family", kwargs={"course_slug": course.course.slug})
        canonical_path = reverse(
            "cohort",
            kwargs={
                "course_slug": course.course.slug,
                "cohort_identifier": course.identifier,
            },
        )
        legacy_path = reverse("legacy-course", kwargs={"course_slug": course.slug})

        self.assertEqual(slash_alias, "/courses/compatibility-course/")
        self.assertEqual(family_path, "/courses/compatibility-course")
        self.assertEqual(canonical_path, "/courses/compatibility-course/2026")
        self.assertEqual(legacy_path, "/compatibility-course/")
        self.assertIs(resolve(canonical_path).func, course_view)
        self.assertIs(resolve(slash_alias).func, legacy_course_redirect)
        for alias in (slash_alias, legacy_path):
            response = self.client.get(f"{alias}?x=%2F&x=")
            self.assertEqual(response.status_code, 301)
            self.assertEqual(
                response.headers["Location"],
                "/courses/compatibility-course?x=%2F&x=",
            )
        canonical = self.client.get(canonical_path)
        self.assertEqual(canonical.status_code, 200)
        self.assertTemplateUsed(canonical, "courses/course.html")
        self.assertIn(
            ADOPTED_COURSE_DETAIL_TEMPLATE,
            {
                Path(template.origin.name).resolve()
                for template in canonical.templates
                if template.origin is not None
            },
        )
        self.assertContains(
            canonical,
            '<link rel="canonical" href="https://datatalks.club/courses/compatibility-course/2026">',
            count=1,
        )
        csrf_client = Client(enforce_csrf_checks=True)
        self.assertEqual(csrf_client.post(slash_alias).status_code, 403)
        self.assertEqual(csrf_client.post(legacy_path).status_code, 403)

    def test_unknown_legacy_shaped_path_is_a_real_404(self) -> None:
        for path in ("/not-a-course/", "/courses/not-a-course"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.headers["X-Robots-Tag"], "noindex, nofollow")
                self.assertNotContains(response, "Traceback", status_code=404)
                self.assertNotContains(response, 'rel="canonical"', status_code=404)


class MemberStoriesCarouselTests(TestCase):
    """The "people who were exactly where you are" band is a carousel of six.

    Six real, sourced testimonials alternate man/woman; the section reuses the
    catalogue's `.scroller-button`/`.scroller-controls` carousel shape instead of
    a second bespoke pattern (see `.stories-scroller` in `design-system.css`).
    """

    def test_all_six_stories_render_in_the_alternating_order(self) -> None:
        response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        expected_order = tuple(story.name for story in homepage_testimonials())
        self.assertEqual(len(expected_order), 6)
        positions = [body.index(name) for name in expected_order]
        self.assertEqual(positions, sorted(positions))

        self.assertEqual(
            len(re.findall(r'<figure class="card">', body)),
            len(expected_order),
        )

    def test_stories_render_inside_the_carousel_container_not_a_static_grid(self) -> None:
        response = self.client.get(reverse("home"))
        body = response.content.decode()

        heading_index = body.index('id="stories-heading"')
        section = body[heading_index : body.index("</section>", heading_index)]

        self.assertIn('class="stories-scroller"', section)
        self.assertIn('id="stories-scroller"', section)
        self.assertIn('role="group"', section)
        self.assertIn('aria-label="Member stories"', section)
        self.assertIn('tabindex="0"', section)
        # The static three-up grid is gone from this section; only the climb
        # explainer above it still uses the plain card-grid.
        self.assertNotIn('class="card-grid card-grid-3"', section)

    def test_carousel_controls_target_the_stories_scroller_and_reuse_the_shared_button(
        self,
    ) -> None:
        # The catalogue scroller this reuses only renders when the database holds courses.
        build_reviewed_catalog()
        response = self.client.get(reverse("home"))
        body = response.content.decode()

        for label in ("Scroll member stories left", "Scroll member stories right"):
            with self.subTest(label=label):
                self.assertIn(f'aria-label="{label}"', body)

        self.assertIn('data-scroll-target="stories-scroller"', body)
        self.assertEqual(
            body.count('data-scroll-target="stories-scroller"'),
            2,
        )
        # The controls reuse the exact same button/arrow markup the catalogue
        # scroller already uses, rather than a second bespoke control.
        self.assertIn('data-scroll-target="catalog-scroller"', body)

    def test_story_controls_sit_below_the_cards_end_aligned(self) -> None:
        """The stories arrows mirror the Free courses footer placement.

        The pair sits in a footer immediately under #stories-scroller,
        end-aligned, never in the band head beside the heading.
        """

        body = self.client.get(reverse("home")).content.decode()
        heading_index = body.index('id="stories-heading"')
        section = body[heading_index : body.index("</section>", heading_index)]

        scroller_index = section.index('id="stories-scroller"')
        head = section[:scroller_index]
        self.assertNotIn('data-scroll-target="stories-scroller"', head)
        footer_index = section.index("stories-footer")
        self.assertLess(scroller_index, footer_index)
        footer = section[footer_index:]
        self.assertIn('data-scroll-target="stories-scroller"', footer)
        # End-aligned like the catalogue footer: the footer pushes its
        # controls to the inline end rather than floating them beside a link.
        # The footer shape itself is the shared `.stories-footer` rule both
        # stories bands wear, so the layout lives in the shared stylesheet.
        self.assertIn(".stories-footer", body)
        design_system = (REPO_ROOT / "core/static/core/css/design-system.css").read_text(
            encoding="utf-8"
        )
        footer_rule = design_system.split(".stories-footer {")[1].split("}")[0]
        self.assertIn("justify-content: flex-end", footer_rule)

    def test_homepage_and_family_stories_share_one_section_and_card_size(self) -> None:
        """Both stories bands render the shared section, card and track size.

        The homepage "What people say" and every course family "People who
        finished it" draw through public/_stories_section.html (cards:
        public/_story_card.html, arrows: the shared scroller controls under
        the cards), and the desktop-width track below the desktop tier lives
        once in the shared stylesheet -- so a quote wraps exactly as it does
        on a desktop on both pages, and the two bands cannot drift apart
        (owner feedback 2026-12-11).
        """

        design_system = (REPO_ROOT / "core/static/core/css/design-system.css").read_text(
            encoding="utf-8"
        )
        narrow = design_system.split("@media (max-width: 61.99rem)")[1].split("@media")[0]
        self.assertIn(".stories-scroller", narrow)
        self.assertIn("grid-auto-columns: min(23.33rem, calc(100% - var(--space-grid)))", narrow)
        self.assertIn("calc((100% - 2 * var(--space-grid)) / 3)", design_system)

        home = (REPO_ROOT / "templates/core/home.html").read_text(encoding="utf-8")
        self.assertIn("_stories_section.html", home)
        # The homepage names its heading and scroller; the section include
        # draws the rest, so no per-page card or track markup remains here.
        self.assertIn('scroller_id="stories-scroller"', home)
        self.assertIn('controls_subject="member stories"', home)
        self.assertNotIn('<figure class="card">', home)
        self.assertNotIn("story-identity", home)
        self.assertNotIn("story-context", home)
        # The 90% phone card and the two-up tablet track belong to the
        # catalogue and events rows only; no narrow rule touches the
        # homepage stories scroller, which follows the shared track.
        self.assertIsNone(
            re.search(
                r"@media \(max-width[^)]*\)\s*\{[^}]*#stories-scroller",
                home,
            )
        )

        # The family landing's stories band lives in its public chapters
        # partial (intake 912defc0).
        family_template = (
            Path(__file__).resolve().parents[2]
            / "courses"
            / "templates"
            / "courses"
            / "_family_public_body.html"
        ).read_text(encoding="utf-8")
        self.assertIn("_stories_section.html", family_template)
        self.assertIn('scroller_id="family-stories-scroller"', family_template)
        self.assertIn('controls_subject="course stories"', family_template)
        # The bespoke family card (striped avatar, heading-side arrows) is
        # gone: the shared section draws the cards and the under-row footer.
        self.assertNotIn('<figure class="card">', family_template)
        self.assertNotIn("story-identity", family_template)
        self.assertNotIn("story-context", family_template)
        self.assertNotIn("data-scroll-target", family_template)
        # The under-row arrows come from the shared section (its footer),
        # not from bespoke family markup: the controls sit after the
        # scroller and target the family scroller through the shared
        # controls include.
        shared_section = (REPO_ROOT / "templates/public/_stories_section.html").read_text(
            encoding="utf-8"
        )
        self.assertIn("stories-footer", shared_section)
        self.assertIn('_scroller_controls.html" with target=scroller_id', shared_section)
        self.assertLess(
            shared_section.index('class="stories-scroller"'),
            shared_section.index("stories-footer"),
        )
        # The stories chapter breaks out to the homepage column so its
        # three-up desktop cards match the homepage's size.
        self.assertIn(
            '<section class="family-chapter family-stories shell-breakout"',
            family_template,
        )

    def test_a_story_without_a_photo_falls_back_to_the_initials_disc(self) -> None:
        Testimonial.objects.filter(placement=TestimonialPlacement.HOMEPAGE).delete()
        Testimonial.objects.create(
            placement=TestimonialPlacement.HOMEPAGE,
            quote="Real quote from a member with a photo.",
            name="Has Photo",
            attribution="Role · City",
            portrait_asset_key="testimonials/tim-claytor.jpg",
            position=0,
            published=True,
        )
        Testimonial.objects.create(
            placement=TestimonialPlacement.HOMEPAGE,
            quote="Real quote from a member without a photo yet.",
            name="No Photo Yet",
            attribution="Role · City",
            position=1,
            published=True,
        )

        response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        body = response.content.decode()

        with_photo = body[body.index("Has Photo") - 900 : body.index("Has Photo")]
        without_photo = body[body.index("No Photo Yet") - 900 : body.index("No Photo Yet")]
        without_photo = without_photo[without_photo.rindex("<figure") :]

        # The teller is drawn by the shared person chip, like every person on
        # the page; a missing photo is the chip's initials disc, and a photo that
        # fails to load is swapped for that disc by core/media_fallback.js.
        self.assertIn('src="/static/core/testimonials/tim-claytor.jpg"', with_photo)
        self.assertIn('data-initials="HP"', with_photo)
        self.assertNotIn("<img", without_photo)
        self.assertIn(
            '<span class="person-chip-portrait person-chip-initials" aria-hidden="true">NY</span>',
            without_photo,
        )

    def test_one_unresolvable_portrait_costs_one_photo_not_the_whole_page(self) -> None:
        """A row must never be able to 500 the homepage.

        Manifest static storage raises on an unknown reference instead of
        serving a 404, and the portrait is read inside the story loop, so an
        unguarded lookup would abandon the render for every reader.  The bad row
        keeps its card and falls back to the initials disc; the good row is
        untouched.
        """

        Testimonial.objects.filter(placement=TestimonialPlacement.HOMEPAGE).delete()
        Testimonial.objects.create(
            placement=TestimonialPlacement.HOMEPAGE,
            quote="A quote from the member whose portrait resolves.",
            name="Good Portrait",
            attribution="Role · City",
            portrait_asset_key="testimonials/tim-claytor.jpg",
            position=0,
            published=True,
        )
        stale = Testimonial(
            placement=TestimonialPlacement.HOMEPAGE,
            quote="A quote from the member whose portrait went missing.",
            name="Stale Portrait",
            attribution="Role · City",
            portrait_asset_key="testimonials/removed-after-the-manifest-was-built.jpg",
            position=1,
            published=True,
        )
        # The key was valid when it was stored; the asset is what went away, so
        # this bypasses validation the way a real stale row reaches production.
        stale.save()

        real_url = staticfiles_storage.url

        def manifest_url(name: str) -> str:
            if "removed-after-the-manifest-was-built" in name:
                raise ValueError(f"Missing staticfiles manifest entry for '{name}'")
            return real_url(name)

        with mock.patch.object(staticfiles_storage, "url", side_effect=manifest_url):
            response = self.client.get(reverse("home"))

        self.assertEqual(response.status_code, 200)
        body = response.content.decode()

        self.assertIn("Good Portrait", body)
        self.assertIn("Stale Portrait", body)
        self.assertIn('src="/static/core/testimonials/tim-claytor.jpg"', body)
        self.assertNotIn("removed-after-the-manifest-was-built", body)
        stale_card = body[body.index("Stale Portrait") - 900 : body.index("Stale Portrait")]
        stale_card = stale_card[stale_card.rindex("<figure") :]
        self.assertNotIn("<img", stale_card)
        self.assertIn('person-chip-initials" aria-hidden="true">SP</span>', stale_card)

    def test_the_band_disappears_whole_when_no_testimonial_is_published(self) -> None:
        """No empty band, no orphan heading, no dangling scroller."""

        Testimonial.objects.filter(placement=TestimonialPlacement.HOMEPAGE).delete()

        body = self.client.get(reverse("home")).content.decode()

        for absent in (
            'id="stories-heading"',
            "What people say",
            'class="stories-scroller"',
            'id="stories-scroller"',
            'aria-label="Member stories"',
            'aria-labelledby="stories-heading"',
            'data-scroll-target="stories-scroller"',
            "/static/core/testimonials/",
        ):
            with self.subTest(absent=absent):
                self.assertNotIn(absent, body)

    def test_unpublished_and_course_scoped_testimonials_stay_off_the_homepage(self) -> None:
        course = Course.objects.create(slug="unlisted-family", title="Unlisted Family")
        Testimonial.objects.create(
            placement=TestimonialPlacement.HOMEPAGE,
            name="Draft Only Person",
            attribution="Role · City",
            quote="A draft quote that is not live yet.",
            published=False,
        )
        Testimonial.objects.create(
            placement=TestimonialPlacement.COURSE,
            course=course,
            name="Course Only Person",
            attribution="Role · City",
            quote="A quote that belongs to one course page.",
            published=True,
        )

        body = self.client.get(reverse("home")).content.decode()

        self.assertNotIn("Draft Only Person", body)
        self.assertNotIn("Course Only Person", body)
        self.assertIn("What people say", body)

    def test_the_band_costs_the_anonymous_homepage_exactly_one_query(self) -> None:
        with CaptureQueriesContext(connection) as captured:
            self.client.get(reverse("home"))

        testimonial_queries = [
            query["sql"]
            for query in captured.captured_queries
            if "courses_testimonial" in query["sql"]
        ]
        self.assertEqual(len(testimonial_queries), 1)


class WikiHubGraphTests(TestCase):
    """The wiki hub (not the homepage) draws real data as one scalable SVG per width."""

    def _rendered_layouts(self) -> dict[str, str]:
        body = self.client.get(reverse("wiki-home")).content.decode()
        chunks = {}
        for kind in ("wide", "narrow"):
            match = re.search(
                rf'<svg\s+class="graph-svg graph-svg-{kind}".*?</svg>',
                body,
                re.DOTALL,
            )
            if match is None:
                self.fail(f"homepage renders no {kind} wiki graph SVG")
            chunks[kind] = match.group(0)
        return chunks

    def test_every_node_is_a_link_to_its_real_wiki_page(self) -> None:
        from core.home_content import wiki_graph

        graph = wiki_graph()
        assert graph is not None, "the reviewed wiki publishes the homepage hub"
        rendered = self._rendered_layouts()
        for layout in graph.layouts:
            svg = rendered[layout.kind]
            hub_href = re.escape(graph.hub.public_path)
            hub_anchor = re.search(
                rf'<a class="graph-svg-node graph-svg-hub" href="{hub_href}">.*?</a>',
                svg,
                re.DOTALL,
            )
            if hub_anchor is None:
                self.fail(f"{layout.kind}: hub is not a link")
            self.assertIn(escape(graph.hub.title), hub_anchor.group(0))
            for node in layout.nodes:
                with self.subTest(layout=layout.kind, topic=node.title):
                    # The href is the topic's own public path, and it routes.
                    self.assertEqual(resolve(node.url).url_name, "public-wiki")
                    href = re.escape(node.url)
                    anchor = re.search(
                        rf'<a class="graph-svg-node" href="{href}">.*?</a>',
                        svg,
                        re.DOTALL,
                    )
                    if anchor is None:
                        self.fail("node is not a link")
                    for line in node.lines:
                        self.assertIn(f">{escape(line.text)}</tspan>", anchor.group(0))

    def test_rendered_edge_count_matches_the_validated_relation_data(self) -> None:
        from core.home_content import wiki_graph

        graph = wiki_graph()
        assert graph is not None, "the reviewed wiki publishes the homepage hub"
        rendered = self._rendered_layouts()
        for layout in graph.layouts:
            with self.subTest(layout=layout.kind):
                self.assertEqual(
                    len(re.findall(r'<line class="graph-svg-edge"', rendered[layout.kind])),
                    len(layout.edges),
                )
                self.assertEqual(len(layout.edges), len(graph.spokes))

    def test_graph_explorer_loads_the_public_graph_and_keeps_a_no_js_fallback(self) -> None:
        from core.home_content import wiki_graph

        graph = wiki_graph()
        assert graph is not None, "the reviewed wiki publishes the homepage hub"
        body = self.client.get(reverse("wiki-home")).content.decode()
        self.assertIn("data-home-graph", body)
        self.assertIn(f'data-graph-url="{reverse("wiki-graph-json")}"', body)
        self.assertIn(f'data-start-id="wiki:{graph.hub.slug}"', body)
        self.assertIn('src="/static/core/home_graph.js"', body)
        self.assertIn("Choose a neighbour to move there.", body)
        self.assertIn("data-home-graph-fallback", body)
        self.assertIn("data-home-graph-live hidden", body)
        self.assertIn("data-home-graph-random", body)
        self.assertIn(f'href="{graph.hub.public_path}"', body)

    def test_the_homepage_draws_no_graph_and_shows_three_topic_links(self) -> None:
        from core.home_content import wiki_topics

        body = self.client.get(reverse("home")).content.decode()
        for marker in (
            "data-home-graph",
            '<svg class="graph-svg',
            "home_graph.js",
            "Random topic",
            "data-home-graph-back",
        ):
            self.assertNotIn(marker, body)
        topics = wiki_topics()
        assert topics, "the reviewed wiki publishes homepage topics"
        section = re.search(
            r'<section[^>]*aria-labelledby="wiki-heading".*?</section>', body, re.DOTALL
        )
        assert section is not None
        for topic in topics[:3]:
            self.assertIn(f'href="{topic.public_path}"', section.group(0))
            self.assertIn(f"<strong>{escape(topic.title)}</strong>", section.group(0))
        for topic in topics[3:]:
            self.assertNotIn(f'href="{topic.public_path}"', section.group(0))
        self.assertIn(f'href="{reverse("wiki-home")}"', section.group(0))
        self.assertIn("topics A–Z →", section.group(0))
        # Owner copy 2026-12-06: the count stays computed, the tail sentence is gone.
        intro = " ".join(section.group(0).split())
        self.assertRegex(
            intro,
            r"<p> \d+ topics created from our podcast episodes and community knowledge\. </p>",
        )
        self.assertNotIn("linked to each other", intro)


class HomeQueryBudgetTests(TestCase):
    """`/` keeps a bounded query budget, however many events exist.

    The homepage renders three upcoming events and one recent event, but the
    composition used to materialize every published event and to read each
    course family's build items with its own query (N+1) -- which held
    gunicorn workers behind 2s+ homepage responses.  These tests pin the
    single build-items read and the absence of any per-event query.
    """

    BUDGET_PUBLIC_ID_BASE = 96_000

    def setUp(self) -> None:
        super().setUp()
        from events.queries import _cached_published_records

        _cached_published_records.cache_clear()
        self.addCleanup(_cached_published_records.cache_clear)
        self._seeded = 0

    def _seed_past_events(self, count: int) -> None:
        import uuid

        from community_base.events.models import Event

        now = timezone.now()
        Event.objects.bulk_create(
            [
                Event(
                    content_id=uuid.uuid4(),
                    public_id=self.BUDGET_PUBLIC_ID_BASE + self._seeded + index,
                    title=f"Budget home event {self._seeded + index}",
                    slug=f"budget-home-{self._seeded + index}",
                    status="completed",
                    start_datetime=now - timedelta(days=30 + index),
                    kind="standard",
                    tags=["dtc-type:webinar"],
                )
                for index in range(count)
            ]
        )
        self._seeded += count

    def _home_queries(self) -> list[str]:
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 200)
        return [query["sql"] for query in captured.captured_queries]

    def test_home_build_items_cost_one_query(self) -> None:
        build_reviewed_catalog()
        self._seed_past_events(10)
        self._home_queries()
        warmed = self._home_queries()

        build_item_queries = [sql for sql in warmed if "courses_cohortbuilditem" in sql]

        self.assertEqual(len(build_item_queries), 1)

    def test_home_query_count_ignores_event_volume(self) -> None:
        build_reviewed_catalog()
        self._seed_past_events(20)
        self._home_queries()
        small = self._home_queries()

        self._seed_past_events(40)
        self._home_queries()
        large = self._home_queries()

        self.assertEqual(len(large), len(small))
        self.assertLessEqual(len(small), 60)

    def test_home_course_states_cost_the_same_however_many_families_exist(self) -> None:
        """The band's state and facts lines add no query per course family.

        Every family's campaigns are one read and every cohort's last deadline
        another, so six more families cost what none do.
        """

        from test_support.course_catalog import make_cohort, make_family

        build_reviewed_catalog()
        self._home_queries()
        small = self._home_queries()

        for index in range(6):
            family = make_family(f"budget-{index}-zoomcamp", f"Budget {index} Zoomcamp")
            make_cohort(family, 2025)
            make_cohort(family, 2026)
        self._home_queries()
        large = self._home_queries()

        self.assertEqual(len(large), len(small))
        for table in ("courses_registrationcampaign",):
            with self.subTest(table=table):
                self.assertEqual(len([sql for sql in large if f'"{table}"' in sql]), 1)


class AcademyLinkTests(TestCase):
    """The Academy is reached from the main nav and a plain footer link.

    Academy is part of this site. Its footer link resolves locally against
    the synced Academy pages, while the courses band stays free of Academy boxes.
    """

    def test_footer_has_plain_academy_link_and_courses_band_has_no_academy_box(self) -> None:
        response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertNotIn("academy-links", body)
        self.assertNotIn("data-academy-banner", body)
        footer = re.search(r"<footer\b.*?</footer>", body, re.S)
        assert footer is not None, "the shared footer is missing"
        self.assertIn(
            '<a class="site-footer-nav-link app-link" href="/academy/">Academy</a>',
            footer.group(0),
        )

    def test_academy_is_served_by_its_django_app(self) -> None:
        from academy.tests.content import publish

        publish()
        response = self.client.get("/academy/")
        self.assertContains(response, "Synthetic home headline")
        self.assertEqual(response.resolver_match.app_name, "academy")

    def test_home_has_no_academy_comparison_section_or_note(self) -> None:
        response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertNotIn("data-academy-comparison", body)
        self.assertNotIn("Free courses vs Academy", body)
        self.assertNotIn("Explore the Academy", body)
        self.assertNotIn("Want full-time, live instruction?", body)
        self.assertIn("Explore free courses", body)
        self.assertNotIn("data-academy-cta", body)
        self.assertNotIn("tour-cta-heading", body)


class PodcastStalenessTests(TestCase):
    """The podcast card says "Latest" only while the episode is at most 30 days old."""

    TODAY = date(2026, 12, 5)

    def test_the_threshold_is_more_than_thirty_days(self) -> None:
        self.assertFalse(core_views.podcast_is_stale(self.TODAY, self.TODAY))
        self.assertFalse(core_views.podcast_is_stale(self.TODAY - timedelta(days=30), self.TODAY))
        self.assertTrue(core_views.podcast_is_stale(self.TODAY - timedelta(days=31), self.TODAY))

    def test_an_undated_episode_is_not_called_stale(self) -> None:
        self.assertFalse(core_views.podcast_is_stale(None, self.TODAY))

    def _heading_for(self, today: date) -> str:
        with mock.patch.object(core_views.timezone, "localdate", return_value=today):
            body = self.client.get(reverse("home")).content.decode()
        return (
            "From the podcast"
            if "<h3>From the podcast</h3>" in body
            else ("Latest podcast episode" if "<h3>Latest podcast episode</h3>" in body else "")
        )

    def test_the_homepage_heading_follows_the_episode_age(self) -> None:
        from content.podcast_content import ordered_podcasts

        record = ordered_podcasts()[0]
        episode = {**record, "published": self.TODAY.isoformat()}
        with mock.patch.object(core_views, "ordered_podcasts", return_value=(episode,)):
            self.assertEqual(
                self._heading_for(self.TODAY + timedelta(days=30)), "Latest podcast episode"
            )
            self.assertEqual(self._heading_for(self.TODAY + timedelta(days=31)), "From the podcast")

    def test_the_homepage_podcast_card_omits_platform_links_and_topics(self) -> None:
        body = self.client.get(reverse("home")).content.decode()
        start = body.index("data-podcast-episode")
        card = body[start : body.index("</article>", start)]
        self.assertNotIn("event-item-meta", card)
        self.assertNotIn("podcast-listen", card)
        self.assertNotIn("podcast-topics", card)

    def test_the_homepage_podcast_band_carries_the_show_intro(self) -> None:
        body = self.client.get(reverse("home")).content.decode()
        intro = (
            "We invite people working in data and AI to talk about their projects, "
            "share their experiences, and answer questions from the community."
        )
        self.assertInHTML(f"<p>{intro}</p>", body)


class HomepageSchemaTests(TestCase):
    def test_the_homepage_publishes_the_club_organization_with_its_id_and_same_as(self) -> None:
        body = Client().get("/").content.decode()
        found = re.findall(r'<script type="application/ld\+json">(.*?)</script>', body, re.DOTALL)
        self.assertEqual(len(found), 1)
        node = json.loads(found[0])
        self.assertEqual(node["@type"], "Organization")
        self.assertEqual(node["@id"], "https://datatalks.club/#organization")
        self.assertIn("https://www.instagram.com/datatalksclub/", node["sameAs"])
        self.assertIn("https://www.tiktok.com/@datatalksclub", node["sameAs"])
        self.assertIn("https://bsky.app/profile/datatalksclub.bsky.social", node["sameAs"])
        self.assertIn("https://mastodon.social/@datatalksclub", node["sameAs"])
        self.assertIn("https://www.meetup.com/berlin-datatalks-club/", node["sameAs"])
        self.assertEqual(len(node["sameAs"]), 10)
        self.assertNotIn("Offer", found[0])


class ClubOrganizationEverywhereTests(TestCase):
    PAGES = ("/", "/events", "/academy/", "/academy/ai-engineering/", "/slack")

    def test_every_page_carries_the_identical_club_node_exactly_once(self) -> None:
        from core.schema_ids import club_organization

        for path in self.PAGES:
            response = Client().get(path, follow=True)
            if response.status_code != 200:
                continue
            body = response.content.decode()
            nodes = []
            for raw in re.findall(
                r'<script type="application/ld\+json">(.*?)</script>', body, re.DOTALL
            ):
                data = json.loads(raw)
                nodes.extend(data if isinstance(data, list) else [data])
            clubs = [
                n
                for n in nodes
                if n.get("@id") == "https://datatalks.club/#organization" and "sameAs" in n
            ]
            self.assertEqual(len(clubs), 1, path)
            self.assertEqual(clubs[0], club_organization(), path)

    def test_the_homepage_and_events_pages_are_checked(self) -> None:
        for path in ("/", "/events"):
            self.assertEqual(Client().get(path, follow=True).status_code, 200, path)


class HomepageLatestArticleTests(TestCase):
    """The latest-article slot skips articles an editor kept off the homepage."""

    def _set_shown(self, slug: str, shown: bool) -> None:
        from content.models import SyncedDocument

        row = SyncedDocument.objects.get(content_kind="article", slug=slug)
        row.record = {**row.record, "show_on_home": shown}
        row.save()

    def _hide_every_article(self) -> None:
        from content.models import SyncedDocument

        for row in SyncedDocument.objects.filter(content_kind="article"):
            row.record = {**row.record, "show_on_home": False}
            row.save()

    def test_a_hidden_newest_article_gives_way_to_the_next_one(self) -> None:
        from content import catalogue

        newest, following = catalogue.articles()[:2]
        shown = catalogue.home_article()
        assert shown is not None
        self.assertEqual(shown["slug"], newest["slug"])

        self._set_shown(newest["slug"], False)

        shown = catalogue.home_article()
        assert shown is not None
        self.assertEqual(shown["slug"], following["slug"])
        response = self.client.get(reverse("home"))
        self.assertEqual(response.context["article"]["slug"], following["slug"])
        self.assertNotContains(response, newest["public_path"])
        self.assertContains(response, following["public_path"])

    def test_the_blog_still_lists_the_hidden_article(self) -> None:
        from content import catalogue

        newest = catalogue.articles()[0]
        self._set_shown(newest["slug"], False)

        response = self.client.get(reverse("articles"))

        self.assertContains(response, newest["public_path"])

    def test_no_card_is_drawn_when_every_article_is_hidden(self) -> None:
        from content import catalogue

        self._hide_every_article()

        self.assertIsNone(catalogue.home_article())
        response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["article"])
        self.assertNotContains(response, 'class="record-row')


class HomepageDesignReviewTests(TestCase):
    """Homepage fixes from the 2026-12-06 design review (section B).

    Each is a rule in the stylesheet or the template, so the tests read them
    there; the rendered result is checked by the browser screenshots.
    """

    HOME = REPO_ROOT / "templates/core/home.html"
    DESIGN_SYSTEM = REPO_ROOT / "core/static/core/css/design-system.css"
    PODCAST_CARD = REPO_ROOT / "templates/public/_podcast_episode_card.html"

    home: str
    design_system: str
    podcast_card: str

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.home = cls.HOME.read_text(encoding="utf-8")
        cls.design_system = cls.DESIGN_SYSTEM.read_text(encoding="utf-8")
        cls.podcast_card = cls.PODCAST_CARD.read_text(encoding="utf-8")

    def rule(self, source: str, selector: str) -> str:
        match = re.search(re.escape(selector) + r" \{([^}]*)\}", source)
        self.assertIsNotNone(match, selector)
        assert match is not None
        return match.group(1)

    def test_the_featured_label_hugs_its_words_instead_of_filling_the_grid(self) -> None:
        self.assertIn(
            "justify-self: start;", self.rule(self.design_system, ".featured-main > .chip")
        )

    def test_homepage_ctas_use_canonical_primary_and_secondary_styles(self) -> None:
        body = self.home.split("</style>", 1)[1]
        # No raw call-to-action markup bypasses the canonical include.
        self.assertNotRegex(body, r'<(a|button)[^>]*class="[^"]*\bcta\b')
        for label in (
            "Explore free courses",
            "Create free account",
            "Register free",
            "View the syllabus",
        ):
            self.assertIn(label, body)
        self.assertIn('{% include "core/_button.html" with', body)
        response = self.client.get(reverse("home"))
        self.assertContains(
            response,
            f'<a class="cta cta-primary interactive-lift" href="{reverse("account_signup")}">'
            "Create free account</a>",
            html=True,
        )

    def test_latest_cards_align_bylines_at_the_bottom(self) -> None:
        self.assertIn("align-items: stretch;", self.rule(self.home, ".latest-grid .event-item"))
        body_rule = self.rule(self.home, ".latest-grid .event-item-body")
        self.assertIn("display: flex;", body_rule)
        self.assertIn("flex-direction: column;", body_rule)
        self.assertIn(
            "margin-top: auto;",
            self.rule(self.home, ".latest-grid .event-item-body > .event-item-speakers"),
        )

    def test_newsletter_inline_form_matches_input_and_button_height(self) -> None:
        input_rule = self.rule(self.design_system, ".newsletter-form .form-control")
        button_rule = self.rule(self.design_system, ".newsletter-form .registration-submit-button")
        self.assertIn("height: 3rem;", input_rule)
        self.assertIn("height: 3rem;", button_rule)
        self.assertIn("box-shadow: none;", button_rule)

    def test_hero_copy_and_free_courses_subtitle(self) -> None:
        response = self.client.get(reverse("home"))
        body = response.content.decode()
        hero_start = body.index('aria-labelledby="hero-heading"')
        hero_end = body.index("</section>", hero_start)
        hero = body[hero_start:hero_end]
        courses_start = body.index('id="courses"')
        courses_end = body.index("</section>", courses_start)
        courses = body[courses_start:courses_end]

        self.assertIn(
            "DataTalks.Club is a community for learning data and AI by doing. "
            "Take free courses, build real projects, learn from practitioners, "
            "and connect with others in Slack.",
            hero,
        )
        self.assertNotIn("Free Zoomcamps: intensive multi-week courses", hero)
        self.assertIn("Free Zoomcamps: intensive multi-week courses in data and AI", courses)

    def test_course_cards_stack_consistently_and_never_start_a_line_on_a_dot(self) -> None:
        # Every card is a four-row subgrid of the strip's grid, so a one-line
        # title ("LLM Zoomcamp") cannot lift its state and facts above the
        # two-line titles beside it (owner feedback 2026-12-11).  The rows take
        # the height of the tallest card and are never reserved, so the
        # min-height ban stays.
        strip = self.rule(self.home, ".catalog-scroller")
        self.assertIn("grid-template-rows: repeat(4, auto);", strip)
        # The rows are the card's own lines, so the strip's row gutter is the
        # card's gap.  A different one sizes every empty row to the difference.
        card_gap = re.search(r"gap: ([^;]+);", self.rule(self.design_system, ".card"))
        assert card_gap is not None
        self.assertIn(f"row-gap: {card_gap.group(1)};", strip)
        card = self.rule(self.home, ".course-card")
        self.assertIn("display: grid;", card)
        self.assertIn("grid-row: span 4;", card)
        self.assertIn("grid-template-rows: subgrid;", card)
        self.assertIn("grid-row: 1;", self.rule(self.home, ".course-card h3"))
        self.assertIn("grid-row: 2;", self.rule(self.home, ".course-cohort"))
        self.assertIn("grid-row: 3;", self.rule(self.home, ".course-facts"))
        self.assertNotIn("min-height:", self.rule(self.home, ".course-card h3"))
        self.assertNotIn("min-height:", self.rule(self.home, ".course-cohort"))
        self.assertIn("grid-row: 4;", self.rule(self.home, ".course-link"))
        self.assertIn(
            'content: " · " / "";',
            self.rule(self.home, ".course-facts span:not(:last-child)::after"),
        )
        self.assertNotIn("span + span::before", self.home)

    def test_every_band_heading_shares_one_size(self) -> None:
        band = self.rule(self.design_system, ".band-head h2")
        newsletter = self.rule(self.home, ".newsletter-panel h2")
        self.assertIn("font-size:", newsletter)
        self.assertEqual(newsletter.strip(), band.strip())
        self.assertIn("font-size: 1.15rem;", self.rule(self.home, ".latest-grid .band-head h3"))

    def test_wiki_topics_are_cards_with_a_two_line_summary(self) -> None:
        self.assertIn("padding: var(--space-card);", self.rule(self.home, ".wiki-topics .topic"))
        self.assertIn("-webkit-line-clamp: 2;", self.rule(self.home, ".wiki-topics .topic span"))

    def test_the_latest_article_title_gets_a_third_line_beside_its_thumbnail(self) -> None:
        clamp = self.rule(self.home, ".latest-grid .archive-row .archive-title")
        self.assertIn("-webkit-line-clamp: 3;", clamp)
        self.assertIn("line-clamp: 3;", clamp)

    def test_latest_columns_share_one_centred_divider_track(self) -> None:
        """Both cards take exactly equal fractions with the divider centred.

        The divider is its own grid track instead of padding inside the right
        column (owner feedback 2026-12-11: that padding made the article card
        narrower than the episode card).
        """
        grids = re.findall(re.escape(".latest-grid") + r" \{([^}]*)\}", self.home)
        self.assertTrue(
            any("column-gap: var(--space-7);" in grid for grid in grids),
            grids,
        )
        self.assertTrue(
            any(
                "grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr);" in grid
                for grid in grids
            ),
            grids,
        )
        seams = re.findall(re.escape(".latest-grid > .latest-seam") + r" \{([^}]*)\}", self.home)
        self.assertEqual(len(seams), 2)
        self.assertIn("display: none;", seams[0])
        self.assertIn("border-left: var(--seam);", seams[1])
        self.assertIn("display: block;", seams[1])
        body = self.home.split("</style>", 1)[1]
        self.assertIn('<span class="latest-seam" aria-hidden="true"></span>', body)

    def test_latest_cards_share_one_square_image_block(self) -> None:
        """The article's wide social preview is cropped square beside the podcast tile."""
        thumb = self.rule(self.home, ".latest-grid .event-item-thumb.archive-thumb")
        self.assertIn("aspect-ratio: 1;", thumb)
        self.assertIn("object-fit: cover;", thumb)

    def test_latest_bylines_are_name_only_on_both_cards(self) -> None:
        """Neither byline carries a role line, so both inner layouts match."""
        body = self.home.split("</style>", 1)[1]
        self.assertNotIn("row_credit_roles", body)
        self.assertIn(
            '{% include "public/_person_chip.html" with person=guest.guest|person_chip %}',
            self.podcast_card,
        )

    def test_events_carousel_controls_sit_below_cards_and_keep_all_cards_reachable(self) -> None:
        self.assertIn("#events-scroller", self.home)
        self.assertIn("grid-auto-columns: 90%;", self.home)
        self.assertIn("calc((100% - var(--space-grid)) / 2);", self.home)
        self.assertIn("calc((100% - 2 * var(--space-grid)) / 3);", self.home)
        self.assertIn("scroller.id === 'events-scroller'", self.home)
        self.assertNotIn(".home-event:nth-child(n + 4)", self.home)

        body = self.client.get(reverse("home")).content.decode()
        self.assertIn('id="events-heading"', body)

    def test_dark_sponsor_tiles_sit_on_the_light_cream_with_an_edge(self) -> None:
        tile = self.rule(self.home, "body.dark-mode .sponsor-card")
        self.assertIn("background: #fdfaf3;", tile)
        self.assertIn("border: var(--border-soft);", tile)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class SignedInHomeBudgetTests(TestCase):
    """A prod-like signed-in ``GET /`` stays within its warm-read budgets.

    The viewer holds an active enrollment and a confirmed registration, an
    unconfirmed registration on another campaign, a finished edition with a
    next-edition campaign, a self-paced enrollment with a rollover row, a
    complete profile and an invite code.  Warm, the page is the session and
    account loads plus the member entry and the events strip; every
    per-render link is a plain string, never a ``{% url %}`` pass.
    """

    #: Warm signed-in render budget (this environment: LocMem default cache,
    #: DatabaseCache-backed anonymous pages).  Production counts Redis round
    #: trips instead of statements, and ``cached_member_home_context`` batches
    #: the structure token, member entry, upcoming-events strip and site chrome
    #: into one ``default.get_many`` call even on a cold worker process.
    SQL_BUDGET = 2
    CACHE_BUDGET = 1

    def setUp(self):
        build_reviewed_catalog()
        User = get_user_model()
        self.user = User.objects.create_user(
            username="home-budget", email="home-budget@example.com"
        )
        from courses.models.learner_profile import LearnerProfile

        LearnerProfile.objects.create(
            user=self.user,
            certificate_name="Home Budget",
            country="DE",
            registration_role="dev",
        )
        from courses.services.invite_links import invite_code_for

        invite_code_for(self.user)

        active_cohort = (
            Cohort.objects.filter(course__slug="llm-zoomcamp", visible=True)
            .order_by("-year", "-id")
            .first()
        )
        assert active_cohort is not None
        from courses.models import CourseRegistration, Enrollment, RegistrationCampaign
        from courses.models.cohort import Course as Family

        Enrollment.objects.create(student=self.user, course=active_cohort)
        campaign = RegistrationCampaign.objects.create(
            slug="llm-zoomcamp", title="LLM Zoomcamp", current_course=active_cohort
        )
        CourseRegistration.objects.create(
            campaign=campaign,
            course=active_cohort,
            user=self.user,
            email=self.user.email,
            email_normalized=self.user.email.lower(),
            name="Home Budget",
            country="DE",
            role=CourseRegistration.Role.DATA_ENGINEER,
            email_confirmed=True,
            email_confirmation_confirmed_at=timezone.now(),
        )
        other_cohort = Cohort.objects.filter(visible=True).exclude(pk=active_cohort.pk).first()
        assert other_cohort is not None
        other_campaign = RegistrationCampaign.objects.create(
            slug="home-budget-other", title="Other", current_course=other_cohort
        )
        CourseRegistration.objects.create(
            campaign=other_campaign,
            course=other_cohort,
            user=self.user,
            email=self.user.email,
            email_normalized=self.user.email.lower(),
            name="Home Budget",
            country="DE",
            role=CourseRegistration.Role.DATA_ENGINEER,
            email_confirmed=False,
        )
        # A finished edition whose campaign promotes the next one: the
        # finished card's "Register for the next edition" link.
        finished_family = Family.objects.create(slug="finished-zoomcamp", title="Finished Zoomcamp")
        finished = Cohort.objects.create(
            course=finished_family,
            slug="finished-zoomcamp-2024",
            identifier="2024",
            year=2024,
            title="Finished Zoomcamp 2024",
            start_date=date(2024, 1, 8),
            end_date=date(2024, 4, 1),
            finished=True,
            visible=True,
        )
        Enrollment.objects.create(student=self.user, course=finished)
        next_campaign = RegistrationCampaign.objects.create(
            slug="finished-next", title="Finished Zoomcamp", current_course=None
        )
        finished.registration_url = "https://courses.datatalks.club/register/finished-next/"
        finished.save(update_fields=["registration_url"])
        # A self-paced enrollment with a registration the family can move:
        # the row's own rollover form.
        paced_family = Family.objects.create(slug="paced-zoomcamp", title="Paced Zoomcamp")
        paced = Cohort.objects.create(
            course=paced_family,
            slug="paced-zoomcamp-2026",
            identifier="2026",
            year=2026,
            title="Paced Zoomcamp 2026",
            start_date=date(2026, 1, 8),
            visible=True,
        )
        Cohort.objects.filter(pk=paced.pk).update(delivery_mode="self_paced")
        Enrollment.objects.create(student=self.user, course=paced)
        paced_campaign = RegistrationCampaign.objects.create(
            slug="paced-zoomcamp", title="Paced Zoomcamp", current_course=paced
        )
        CourseRegistration.objects.create(
            campaign=paced_campaign,
            course=paced,
            user=self.user,
            email=self.user.email,
            email_normalized=self.user.email.lower(),
            name="Home Budget",
            country="DE",
            role=CourseRegistration.Role.DATA_ENGINEER,
            email_confirmed=True,
            email_confirmation_confirmed_at=timezone.now(),
        )
        self.next_campaign_slug = next_campaign.slug
        self.client.force_login(self.user)

    def _warm(self):
        for _ in range(3):
            self.assertEqual(self.client.get(reverse("home")).status_code, 200)

    def _clear_process_local_caches(self):
        from core.ttl_cache import MonotonicTTLCache, TieredTTLCache, _registered_caches

        for registered in _registered_caches:
            if isinstance(registered, (MonotonicTTLCache, TieredTTLCache)):
                registered.clear()

    def test_warm_signed_in_home_stays_within_budget(self):
        from courses.services.member_home import _PUBLIC_CATALOGUE_CACHE

        self._warm()
        self._clear_process_local_caches()
        with (
            CaptureQueriesContext(connection) as captured,
            count_cache_calls() as calls,
            mock.patch.object(_PUBLIC_CATALOGUE_CACHE, "get_or_compute") as catalogue,
        ):
            response = self.client.get(reverse("home"))
        catalogue.assert_not_called()
        self.assertEqual(response.status_code, 200)
        sql = [query["sql"] for query in captured.captured_queries]
        self.assertFalse(
            [
                s
                for s in sql
                if 'FROM "courses_enrollment"' in s or 'FROM "courses_courseregistration"' in s
            ],
            sql,
        )
        self.assertLessEqual(len(captured), self.SQL_BUDGET, sql)
        self.assertLessEqual(calls.total, self.CACHE_BUDGET, calls)
        self.assertEqual(calls.calls, ["default.get_many"], calls)

    def test_member_home_miss_batches_enrollments_registrations_and_learner_state(self):
        from courses.services.member_home import _build_public_catalogue
        from courses.services.member_home_cache import forget_member_home

        self._warm()
        forget_member_home(self.user.pk)
        self._clear_process_local_caches()
        with CaptureQueriesContext(connection) as captured, count_cache_calls() as calls:
            response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 200)
        sql = [query["sql"] for query in captured.captured_queries]
        courses_sql = [
            s
            for s in sql
            if not s.startswith('SELECT "accounts_user"')
            and ('"courses_' in s or '"slack_access_' in s)
        ]
        self.assertLessEqual(len(courses_sql), 2, courses_sql)
        # A miss on a fresh process also reads the shared catalogue. The
        # warm path above skips that payload entirely.
        self.assertEqual(
            calls.calls, ["default.get_many", "default.get_many", "default.set"], calls
        )

        with CaptureQueriesContext(connection) as cat_captured:
            catalogue = _build_public_catalogue()
        self.assertLessEqual(
            len(cat_captured), 5, [q["sql"] for q in cat_captured.captured_queries]
        )
        self.assertTrue(catalogue.campaigns_by_id)
        # Keep the shared catalogue free of heavy Django ORM model instances.
        from courses.models import RegistrationCampaign

        for cohort_entry in catalogue.cohorts:
            self.assertNotIsInstance(cohort_entry, Cohort)
        for campaign_entry in catalogue.campaigns_by_id.values():
            self.assertNotIsInstance(campaign_entry, RegistrationCampaign)

        # Even when request.user has no pre-cached learner_profile, member_home
        # folds the completeness check into the single activity UNION query.
        from django.test import RequestFactory

        from core.request_cache import bind_request_memo, reset_request_memo
        from courses.services.member_home import member_home_context

        fresh_user = get_user_model().objects.get(pk=self.user.pk)
        req = RequestFactory().get("/")
        req.user = fresh_user
        forget_member_home(fresh_user.pk)
        self._clear_process_local_caches()
        token = bind_request_memo("/")
        try:
            with CaptureQueriesContext(connection) as ctx_captured:
                member_home_context(req)
        finally:
            reset_request_memo(token)
        profile_only_sql = [
            q["sql"]
            for q in ctx_captured.captured_queries
            if '"courses_learnerprofile"' in q["sql"] and "UNION" not in q["sql"]
        ]
        self.assertEqual(profile_only_sql, [], profile_only_sql)

    def test_signed_in_home_never_churns_the_root_prefetch_manifest(self):
        from django.core.cache import caches

        from core.shared_public_cache import _manifest_key
        from courses.models import (
            CourseRegistration,
            Enrollment,
            RegistrationCampaign,
            SharedCurriculum,
            SharedLesson,
            SharedLessonReadState,
            SharedModule,
        )
        from courses.models.cohort import Course as Family

        User = get_user_model()
        members = []
        for index in range(2):
            member = User.objects.create_user(
                username=f"home-churn-{index}",
                email=f"home-churn-{index}@example.com",
            )
            fin_family = Family.objects.create(
                slug=f"churn-fin-{index}",
                title=f"Churn Finished {index}",
            )
            fin_cohort = Cohort.objects.create(
                course=fin_family,
                slug=f"churn-fin-{index}-2024",
                identifier="2024",
                year=2024,
                title=f"Churn Finished {index} 2024",
                start_date=date(2024, 1, 8),
                end_date=date(2024, 4, 1),
                finished=True,
                visible=True,
                registration_url=f"https://courses.datatalks.club/register/churn-fin-{index}/",
            )
            Enrollment.objects.create(student=member, course=fin_cohort)
            RegistrationCampaign.objects.create(
                slug=f"churn-fin-{index}",
                title=fin_family.title,
                current_course=None,
            )

            reg_family = Family.objects.create(
                slug=f"churn-reg-{index}",
                title=f"Churn Reg {index}",
            )
            reg_cohort = Cohort.objects.create(
                course=reg_family,
                slug=f"churn-reg-{index}-2026",
                identifier="2026",
                year=2026,
                title=f"Churn Reg {index} 2026",
                start_date=timezone.localdate() + timedelta(days=14),
                registration_url=f"https://courses.datatalks.club/register/churn-reg-{index}/",
                visible=True,
            )
            reg_campaign = RegistrationCampaign.objects.create(
                slug=f"churn-reg-{index}",
                title=reg_family.title,
                current_course=reg_cohort,
            )
            CourseRegistration.objects.create(
                campaign=reg_campaign,
                course=reg_cohort,
                user=member,
                email=member.email,
                email_normalized=member.email.lower(),
                name=f"Churn {index}",
                country="DE",
                role=CourseRegistration.Role.DATA_ENGINEER,
                email_confirmed=True,
                email_confirmation_confirmed_at=timezone.now(),
            )

            paced_family = Family.objects.create(
                slug=f"churn-paced-{index}",
                title=f"Churn Paced {index}",
            )
            curriculum = SharedCurriculum.objects.create(course=paced_family, parser_version="v1")
            smod = SharedModule.objects.create(
                curriculum=curriculum,
                position=0,
                slug="01-intro",
                title="Intro",
            )
            slesson = SharedLesson.objects.create(
                module=smod,
                position=0,
                slug="01-welcome",
                title="Welcome",
            )
            SharedLessonReadState.objects.create(user=member, shared_lesson=slesson)
            paced_cohort = Cohort.objects.create(
                course=paced_family,
                slug=f"churn-paced-{index}-2026",
                identifier="2026",
                year=2026,
                title=f"Churn Paced {index} 2026",
                start_date=date(2026, 1, 8),
                visible=True,
            )
            Cohort.objects.filter(pk=paced_cohort.pk).update(delivery_mode="self_paced")
            Enrollment.objects.create(student=member, course=paced_cohort)
            paced_campaign = RegistrationCampaign.objects.create(
                slug=f"churn-paced-{index}",
                title=paced_family.title,
                current_course=None,
            )
            CourseRegistration.objects.create(
                campaign=paced_campaign,
                course=None,
                user=member,
                email=member.email,
                email_normalized=member.email.lower(),
                name=f"Churn {index}",
                country="DE",
                role=CourseRegistration.Role.DATA_ENGINEER,
                email_confirmed=True,
                email_confirmation_confirmed_at=timezone.now(),
                rollover=True,
            )
            members.append(member)

        caches["anonymous_pages"].clear()
        caches["default"].clear()
        self._warm()

        for index, member in enumerate(members):
            other_client = Client()
            other_client.force_login(member)
            self._clear_process_local_caches()
            with CaptureQueriesContext(connection) as captured, count_cache_calls() as calls:
                response = other_client.get(reverse("home"))
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, f"Churn Paced {index}")
            app_sql = [
                q["sql"]
                for q in captured.captured_queries
                if "django_anonymous_page_cache" not in q["sql"]
            ]
            self.assertLessEqual(len(app_sql), 5, app_sql)
            self.assertLessEqual(calls.total, 5, calls)

        manifest = caches["anonymous_pages"].get(_manifest_key("/"))
        manifest_keys = manifest.get("keys", []) if isinstance(manifest, dict) else []
        self.assertEqual(manifest_keys, [])

    def test_cold_member_home_reuses_warm_learner_state(self):
        from core.request_cache import READ_PATH_MEMO_KEY, bind_request_memo, reset_request_memo
        from courses.services.learner_state import get_learner_state
        from courses.services.member_home_cache import forget_member_home

        self._warm()
        token = bind_request_memo()
        try:
            from core.request_cache import current_memo

            memo = current_memo()
            assert memo is not None
            memo[READ_PATH_MEMO_KEY] = "/courses/llm-zoomcamp"
            self.assertIsNotNone(get_learner_state(self.user))
        finally:
            reset_request_memo(token)

        forget_member_home(self.user.pk)
        self._clear_process_local_caches()
        with CaptureQueriesContext(connection) as captured, count_cache_calls() as calls:
            response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 200)
        app_sql = [
            q["sql"]
            for q in captured.captured_queries
            if "django_anonymous_page_cache" not in q["sql"]
        ]
        self.assertFalse(
            [
                s
                for s in app_sql
                if 'FROM "courses_enrollment"' in s
                or 'FROM "courses_submission"' in s
                or 'FROM "courses_sharedlessonreadstate"' in s
            ],
            app_sql,
        )
        self.assertLessEqual(len(app_sql), 3, app_sql)
        self.assertLessEqual(calls.total, 5, calls)

    def test_static_paths_match_the_urlconf(self):
        from core.views import (
            DISMISS_HOME_PATH,
            MEMBER_HOME_COURSE_LIST_PATH,
            MEMBER_HOME_EVENTS_PATH,
            RESEND_CONFIRMATION_PATH,
            _continue_self_paced_path,
            _registration_campaign_path,
            _self_paced_rollover_path,
        )

        self.assertEqual(DISMISS_HOME_PATH, reverse("dismiss_home_item"))
        self.assertEqual(MEMBER_HOME_COURSE_LIST_PATH, reverse("course_list"))
        self.assertEqual(MEMBER_HOME_EVENTS_PATH, reverse("events"))
        self.assertEqual(RESEND_CONFIRMATION_PATH, reverse("registration_confirmation_resend"))
        self.assertEqual(
            _registration_campaign_path("llm-zoomcamp"),
            reverse("registration_campaign", args=["llm-zoomcamp"]),
        )
        self.assertEqual(_continue_self_paced_path(12), reverse("continue_self_paced", args=[12]))
        self.assertEqual(_self_paced_rollover_path(34), reverse("self_paced_rollover", args=[34]))

    def test_rendered_links_come_precomputed(self):
        self._warm()
        response = self.client.get(reverse("home"))
        self.assertContains(response, 'action="/accounts/home/dismiss/"')
        self.assertContains(response, 'href="/courses"')
        self.assertContains(response, 'href="/events"')
        self.assertContains(response, 'action="/courses/register/resend-confirmation/"')
        self.assertContains(response, f'href="/courses/register/{self.next_campaign_slug}/"')
        self.assertContains(response, 'action="/courses/self-paced/registration/')

    def test_no_per_row_reverses_remain_in_the_member_partials(self):
        import pathlib

        for name in (
            "_member_home_your_courses.html",
            "_member_home_finished.html",
            "_member_home_checklist.html",
            "_member_home_discover.html",
            "_member_home_events.html",
            "_member_home_unconfirmed.html",
        ):
            source = (
                pathlib.Path(__file__).resolve().parents[2] / "templates" / "core" / name
            ).read_text(encoding="utf-8")
            self.assertNotIn("{% url", source, name)


class HomeAnonBundleCacheTests(TestCase):
    """Stamp-keyed shared public cache for the anonymous homepage data bundle."""

    def setUp(self) -> None:
        super().setUp()
        build_reviewed_catalog()

    def test_anon_home_miss_and_session_bypass_serve_warm_bundle_with_zero_sql(self) -> None:
        from django.core.cache import caches

        from core.sponsors import _PUBLIC_SPONSORS_CACHE

        with override_settings(
            CACHES={
                "default": {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                    "LOCATION": "home-bundle-def",
                },
                "anonymous_pages": {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                    "LOCATION": "home-bundle-anon",
                },
            },
            ANONYMOUS_PAGE_CACHE_ENABLED=True,
        ):
            caches["default"].clear()
            caches["anonymous_pages"].clear()
            _PUBLIC_SPONSORS_CACHE.clear()

            # Cold miss populates the public sections and the rendered page.
            cold = self.client.get(reverse("home"))
            self.assertEqual(cold.status_code, 200)

            # Session cookie bypasses the rendered page cache, but still hits the
            # stamp-keyed shared public bundle with zero view/home SQL (only
            # SessionMiddleware's 1 session lookup).
            self.client.cookies["sessionid"] = "anon-session-bypass"
            with (
                self.assertNumQueries(1),
                count_cache_calls() as cc,
                mock.patch("core.views._build_anon_home_bundle") as build,
            ):
                bypass = self.client.get(reverse("home"))
            build.assert_not_called()
            self.assertEqual(bypass.status_code, 200)
            self.assertContains(bypass, 'id="home-newsletter-email"')
            self.assertLessEqual(cc.total, 4, cc)

            # Clearing only the rendered page entry (leaving the public sections warm)
            # also serves an anonymous page-cache miss with zero primary SQL and at
            # most two cache calls (page lookup + page store) even after the 5 s
            # local chrome TTL expires.
            from core import navigation, site_settings

            site_settings._ANNOUNCEMENT_CACHE.clear()
            navigation._NAVIGATION_CACHE.clear()
            self.client.cookies.pop("sessionid", None)
            anon_cache = caches["anonymous_pages"]
            for raw_key in list(getattr(anon_cache, "_cache", {}).keys()):
                if ":core.views.home:" in raw_key or ":anon-page:zzz-stale-pending" in raw_key:
                    anon_cache.delete(raw_key.split(":", 2)[2])
            with self.assertNumQueries(0), count_cache_calls() as cc:
                miss = self.client.get(reverse("home"))
            self.assertEqual(miss.status_code, 200)
            self.assertLessEqual(cc.total, 2, cc)

    def test_anon_home_bundle_invalidates_on_sponsor_write(self) -> None:
        import uuid

        from django.core.cache import caches

        from core.sponsors import (
            _PUBLIC_SPONSORS_CACHE,
            SPONSOR_PLACEMENT_PUBLIC_DIRECTORY,
            create_sponsor,
            update_sponsor,
        )

        created = create_sponsor(
            payload={
                "key": "bundle-partner",
                "lifecycle": "active",
                "name": "Bundle Partner Before",
                "url": "https://example.com/bundle",
                "tagline": "Before tagline",
                "description": "Before description",
                "logo_asset_key": "sponsors/bundle-partner.svg",
                "featured_on_home": True,
                "assignments": [
                    {
                        "placement": SPONSOR_PLACEMENT_PUBLIC_DIRECTORY,
                        "position": 1,
                        "enabled": True,
                    }
                ],
            },
            source="studio",
            idempotency_key=str(uuid.uuid4()),
            actor_ref="user:1",
        )

        with override_settings(
            CACHES={
                "default": {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                    "LOCATION": "home-inv-def",
                },
                "anonymous_pages": {
                    "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                    "LOCATION": "home-inv-anon",
                },
            },
            ANONYMOUS_PAGE_CACHE_ENABLED=True,
        ):
            caches["default"].clear()
            caches["anonymous_pages"].clear()
            _PUBLIC_SPONSORS_CACHE.clear()

            self.client.cookies["sessionid"] = "anon-session-bypass"
            first = self.client.get(reverse("home"))
            self.assertContains(first, "Bundle Partner Before")

            with self.captureOnCommitCallbacks(execute=True):
                update_sponsor(
                    sponsor_id=created.sponsor["id"],
                    payload={
                        "lifecycle": "active",
                        "name": "Bundle Partner After",
                        "url": "https://example.com/bundle",
                        "tagline": "Before tagline",
                        "description": "Before description",
                        "logo_asset_key": "sponsors/bundle-partner.svg",
                        "featured_on_home": True,
                        "assignments": [
                            {
                                "placement": SPONSOR_PLACEMENT_PUBLIC_DIRECTORY,
                                "position": 1,
                                "enabled": True,
                            }
                        ],
                    },
                    expected_revision=created.sponsor["revision"],
                    source="studio",
                    idempotency_key=str(uuid.uuid4()),
                    actor_ref="user:1",
                )

            anon_cache = caches["anonymous_pages"]
            for raw_key in list(getattr(anon_cache, "_cache", {}).keys()):
                if ":core.views.home:" in raw_key or ":anon-page:zzz-stale-pending" in raw_key:
                    anon_cache.delete(raw_key.split(":", 2)[2])

            second = self.client.get(reverse("home"))
            self.assertContains(second, "Bundle Partner After")
