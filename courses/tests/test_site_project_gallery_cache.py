"""Shared caching of the site-wide project gallery (``/courses/projects``).

The anonymous gallery and its ``?page=N`` pages are the same bytes for every
logged-out reader, so they ride the origin anonymous page cache and, without
a query, the apex edge TTL.  Filters, malformed or out-of-range pages,
credentialed readers and the assignment-scoped gallery routes stay
``private, no-store``.
"""

import pickle
from typing import Any, cast
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse

from core import page_cache
from core.access_log_context import PAGE_CACHE_ENVIRON_KEY
from core.cache_backends import FailOpenRedisCache
from core.page_cache import reset_page_cache_state
from courses.models import Cohort, Course
from courses.models.project_repo_enrichment import ProjectRepoEnrichment
from courses.tests.test_site_project_gallery_query_budget import GalleryDatasetTestBase
from courses.views.project_gallery_groups import site_project_submissions

PRIVATE = {"private", "no-store"}


def _cache_keys():
    from core.page_cache import PAGE_CACHE_TABLE

    with connection.cursor() as cursor:
        cursor.execute(f"SELECT cache_key FROM {PAGE_CACHE_TABLE}")
        return [key for (key,) in cursor.fetchall()]


def _directives(response):
    return {part.strip().casefold() for part in response.get("Cache-Control", "").split(",")}


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class SiteGalleryAnonymousPageCacheTests(GalleryDatasetTestBase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        # The first row of page one carries a staff-only reviewer note.
        first_row = site_project_submissions().filter(passed=True).first()
        repo = first_row.github_link.removeprefix("https://github.com/")
        ProjectRepoEnrichment.objects.create(
            repo=repo,
            repo_lower=repo.lower(),
            card_summary="A pipeline",
            confidence="high",
            improvements="Staff-only reviewer note",
        )

    def setUp(self):
        super().setUp()
        reset_page_cache_state()

    def tearDown(self):
        reset_page_cache_state()
        super().tearDown()

    def _url(self, query=""):
        return reverse("all_projects") + query

    def test_route_has_its_own_view_for_the_cache_registry(self):
        match = resolve(reverse("all_projects"))
        self.assertEqual(
            f"{match.func.__module__}.{match.func.__name__}",
            "courses.views.site_project_gallery.site_project_gallery_view",
        )

    def test_anonymous_gallery_and_its_pages_are_served_from_the_page_cache(self):
        for query in ("", "?page=2", "?page=3"):
            with self.subTest(query=query):
                first = self.client.get(self._url(query))
                self.assertEqual(first.status_code, 200)
                self.assertNotIn("X-Page-Cache", first.headers)
                self.assertFalse(PRIVATE & _directives(first), first.get("Cache-Control"))
                with CaptureQueriesContext(connection) as captured:
                    second = self.client.get(self._url(query))
                self.assertEqual(second.headers.get("X-Page-Cache"), "HIT")
                self.assertLessEqual(len(captured), 2)
                self.assertEqual(second.content, first.content)

    def test_filtered_malformed_and_out_of_range_requests_are_never_shared(self):
        for query in (
            "?sort=bogus",
            "?sort=votes&sort=recent",
            "?course=de-zoomcamp&project=nope",
            "?hide_unavailable=on",
            "?page=abc",
            "?page=0",
            "?page=02",
            "?page=999",
            "?page=2&page=3",
            "?page=2&utm_source=x",
        ):
            with self.subTest(query=query):
                for _ in range(2):
                    response = self.client.get(self._url(query))
                    self.assertEqual(response.status_code, 200)
                    self.assertNotIn("X-Page-Cache", response.headers)
                    self.assertTrue(PRIVATE <= _directives(response), response["Cache-Control"])

    def _assert_shared(self, url):
        first = self.client.get(url)
        self.assertEqual(first.status_code, 200, url)
        self.assertNotIn("X-Page-Cache", first.headers)
        self.assertFalse(PRIVATE & _directives(first), first.get("Cache-Control"))
        with CaptureQueriesContext(connection) as captured:
            second = self.client.get(url)
        self.assertEqual(second.headers.get("X-Page-Cache"), "HIT", url)
        self.assertLessEqual(len(captured), 2)
        self.assertEqual(second.content, first.content)

    def test_bounded_gallery_filters_are_served_from_the_page_cache(self):
        # Intake 949f18e6: ?cohort= / ?project= / ?sort= always bypassed.
        family = reverse("all_projects") + "?course=de-zoomcamp"
        for url in (
            family,
            f"{family}&cohort=2025",
            f"{family}&cohort=2025&project=capstone",
            f"{family}&cohort=2025&page=1",
        ):
            with self.subTest(url=url):
                self._assert_shared(url)

    def test_a_cohort_without_submissions_is_a_bounded_filter(self):
        # Owner, 2026-12-11: a visible cohort before its first public
        # submission is still one of the course's cohorts, so its empty page
        # is shared like any other cohort's.
        family = reverse("all_projects") + "?course=de-zoomcamp"
        Cohort.objects.create(
            course=Course.objects.get(slug="de-zoomcamp"),
            slug="de-zoomcamp-2027",
            identifier="2027",
            year=2027,
            title="De Zoomcamp 2027",
            description="",
        )
        url = f"{family}&cohort=2027"

        self._assert_shared(url)

        # The shared page is the empty selection, not a form error.
        served = self.client.get(url)
        self.assertEqual(served.headers.get("X-Page-Cache"), "HIT")
        self.assertContains(served, '<option value="2027" selected>')
        self.assertContains(served, "No submissions match these filters")
        self.assertNotContains(served, "Select a valid choice")

    def test_an_unknown_filter_value_never_becomes_a_stored_page(self):
        family = reverse("all_projects") + "?course=de-zoomcamp"
        for query in (
            "&project=nope",  # a project without a cohort is dropped
            "&cohort=2025&project=nope",
            "&cohort=1999",  # an unknown cohort is dropped, never refused
            "&sort=votes",
            "&sort=bogus",
            "&sort=votes&sort=recent",
        ):
            with self.subTest(query=query):
                for _ in range(2):
                    response = self.client.get(family + query)
                    self.assertEqual(response.status_code, 200)
                    self.assertNotIn("X-Page-Cache", response.headers)
                    self.assertTrue(PRIVATE <= _directives(response))
        dropped = self.client.get(family + "&cohort=1999")
        self.assertFalse(dropped.context["gallery_filters"].errors)
        self.assertNotContains(dropped, "Select a valid choice")
        # A repeated cohort is a 404, which is never stored.
        self.assertEqual(self.client.get(family + "&cohort=2025&cohort=2024").status_code, 404)
        self.assertEqual(
            [key for key in _cache_keys() if "project=nope" in key and "zzz" not in key],
            [],
        )

    def test_signed_in_staff_bypass_the_cache_and_never_see_review_notes(self):
        anonymous = self.client.get(self._url())
        self.assertNotContains(anonymous, "Staff-only reviewer note")
        self.assertEqual(self.client.get(self._url()).headers.get("X-Page-Cache"), "HIT")

        staff = get_user_model().objects.create_user(
            username="gallery-staff", email="gallery-staff@example.invalid", is_staff=True
        )
        self.client.force_login(staff)
        response = self.client.get(self._url())
        self.assertNotIn("X-Page-Cache", response.headers)
        self.assertTrue(PRIVATE <= _directives(response))
        # Internal review notes are never rendered, not even for staff.
        self.assertNotContains(response, "Staff-only reviewer note")

        # The staff render never primes the anonymous entry either.
        self.client.logout()
        reset_page_cache_state()
        self.client.force_login(staff)
        self.client.get(self._url())
        self.client.logout()
        fresh = self.client.get(self._url())
        self.assertNotIn("X-Page-Cache", fresh.headers)
        self.assertNotContains(fresh, "Staff-only reviewer note")

    def test_canonical_filtered_pages_share_only_anonymous_html(self):
        url = self._url("?course=de-zoomcamp&page=2")
        staff = get_user_model().objects.create_user(
            username="filtered-gallery-staff",
            email="filtered-gallery-staff@example.invalid",
            is_staff=True,
        )
        signed_in = Client()
        signed_in.force_login(staff)
        private = signed_in.get(url)
        self.assertEqual(private.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "bypass")
        self.assertTrue(PRIVATE <= _directives(private))
        self.assertNotContains(private, "Staff-only reviewer note")

        anonymous = self.client.get(url)
        self.assertEqual(anonymous.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "miss")
        self.assertFalse(PRIVATE & _directives(anonymous))
        self.assertFalse(anonymous.cookies)
        self.assertNotContains(anonymous, "Staff-only reviewer note")
        self.assertNotEqual(private.content, anonymous.content)
        warm = Client().get(url)
        self.assertEqual(warm.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(warm.content, anonymous.content)

        unknown_cookie = Client()
        unknown_cookie.cookies["viewer-state"] = "opaque"
        for private_request in (
            signed_in.get(url),
            unknown_cookie.get(url),
            Client().get(url, headers={"Authorization": "Bearer synthetic"}),
        ):
            self.assertEqual(private_request.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "bypass")
            self.assertTrue(PRIVATE <= _directives(private_request))
            self.assertNotIn("X-Page-Cache", private_request.headers)

    def test_assignment_scoped_gallery_is_stored_at_the_origin_only(self):
        """Private at the edge; the origin's page cache stores it (intake 8885c3d4)."""

        url = reverse(
            "cohort_project_list",
            kwargs={
                "course_slug": "de-zoomcamp",
                "cohort_identifier": "2025",
                "project_slug": "capstone",
            },
        )
        hits = []
        for _ in range(2):
            response = self.client.get(url)
            hits.append(response.headers.get("X-Page-Cache") == "HIT")
            self.assertTrue(PRIVATE <= _directives(response), response.get("Cache-Control"))
        self.assertEqual(hits, [False, True])

    def test_warm_shared_miss_batches_shared_reads_without_individual_gets(self):
        # A page-cache miss whose shared values are already warm (another
        # page of the same selection) must not read them one GET each: the
        # constant keys ride the path manifest, the per-selection keys one
        # explicit get_many. Production, Dec 2026: ~8 Redis round trips on
        # every anonymous miss of this route.
        from unittest import mock

        from django.core.cache import caches

        base = reverse("all_projects")
        self.client.get(base)  # warms the selection's shared values
        backend = caches["anonymous_pages"]
        get_many_calls: list[int] = []
        get_calls: list[str] = []
        real_get_many = backend.get_many
        real_get = backend.get

        def counting_get_many(keys, *args, **kwargs):
            get_many_calls.append(len(keys))
            return real_get_many(keys, *args, **kwargs)

        def counting_get(key, *args, **kwargs):
            get_calls.append(str(key))
            return real_get(key, *args, **kwargs)

        with (
            mock.patch.object(backend, "get_many", counting_get_many),
            mock.patch.object(backend, "get", counting_get),
        ):
            response = self.client.get(f"{base}?page=2")
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(get_calls, [])
        # Page lookup, path manifest values, one selection batch: nothing else.
        self.assertLessEqual(len(get_many_calls), 3, get_many_calls)

    def test_cold_header_is_loaded_once_per_verified_generation(self):
        from core import context_processors

        context_processors._GALLERY_CHROME.clear()
        with mock.patch.object(
            context_processors, "_public_chrome", wraps=context_processors._public_chrome
        ) as load:
            self.client.get(self._url("?page=1"))
            self.client.get(self._url("?page=2"))
            self.assertEqual(load.call_count, 1)
            page_cache.invalidate_anonymous_page_cache()
            self.client.get(self._url("?page=3"))
            self.assertEqual(load.call_count, 2)

    def test_gunicorn_gallery_miss_bundles_recent_path_and_page_store(self):
        from django.core.cache import caches

        real = caches["anonymous_pages"]
        backend = FailOpenRedisCache("redis://127.0.0.1:1", {})
        redis_client = mock.Mock()
        url = self._url("?course=de-zoomcamp&page=2")
        with (
            mock.patch.object(backend, "get_many", side_effect=real.get_many),
            mock.patch.object(
                backend,
                "add_many_nx",
                side_effect=lambda items: {
                    key: real.add(key, value, ttl) for key, (value, ttl) in items.items()
                },
            ),
            mock.patch.object(cast(Any, backend)._cache, "get_client", return_value=redis_client),
            mock.patch.object(page_cache, "_backend", return_value=backend),
        ):
            response = self.client.get(url, SERVER_SOFTWARE="gunicorn/test")
        self.assertEqual(response.status_code, 200)
        redis_client.eval.assert_called_once()
        script, key_count, *args = redis_client.eval.call_args.args
        self.assertIn("ZADD", script)
        self.assertEqual(args[key_count - 1], backend.make_key(page_cache.RECENT_PATHS_KEY))
        self.assertEqual(args[-3], "/courses/projects")
        self.assertEqual(args[-1], page_cache.RECENT_PATHS_SECONDS)
        page_position = next(
            i for i, key in enumerate(args[:key_count]) if "/courses/projects" in key
        )
        entry = pickle.loads(args[key_count + 2 * page_position])
        self.assertEqual(page_cache._entry_body(entry), response.content)

    def test_per_selection_values_stay_off_the_path_manifest(self):
        # The facet options and the page below vary by the query string, so
        # listing them would churn the path's prefetch manifest on a
        # crawler's walk (every selection adds its own keys, evicting the
        # constant ones). They ride the explicit selection batch instead.
        from django.core.cache import caches

        from core.shared_public_cache import _manifest_key

        base = reverse("all_projects")
        for query in ("", "?page=2", "?course=de-zoomcamp", "?course=de-zoomcamp&cohort=2025"):
            self.client.get(base + query)
        manifest = caches["anonymous_pages"].get(_manifest_key(base))
        keys = manifest.get("keys", []) if isinstance(manifest, dict) else []
        for key in keys:
            self.assertNotIn(":project-gallery-facet-options:", key)
            self.assertNotIn(":project-gallery-page:", key)
            self.assertNotIn(":project-gallery-pks:", key)


@override_settings(
    ALLOWED_HOSTS=["datatalks.club"],
    APEX_CUTOVER_ENABLED=True,
)
class SiteGalleryEdgeCacheTests(GalleryDatasetTestBase):
    def test_query_free_gallery_opts_in_to_the_short_edge_ttl(self):
        for url in (reverse("all_projects"),):
            with self.subTest(url=url):
                response = self.client.get(url, HTTP_HOST="datatalks.club", secure=True)
                self.assertEqual(response.status_code, 200)
                directives = _directives(response)
                self.assertNotIn("must-revalidate", directives)
                for directive in ("public", "max-age=0", "s-maxage=300"):
                    self.assertIn(directive, directives)

    def test_paginated_and_filtered_gallery_get_no_edge_ttl(self):
        for query in ("?page=2", "?course=de-zoomcamp&page=2", "?sort=votes"):
            with self.subTest(query=query):
                response = self.client.get(
                    reverse("all_projects") + query, HTTP_HOST="datatalks.club", secure=True
                )
                self.assertNotIn("s-maxage=300", _directives(response))
