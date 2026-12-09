"""Cohort pages stay noindex; family, module and lesson pages stay indexable.

SEO plan, intake 2e866577: "Cohort pages stay noindex".  A cache-class change
once made the cohort root indexable as a side effect (bd644ff1 moved
``course_view`` to ``PUBLIC_CATALOG_DETAIL``); robots now come from
``core.robots``, independent of ``core.cache_policy``.
"""

from __future__ import annotations

from unittest.mock import Mock, patch

from django.http import HttpResponse
from django.test import RequestFactory, TestCase, override_settings
from django.urls import URLPattern, resolve

from core.cache_policy import PUBLIC_CATALOG_DETAIL, ROUTE_CACHE_CLASSES
from core.middleware import _resolved_view_path
from courses.models import Cohort, Course, SharedCurriculum, SharedLesson, SharedModule
from website.cutover import ApexCutoverMiddleware

COHORT_META = b'<meta name="robots" content="noindex, follow">'


def _course_patterns():
    from courses import urls

    for pattern in urls.urlpatterns:
        if isinstance(pattern, URLPattern):
            yield pattern


@override_settings(
    ALLOWED_HOSTS=["datatalks.club", "dev.datatalks.club"],
    NOINDEX=True,
    APEX_CUTOVER_ENABLED=True,
)
class CohortNoindexTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        family = Course.objects.create(slug="ml-zoomcamp", title="ML Zoomcamp", visible=True)
        for year in (2021, 2026):
            Cohort.objects.create(
                course=family,
                slug=f"ml-zoomcamp-{year}",
                identifier=str(year),
                year=year,
                title=f"ML Zoomcamp {year}",
                visible=True,
            )
        curriculum = SharedCurriculum.objects.create(
            course=family,
            parser_version="course-repository-v2",
            source_content_id="12345678-1234-4123-8123-123456789012",
            source_path="course.yaml",
            source_commit_sha="a" * 40,
            source_checksum="b" * 64,
        )
        module = SharedModule.objects.create(
            curriculum=curriculum,
            position=0,
            slug="01-intro",
            title="Introduction",
            source_content_id="22345678-1234-4123-8123-123456789012",
            source_path="01-intro/module.yaml",
            source_commit_sha="a" * 40,
            source_checksum="b" * 64,
        )
        SharedLesson.objects.create(
            module=module,
            position=0,
            slug="01-overview",
            title="Overview",
            source_content_id="33345678-1234-4123-8123-123456789012",
            source_path="01-intro/01-overview.md",
            source_commit_sha="a" * 40,
            source_checksum="b" * 64,
        )

    def get(self, path, host="datatalks.club"):
        return self.client.get(path, HTTP_HOST=host, secure=True)

    def test_cohort_roots_keep_noindex_while_edge_cached(self):
        for path in ("/courses/ml-zoomcamp/2026", "/courses/ml-zoomcamp/2021"):
            with self.subTest(path=path):
                response = self.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["X-Robots-Tag"], "noindex, follow")
                self.assertIn("s-maxage=300", response["Cache-Control"])
                self.assertIn(COHORT_META, response.content)
                self.assertIn(
                    f'<link rel="canonical" href="https://datatalks.club{path}">'.encode(),
                    response.content,
                )

    def test_cohort_filtered_projects_gallery_keeps_noindex(self):
        # dc1e2e6c removed the cohort-scoped gallery path: a cohort's projects
        # are the course gallery filtered by year, which stays noindex and
        # canonical to the unfiltered gallery.
        self.assertEqual(self.get("/courses/ml-zoomcamp/2026/projects").status_code, 404)
        response = self.get("/courses/ml-zoomcamp/projects?year=2026")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'<meta name="robots" content="noindex">', response.content)
        self.assertIn(
            b'<link rel="canonical" href="https://datatalks.club/courses/ml-zoomcamp/projects">',
            response.content,
        )

    def test_cohort_subpage_canonical_never_points_at_the_cohort_root(self):
        response = self.get("/courses/ml-zoomcamp/2026/leaderboard")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["X-Robots-Tag"].startswith("noindex"))
        self.assertIn(COHORT_META, response.content)
        self.assertNotIn(
            b'rel="canonical" href="https://datatalks.club/courses/ml-zoomcamp/2026"',
            response.content,
        )

    def test_family_module_and_lesson_pages_stay_indexable(self):
        for path in (
            "/courses/ml-zoomcamp",
            "/courses/ml-zoomcamp/01-intro",
            "/courses/ml-zoomcamp/01-intro/01-overview",
        ):
            with self.subTest(path=path):
                response = self.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("X-Robots-Tag", response)
                self.assertNotIn(COHORT_META, response.content)
                self.assertNotIn(b'name="robots" content="noindex', response.content)

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_page_cache_hit_of_a_cohort_root_keeps_noindex(self):
        from core import page_cache

        page_cache.reset_page_cache_state()
        self.addCleanup(page_cache.reset_page_cache_state)
        self.get("/courses/ml-zoomcamp/2026")
        hit = self.get("/courses/ml-zoomcamp/2026")
        self.assertEqual(hit.get("X-Page-Cache"), "HIT")
        self.assertEqual(hit["X-Robots-Tag"], "noindex, follow")
        module_cold = self.get("/courses/ml-zoomcamp/01-intro")
        module_hit = self.get("/courses/ml-zoomcamp/01-intro")
        self.assertEqual(module_hit.get("X-Page-Cache"), "HIT")
        for response in (module_cold, module_hit):
            self.assertNotIn("X-Robots-Tag", response)

    def test_every_cohort_route_is_covered_by_the_robots_rule(self):
        """A cohort route is named ``cohort`` (view-marked) or ``cohort_*``."""

        cohort_routes = [
            p for p in _course_patterns() if "<slug:cohort_identifier>" in str(p.pattern)
        ]
        self.assertGreater(len(cohort_routes), 10)
        for pattern in cohort_routes:
            with self.subTest(route=str(pattern.pattern)):
                self.assertTrue(
                    pattern.name == "cohort" or str(pattern.name).startswith("cohort_"),
                    f"{pattern.name} must be named cohort_* so core.robots keeps it noindex",
                )

    def test_guard_no_cache_class_makes_a_cohort_route_indexable(self):
        """Classify every cohort route as shareable: the header must stay noindex."""

        factory = RequestFactory()
        cohort_routes = [
            p
            for p in _course_patterns()
            if str(p.name).startswith("cohort_") and "<" in str(p.pattern)
        ]
        self.assertTrue(cohort_routes)
        shared = 0
        for pattern in cohort_routes:
            path = "/courses/" + str(pattern.pattern)
            for name, value in (
                ("<slug:course_slug>", "ml-zoomcamp"),
                ("<slug:cohort_identifier>", "2026"),
                ("<slug:homework_slug>", "hw1"),
                ("<slug:project_slug>", "p1"),
                ("<slug:module_slug>", "m1"),
                ("<slug:unit_slug>", "u1"),
                ("<str:homework_step>", "step"),
                ("<int:enrollment_id>", "1"),
                ("<int:review_id>", "1"),
                ("<int:submission_id>", "1"),
                ("<int:reward_id>", "1"),
            ):
                path = path.replace(name, value)
            with self.subTest(path=path):
                match = resolve(path)
                self.assertEqual(match.url_name, pattern.name)
                view = _resolved_view_path(match)
                request = factory.get(path, HTTP_HOST="datatalks.club", secure=True)
                request.resolver_match = match
                downstream = HttpResponse("<html></html>", content_type="text/html")
                downstream["X-Robots-Tag"] = "noindex, nofollow"
                with patch.dict(ROUTE_CACHE_CLASSES, {view: PUBLIC_CATALOG_DETAIL}):
                    result = ApexCutoverMiddleware(Mock(return_value=downstream))(request)
                if "s-maxage" in result.get("Cache-Control", ""):
                    shared += 1
                self.assertTrue(result["X-Robots-Tag"].startswith("noindex"))
        # The check means something only when routes reached the shared path
        # where the cutover lifts noindex from every other page.
        self.assertGreater(shared, 10)

    def test_guard_cohort_root_stays_noindex_under_any_shareable_class(self):
        view = "courses.views.course.course_view"
        for cache_class in ("editorial_detail", "public_hub_feed_sitemap", PUBLIC_CATALOG_DETAIL):
            with self.subTest(cache_class=cache_class):
                with patch.dict(ROUTE_CACHE_CLASSES, {view: cache_class}):
                    response = self.get("/courses/ml-zoomcamp/2026")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["X-Robots-Tag"], "noindex, follow")
                self.assertIn(COHORT_META, response.content)
