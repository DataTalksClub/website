"""Gallery rows stay off the prefetch list; the ordered pk list is shared (intake d981bebb).

Production, 9 Dec 2026: ``/courses/projects`` was the route with the most
requests over 300 ms.  The shared-value prefetch list is keyed by the path,
so every ``?page=N`` of a gallery shared one list that filled with other
pages' ~120 KB row values: each request fetched and unpickled 5-6 MB and
still missed its own page.  Every page also re-sorted and re-counted the
whole gallery, and an anonymous miss wrote a page value nobody read again
(the page cache already holds the HTML).  These tests pin the fix.
"""

from __future__ import annotations

import pickle
import re
from typing import Any
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from core import page_cache
from core.access_log_context import PAGE_CACHE_ENVIRON_KEY
from core.page_cache import PAGE_CACHE_TABLE, reset_page_cache_state
from core.request_cache import bind_request_memo, reset_request_memo
from core.shared_public_cache import _backend as shared_backend
from core.shared_public_cache import _manifest_key, shared_public_value
from core.views import PRODUCTION_ROBOTS_BODY
from courses.tests.test_site_project_gallery_query_budget import GalleryDatasetTestBase
from courses.views.project_gallery_groups import paginate_submissions, site_project_submissions
from courses.views.site_project_gallery import _apply_filters

_GALLERY_VALUE_NAMES = (":project-gallery-page:", ":project-list-rows:", ":project-gallery-pks:")
#: AC: the prefetch read of a gallery page stays under this many bytes.
PREFETCH_BYTES_LIMIT = 50 * 1024


class _RecordingBackend:
    """The real shared backend, recording what ``get_many`` returned and what ``set`` stored."""

    def __init__(self, real: Any) -> None:
        self.real = real
        self.prefetched_bytes = 0
        self.stored_keys: list[str] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self.real, name)

    def get_many(self, keys, *args, **kwargs):
        found = self.real.get_many(keys, *args, **kwargs)
        for key, value in found.items():
            if key.startswith("anon-page:shared:"):
                self.prefetched_bytes += len(pickle.dumps(value))
        return found

    def set(self, key, value, *args, **kwargs):
        self.stored_keys.append(str(key))
        return self.real.set(key, value, *args, **kwargs)


def _app_queries(captured) -> list[str]:
    """Database statements the gallery ran; the tests' page cache is a table, prod's is Redis."""

    return [
        entry["sql"]
        for entry in captured
        if PAGE_CACHE_TABLE not in entry["sql"] and "SAVEPOINT" not in entry["sql"]
    ]


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class GalleryPrefetchManifestTests(GalleryDatasetTestBase):
    def setUp(self) -> None:
        super().setUp()
        reset_page_cache_state()
        self.member = get_user_model().objects.create_user(
            username="gallery-prefetch-member", email="gallery-prefetch-member@example.invalid"
        )

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _manifest(self, path: str) -> list[str]:
        manifest = shared_backend().get(_manifest_key(path))
        return list(manifest.get("keys", [])) if isinstance(manifest, dict) else []

    def _get(self, url: str, recording: _RecordingBackend | None = None):
        if recording is None:
            response = self.client.get(url)
        else:
            with (
                mock.patch.object(page_cache, "_backend", lambda: recording),
                mock.patch("core.shared_public_cache._backend", lambda: recording),
            ):
                response = self.client.get(url)
        self.assertEqual(response.status_code, 200, url)
        return response

    def test_gallery_values_never_join_the_path_prefetch_list(self) -> None:
        # Signed-in readers bypass the page cache, so every page of the walk
        # goes through the shared values -- the case that filled the list.
        self.client.force_login(self.member)
        assignment = reverse(
            "project_list",
            kwargs={"course_slug": "de-zoomcamp-2025", "project_slug": "capstone"},
        )
        for path in (reverse("all_projects"),):
            with self.subTest(path=path):
                for page in ("1", "2", "3", "1", "2"):
                    self._get(f"{path}?page={page}")
                self._get(f"{path}?sort=votes")
                manifest = self._manifest(path)
                for key in manifest:
                    for name in _GALLERY_VALUE_NAMES:
                        self.assertNotIn(name, key)
                recording = _RecordingBackend(shared_backend())
                self._get(f"{path}?page=2", recording)
                self.assertLess(recording.prefetched_bytes, PREFETCH_BYTES_LIMIT)
        self.client.logout()
        self.client.get(assignment)
        self.client.get(assignment)
        for key in self._manifest(assignment):
            self.assertNotIn(":project-list-rows:", key)

    def test_values_without_a_query_address_still_prefetch(self) -> None:
        # A course, cohort or lesson value (prefetch left on) is still listed
        # and comes back in the next request's one get_many.
        path = "/courses/prefetch-probe"
        builds: list[int] = []

        def build() -> dict[str, str]:
            builds.append(1)
            return {"title": "probe"}

        for _ in range(2):
            token = bind_request_memo(path)
            try:
                self.assertEqual(
                    shared_public_value("probe", build, parts=(1,)), {"title": "probe"}
                )
            finally:
                reset_request_memo(token)
        self.assertEqual(len(builds), 1)
        manifest = self._manifest(path)
        self.assertEqual(len(manifest), 1)
        self.assertIn(":probe:", manifest[0])
        recording = _RecordingBackend(shared_backend())
        token = bind_request_memo(path)
        try:
            with mock.patch("core.shared_public_cache._backend", lambda: recording):
                shared_public_value("probe", build, parts=(1,))
        finally:
            reset_request_memo(token)
        self.assertGreater(recording.prefetched_bytes, 0)
        self.assertEqual(len(builds), 1)

    def test_an_unlisted_value_is_still_shared(self) -> None:
        path = "/courses/prefetch-probe-off"
        builds: list[int] = []

        def build() -> int:
            builds.append(1)
            return 7

        for _ in range(2):
            token = bind_request_memo(path)
            try:
                shared_public_value("probe-off", build, prefetch=False)
            finally:
                reset_request_memo(token)
        self.assertEqual(len(builds), 1)
        self.assertEqual(self._manifest(path), [])


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class GalleryUncachedPageStatementTests(GalleryDatasetTestBase):
    """AC2: at most 2 statements for an uncached site gallery page once the pk list is shared."""

    def setUp(self) -> None:
        super().setUp()
        reset_page_cache_state()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _anonymous_miss(self, url: str) -> tuple[Any, list[str]]:
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200, url)
        self.assertEqual(response.wsgi_request.META.get(PAGE_CACHE_ENVIRON_KEY), "miss", url)
        return response, _app_queries(captured)

    def test_first_later_and_filtered_pages_run_at_most_two_statements(self) -> None:
        base = reverse("all_projects")
        # The first page of a selection builds its ordered pk list once ...
        _response, first = self._anonymous_miss(base)
        self.assertTrue(any("ORDER BY" in sql for sql in first), first)
        # ... a later page of the same selection only hydrates its own rows.
        for url in (f"{base}?page=2", f"{base}?page=3"):
            with self.subTest(url=url):
                _response, queries = self._anonymous_miss(url)
                self.assertLessEqual(len(queries), 2, [sql[:160] for sql in queries])
                self.assertFalse(any("COUNT(*)" in sql for sql in queries), queries)
        # A filtered selection has its own list: first page builds, later pages reuse.
        # (``?sort=`` is gone since 946a232a; a query the cache does not allow
        # bypasses it, so the filtered walk uses a bounded facet instead.)
        self._anonymous_miss(f"{base}?repos=available")
        _response, queries = self._anonymous_miss(f"{base}?page=2&repos=available")
        self.assertLessEqual(len(queries), 2, [sql[:160] for sql in queries])
        # A walk through one course's pages (the most common miss in
        # production): the picked course is shared too, so page 2 is still
        # its rows plus their enrichments and card facets.
        self._anonymous_miss(f"{base}?course=de-zoomcamp")
        _response, queries = self._anonymous_miss(f"{base}?course=de-zoomcamp&page=2")
        self.assertLessEqual(len(queries), 2, [sql[:160] for sql in queries])

    def test_a_new_selection_under_a_read_course_runs_at_most_two_statements(self) -> None:
        # Production, 10 Dec: most misses were the first page of a cohort or
        # project selection nobody had read that minute, so every value keyed
        # by the selection was cold and a miss ran 10-13 statements.  The
        # course's index serves every selection under it.
        base = reverse("all_projects")
        self._anonymous_miss(f"{base}?course=de-zoomcamp")
        for query in (
            "course=de-zoomcamp&cohort=2025",
            "course=de-zoomcamp&cohort=2024",
            "course=de-zoomcamp&cohort=2024&project=capstone",
            "course=de-zoomcamp&page=2",
            "course=de-zoomcamp&repos=available",
        ):
            with self.subTest(query=query):
                _response, queries = self._anonymous_miss(f"{base}?{query}")
                self.assertLessEqual(len(queries), 2, [sql[:160] for sql in queries])

    def test_ordering_counts_and_pagination_are_unchanged(self) -> None:
        base = reverse("all_projects")
        eligible = site_project_submissions().filter(passed=True)
        for query, sort in (
            ({}, "cohort"),
            ({"sort": "votes"}, "votes"),
            ({"sort": "recent"}, "recent"),
        ):
            for page in ("1", "2", "3", "999"):
                with self.subTest(sort=sort, page=page):

                    class _Filters:
                        cleaned_data = {"course": "", "cohort": "", "project": "", "sort": sort}

                        @staticmethod
                        def is_valid() -> bool:
                            return True

                    expected = paginate_submissions(_apply_filters(eligible, _Filters), page, 25)
                    response = self.client.get(base, {**query, "page": page})
                    self.assertEqual(response.status_code, 200)
                    rows = list(response.context["submissions"])
                    self.assertEqual(
                        [row.pk for row in rows], [row.pk for row in expected.object_list]
                    )
                    self.assertEqual(response.context["gallery_total"], expected.paginator.count)
                    self.assertEqual(response.context["submissions_page"].number, expected.number)


class CourseIndexSelectionTests(GalleryDatasetTestBase):
    """A picked course's selections from its index list what the SQL path lists."""

    def test_index_rows_order_counts_and_options_match_the_query_path(self) -> None:
        base = reverse("all_projects")
        for query in (
            {"course": "de-zoomcamp"},
            {"course": "ml-zoomcamp", "sort": "votes"},
            {"course": "de-zoomcamp", "cohort": "2025"},
            {"course": "de-zoomcamp", "cohort": "2024", "sort": "recent"},
            {"course": "ml-zoomcamp", "cohort": "2025", "project": "capstone", "sort": "score"},
            {"course": "de-zoomcamp", "repos": "available"},
            {"course": "ml-zoomcamp", "cohort": "2024", "repos": "available", "sort": "votes"},
        ):
            for page in ("1", "2", "999"):
                with self.subTest(query=query, page=page):
                    indexed = self.client.get(base, {**query, "page": page})
                    self.assertEqual(indexed.status_code, 200)
                    # The query path: no index (its scope check reads the index too).
                    with (
                        mock.patch(
                            "courses.views.site_project_gallery._course_index", return_value=None
                        ),
                        mock.patch("courses.views.site_project_gallery._check_scope_query"),
                    ):
                        reference = self.client.get(base, {**query, "page": page})
                    self.assertEqual(
                        [row.pk for row in indexed.context["submissions"]],
                        [row.pk for row in reference.context["submissions"]],
                    )
                    self.assertTrue(indexed.context["submissions"])
                    for name in ("gallery_total", "gallery_facet_filters", "gallery_course_count"):
                        self.assertEqual(indexed.context[name], reference.context[name], name)
                    self.assertEqual(
                        indexed.context["submissions_page"].number,
                        reference.context["submissions_page"].number,
                    )
                    for field in ("course", "cohort", "project"):
                        self.assertEqual(
                            list(indexed.context["gallery_filters"].fields[field].choices),
                            list(reference.context["gallery_filters"].fields[field].choices),
                        )

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_a_walk_through_one_course_builds_its_index_once(self) -> None:
        # Every cohort, project, sort and page under a course builds the same
        # index once; a selection's few-KB result is written once and read by
        # its other pages, so a page never unpickles the whole index.
        reset_page_cache_state()
        self.addCleanup(reset_page_cache_state)
        base = reverse("all_projects")
        recording = _RecordingBackend(shared_backend())
        with (
            mock.patch.object(page_cache, "_backend", lambda: recording),
            mock.patch("core.shared_public_cache._backend", lambda: recording),
        ):
            for query in (
                "course=ml-zoomcamp",
                "course=ml-zoomcamp&cohort=2025",
                "course=ml-zoomcamp&cohort=2024",
                "course=ml-zoomcamp&cohort=2024&project=capstone",
                "course=ml-zoomcamp&page=2",
            ):
                self.assertEqual(self.client.get(f"{base}?{query}").status_code, 200, query)
        index_writes = [
            key for key in recording.stored_keys if ":project-gallery-course-index:" in key
        ]
        self.assertEqual(len(index_writes), 1, index_writes)
        selection_writes = [
            key for key in recording.stored_keys if ":project-gallery-selection:" in key
        ]
        # Four distinct selections; ``page=2`` reuses the first one's result.
        self.assertEqual(len(selection_writes), 4, selection_writes)
        for name in (
            ":project-gallery-pks:",
            ":project-gallery-facet-options:",
            ":project-gallery-page:",
        ):
            self.assertFalse([key for key in recording.stored_keys if name in key], name)

    def test_an_unknown_course_404s_and_an_unknown_cohort_is_dropped(self) -> None:
        base = reverse("all_projects")
        self.assertEqual(self.client.get(base, {"course": "no-such-course"}).status_code, 404)
        # Owner, 2026-12-11 (spec 02): an unknown cohort of a known course is
        # dropped silently and the course lists as usual.
        dropped = self.client.get(base, {"course": "de-zoomcamp", "cohort": "1999"})
        self.assertEqual(dropped.status_code, 200)
        self.assertFalse(dropped.context["gallery_filters"].errors)
        self.assertEqual(
            dropped.context["gallery_total"],
            self.client.get(base, {"course": "de-zoomcamp"}).context["gallery_total"],
        )
        self.assertEqual(
            self.client.get(base, {"course": "de-zoomcamp", "cohort": "2024"}).status_code, 200
        )


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class AnonymousGalleryStoresNoRowsValueTests(GalleryDatasetTestBase):
    """AC3: the page cache holds the HTML; no second per-page rows copy goes to Redis."""

    def setUp(self) -> None:
        super().setUp()
        reset_page_cache_state()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def test_a_stored_anonymous_page_writes_no_page_rows_value(self) -> None:
        for path in (reverse("all_projects"),):
            for url in (path, f"{path}?page=2"):
                with self.subTest(url=url):
                    recording = _RecordingBackend(shared_backend())
                    with (
                        mock.patch.object(page_cache, "_backend", lambda r=recording: r),
                        mock.patch("core.shared_public_cache._backend", lambda r=recording: r),
                    ):
                        miss = self.client.get(url)
                    self.assertEqual(miss.wsgi_request.META.get(PAGE_CACHE_ENVIRON_KEY), "miss")
                    self.assertFalse(
                        [key for key in recording.stored_keys if ":project-gallery-page:" in key]
                    )
                    hit = self.client.get(url)
                    self.assertEqual(hit.wsgi_request.META.get(PAGE_CACHE_ENVIRON_KEY), "hit")
                    self.assertEqual(hit.content, miss.content)

    def test_signed_in_readers_still_share_the_page_value(self) -> None:
        member = get_user_model().objects.create_user(
            username="gallery-rows-member", email="gallery-rows-member@example.invalid"
        )
        self.client.force_login(member)
        recording = _RecordingBackend(shared_backend())
        with (
            mock.patch.object(page_cache, "_backend", lambda: recording),
            mock.patch("core.shared_public_cache._backend", lambda: recording),
        ):
            self.assertEqual(self.client.get(f"{reverse('all_projects')}?page=2").status_code, 200)
        self.assertTrue([key for key in recording.stored_keys if ":project-gallery-page:" in key])


def _robots_rules(body: str, agent: str) -> list[str]:
    rules: list[str] = []
    current = False
    for line in body.splitlines():
        field, _, value = line.partition(": ")
        if field == "User-agent":
            current = value == agent
        elif field == "Disallow" and current:
            rules.append(value)
    return rules


def _disallowed(rules: list[str], url: str) -> bool:
    """Google's robots matching: prefix match, ``*`` any run, ``$`` the end."""

    for rule in rules:
        pattern = "".join(".*" if char == "*" else re.escape(char) for char in rule.rstrip("$"))
        if re.match(pattern + ("$" if rule.endswith("$") else ""), url):
            return True
    return False


class GalleryRobotsTests(TestCase):
    def test_query_variants_of_both_galleries_are_disallowed_and_bare_paths_crawlable(self) -> None:
        for agent in ("*", "dotbot"):
            rules = _robots_rules(PRODUCTION_ROBOTS_BODY, agent)
            with self.subTest(agent=agent):
                for url in (
                    "/courses/projects?page=2",
                    "/courses/projects?sort=votes&page=7",
                    "/courses/de-zoomcamp/projects?page=3",
                    "/courses/ml-zoomcamp/projects?year=2025&page=2",
                ):
                    self.assertTrue(_disallowed(rules, url), url)
                for url in (
                    "/courses/projects",
                    "/courses/de-zoomcamp/projects",
                    "/courses/de-zoomcamp",
                    "/courses/de-zoomcamp/2025/project/capstone/list",
                ):
                    self.assertFalse(_disallowed(rules, url), url)
