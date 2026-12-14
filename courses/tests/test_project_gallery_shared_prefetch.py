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
from array import array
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
from courses.models import ProjectSubmission
from courses.models.project import RepoStatus
from courses.models.project_repo_enrichment import ProjectRepoEnrichment, ProjectRepoFacet
from courses.tests.test_site_project_gallery_query_budget import GalleryDatasetTestBase
from courses.views import site_project_gallery
from courses.views.project_gallery_groups import paginate_submissions, site_project_submissions
from courses.views.site_project_gallery import (
    _apply_filters,
    _course_facet_matches,
    _course_index,
    _course_project_keys,
)

_GALLERY_VALUE_NAMES = (":project-gallery-page:", ":project-list-rows:", ":project-gallery-pks:")
#: AC: the prefetch read of a gallery page stays under this many bytes.
PREFETCH_BYTES_LIMIT = 50 * 1024


class _RecordingBackend:
    """The real shared backend, recording what ``get_many`` returned and what it stored."""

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

    def set_many(self, data, *args, **kwargs):
        self.stored_keys.extend(str(key) for key in data)
        return self.real.set_many(data, *args, **kwargs)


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

    def test_cold_selection_reads_index_and_card_data_in_two_statements(self) -> None:
        ProjectRepoFacet.objects.create(
            enrichment=ProjectRepoEnrichment.objects.get(repo_lower="de-zoomcamp-2024/repo-0"),
            key="cloud",
            value="aws",
            confidence="high",
        )
        repo = "ml-zoomcamp-2025/repo-0"
        enrichment = ProjectRepoEnrichment.objects.create(repo=repo, repo_lower=repo)
        ProjectRepoFacet.objects.create(
            enrichment=enrichment, key="cloud", value="aws", confidence="high"
        )
        base = reverse("all_projects")
        self._anonymous_miss(base)  # seed independent site chrome and public course choices
        for query in ("course=de-zoomcamp&page=2", "course=ml-zoomcamp&cloud=aws", "cloud=aws"):
            with self.subTest(query=query):
                url = f"{base}?{query}"
                response, queries = self._anonymous_miss(url)
                self.assertEqual(len(queries), 2, queries)
                self.assertTrue(response.context["submissions"])
                with CaptureQueriesContext(connection) as captured:
                    warm = self.client.get(url)
                self.assertEqual(_app_queries(captured), [])
                self.assertEqual(warm.headers.get("X-Page-Cache"), "HIT")
                self.assertEqual(warm.content, response.content)

    def test_cold_index_uses_live_enrichment_if_a_submission_changes(self) -> None:
        submission = self.submissions[15]
        old_slug = submission.github_link.removeprefix("https://github.com/")
        new_slug = "renamed-learner/fresh-repository"
        ProjectRepoEnrichment.objects.create(
            repo=old_slug, repo_lower=old_slug, title="Stale gallery title", confidence="high"
        )
        ProjectRepoEnrichment.objects.create(
            repo=new_slug, repo_lower=new_slug, title="Current gallery title", confidence="high"
        )
        hydrate = site_project_gallery._hydrate_gallery_page

        def update_then_hydrate(page_ids):
            ProjectSubmission.objects.filter(pk=submission.pk).update(
                github_link=f"https://github.com/{new_slug}"
            )
            return hydrate(page_ids)

        with mock.patch.object(
            site_project_gallery, "_hydrate_gallery_page", side_effect=update_then_hydrate
        ):
            response, _queries = self._anonymous_miss(
                reverse("all_projects") + "?course=de-zoomcamp&cohort=2025"
            )
        self.assertContains(response, "Current gallery title")
        self.assertNotContains(response, "Stale gallery title")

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
        # index once, and every selection is cut from it per request: the
        # packed index is small enough that no per-selection value is stored
        # (intake f1569b00), so a new selection never reads anything else.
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
        for name in (
            ":project-gallery-selection:",
            ":project-gallery-course-meta:",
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


# A picked course's gallery index is packed and read in one batch (intake f1569b00).
#
# Production, 12 Dec 2026: ``/courses/projects`` was the slowest anonymous
# route outside the job board.  Every slow trace was a filtered or paginated
# page-cache miss that read 366-439 KB of shared values (``spc_bytes``) in 7-13
# Redis round trips: the course's meta, the path manifest, a selection batch,
# the selection again and -- for a selection nobody had read that hour -- the
# course's whole row index, ``(pk, cohort, project, passed, repo_gone,
# project_key)`` tuples beside a project-key to facet-rows map.
#
# The index is now columns in one compressed blob (primary keys, codes, flags,
# facet groups and a bitset per facet value), every selection is cut from it
# per request, and the request's shared values are fetched in one batch before
# the scope check.  These tests pin that a selection lists exactly what the SQL
# path lists, that the stored index holds no per-row strings, and that a
# filtered or paginated miss stays within four round trips with no single
# ``GET``.

#: The backend calls that are one round trip each.
_ROUND_TRIPS = frozenset(
    {"get", "get_many", "set", "set_many", "set_many_pickled", "add", "delete", "touch"}
)

#: Selections under a picked course: cohorts (passed and failed rows),
#: assignments, hidden repositories, facets (universal, course-only and a
#: practice), combinations, and pages.
_COURSE_QUERIES: tuple[dict[str, str], ...] = (
    {"course": "de-zoomcamp"},
    {"course": "de-zoomcamp", "page": "2"},
    {"course": "de-zoomcamp", "cohort": "2025"},
    {"course": "de-zoomcamp", "cohort": "2025", "page": "2"},
    {"course": "de-zoomcamp", "cohort": "2024", "project": "capstone"},
    {"course": "de-zoomcamp", "repos": "available"},
    {"course": "de-zoomcamp", "cohort": "2025", "repos": "available"},
    {"course": "de-zoomcamp", "cloud": "gcp"},
    {"course": "de-zoomcamp", "cloud": "aws"},
    {"course": "de-zoomcamp", "orchestrator": "airflow"},
    {"course": "de-zoomcamp", "practice": "docker"},
    {"course": "de-zoomcamp", "practice": "docker", "cloud": "gcp"},
    {"course": "de-zoomcamp", "cloud": "azure"},
    {"course": "de-zoomcamp", "cohort": "2025", "cloud": "gcp", "repos": "available"},
    {"course": "ml-zoomcamp", "cohort": "2024", "page": "999"},
    {"course": "ml-zoomcamp", "cloud": "gcp"},
)


class _CountingBackend:
    """The real shared backend, recording each round trip and the bytes it read."""

    def __init__(self, real: Any) -> None:
        self.real = real
        self.calls: list[str] = []
        self.read_bytes = 0
        self.read_keys: list[str] = []

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self.real, name)
        if name not in _ROUND_TRIPS or not callable(attribute):
            return attribute

        def counted(*args: Any, **kwargs: Any) -> Any:
            self.calls.append(name)
            result = attribute(*args, **kwargs)
            if name == "get_many" and isinstance(result, dict):
                for key, value in result.items():
                    if str(key).startswith("anon-page:shared:"):
                        self.read_keys.append(str(key))
                        self.read_bytes += len(pickle.dumps(value, pickle.HIGHEST_PROTOCOL))
            return result

        return counted


class PackedGalleryDatasetTestBase(GalleryDatasetTestBase):
    """The gallery dataset plus failed rows, folders, clone URLs, gone repositories and facets."""

    failed: ProjectSubmission
    folder: ProjectSubmission
    clone: ProjectSubmission

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        de_2025 = [
            submission
            for submission in cls.submissions
            if submission.github_link.startswith("https://github.com/de-zoomcamp-2025/")
        ]
        project, cohort = de_2025[0].project, de_2025[0].project.course
        # A failed row (listed only once its cohort is picked), a folder inside
        # a bigger repository and a clone URL of a faceted repository.
        cls.failed = cls._submission(
            project, cohort, "https://github.com/de-zoomcamp-2025/failed-one"
        )
        ProjectSubmission.objects.filter(pk=cls.failed.pk).update(passed=False)
        cls.folder = cls._submission(
            project, cohort, "https://github.com/learner/course-notes/tree/main/capstone"
        )
        cls.clone = cls._submission(
            project, cohort, "https://github.com/de-zoomcamp-2025/repo-1.git"
        )
        # The checker found one repository gone; another one it found available.
        ProjectSubmission.objects.filter(pk=de_2025[3].pk).update(repo_status=RepoStatus.NOT_FOUND)
        facets = {
            "de-zoomcamp-2025/repo-1": [
                ("cloud", "gcp"),
                ("has_docker", "true"),
                ("orchestrator", "airflow"),
            ],
            "de-zoomcamp-2025/repo-2": [("cloud", "aws"), ("has_docker", "true")],
            "de-zoomcamp-2025/repo-3": [("cloud", "gcp")],
            "de-zoomcamp-2024/repo-4": [("cloud", "gcp"), ("has_docker", "true")],
            # The folder's own facets; the repository around it carries others.
            "learner/course-notes/capstone": [("cloud", "gcp"), ("has_docker", "true")],
            "learner/course-notes": [("cloud", "aws")],
            "ml-zoomcamp-2025/repo-0": [("cloud", "gcp")],
        }
        for repo, rows in facets.items():
            enrichment, _created = ProjectRepoEnrichment.objects.get_or_create(
                repo_lower=repo, defaults={"repo": repo, "confidence": "high"}
            )
            for key, value in rows:
                ProjectRepoFacet.objects.create(
                    enrichment=enrichment, key=key, value=value, confidence="high"
                )

    def setUp(self) -> None:
        super().setUp()
        reset_page_cache_state()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()


class PackedIndexSelectionTests(PackedGalleryDatasetTestBase):
    """Every selection cut from the packed index lists what the SQL path lists."""

    def _reference(self, base: str, query: dict[str, str]):
        # The query path: no index, so the selection is ordered and facet-matched in SQL.
        with (
            mock.patch.object(site_project_gallery, "_course_index", return_value=None),
            mock.patch.object(site_project_gallery, "_check_scope_query"),
        ):
            return self.client.get(base, query)

    def test_selections_match_the_query_path(self) -> None:
        base = reverse("all_projects")
        listed_any_facet = False
        for query in _COURSE_QUERIES:
            with self.subTest(query=query):
                indexed = self.client.get(base, query)
                reference = self._reference(base, query)
                self.assertEqual(indexed.status_code, 200)
                self.assertEqual(reference.status_code, 200)
                self.assertEqual(
                    [row.pk for row in indexed.context["submissions"]],
                    [row.pk for row in reference.context["submissions"]],
                )
                self.assertEqual(
                    indexed.context["gallery_total"], reference.context["gallery_total"]
                )
                self.assertEqual(
                    indexed.context["submissions_page"].number,
                    reference.context["submissions_page"].number,
                )
                self.assertEqual(indexed.content, reference.content)
                if any(
                    key not in {"course", "cohort", "project", "page", "repos"} for key in query
                ):
                    listed_any_facet |= bool(indexed.context["gallery_total"])
        self.assertTrue(listed_any_facet, "the facet selections must list some rows")

    def test_a_picked_cohort_lists_failed_rows_and_a_folder_keeps_its_own_facets(self) -> None:
        base = reverse("all_projects")
        cohort = self.client.get(base, {"course": "de-zoomcamp", "cohort": "2025"})
        wider = self.client.get(base, {"course": "de-zoomcamp"})
        self.assertIn(
            self.failed.pk, self._all_pks(base, {"course": "de-zoomcamp", "cohort": "2025"})
        )
        self.assertNotIn(self.failed.pk, self._all_pks(base, {"course": "de-zoomcamp"}))
        self.assertGreater(cohort.context["gallery_total"], 0)
        self.assertGreater(wider.context["gallery_total"], 0)
        # The folder carries gcp itself; the repository around it (aws) does not count.
        self.assertIn(
            self.folder.pk, self._all_pks(base, {"course": "de-zoomcamp", "cloud": "gcp"})
        )
        self.assertNotIn(
            self.folder.pk, self._all_pks(base, {"course": "de-zoomcamp", "cloud": "aws"})
        )
        # A clone URL names the same repository as its page URL.
        self.assertIn(
            self.clone.pk, self._all_pks(base, {"course": "de-zoomcamp", "orchestrator": "airflow"})
        )

    def _all_pks(self, base: str, query: dict[str, str]) -> list[int]:
        pks: list[int] = []
        page = 1
        while True:
            response = self.client.get(base, {**query, "page": str(page)})
            pks += [row.pk for row in response.context["submissions"]]
            if not response.context["submissions_page"].has_next():
                return pks
            page += 1

    def test_the_index_packs_its_rows_without_per_row_strings(self) -> None:
        index = _course_index("de-zoomcamp")
        assert index is not None
        table = index.table()
        pks, _cohorts, cohort_codes, _projects, project_codes, flags = table
        rows = ProjectSubmission.objects.filter(project__course__course__slug="de-zoomcamp").count()
        self.assertEqual(len(pks), rows)
        for column in (pks, cohort_codes, project_codes):
            self.assertIsInstance(column, array)
        self.assertIsInstance(flags, bytes)
        stored = pickle.dumps(index, pickle.HIGHEST_PROTOCOL)
        # No repository, folder or facet text per row: only codes and flags.
        self.assertNotIn(b"repo-1", stored)
        self.assertNotIn(b"course-notes", stored)
        self.assertNotIn(b"gcp", stored)
        # A few bytes per row once packed; the tuples it replaces took ~150.
        self.assertLess(len(stored), 2048 + 16 * rows, len(stored))
        self.assertEqual(pickle.loads(stored).table(), table)

    def test_facet_selection_uses_the_project_keys_separately_from_the_order(self) -> None:
        keys = _course_project_keys("de-zoomcamp")
        self.assertEqual(keys[self.clone.pk], "de-zoomcamp-2025/repo-1")
        self.assertEqual(keys[self.folder.pk], "learner/course-notes/capstone")
        gcp = _course_facet_matches("de-zoomcamp", {"cloud": "gcp"})
        aws = _course_facet_matches("de-zoomcamp", {"cloud": "aws"})
        self.assertIn(self.folder.pk, gcp)
        self.assertNotIn(self.folder.pk, aws)
        self.assertEqual(_course_facet_matches("de-zoomcamp", {"cloud": "azure"}), set())
        both = _course_facet_matches("de-zoomcamp", {"cloud": "gcp", "orchestrator": "airflow"})
        self.assertIn(self.clone.pk, both)
        self.assertLessEqual(both, gcp)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class GalleryMissRoundTripTests(PackedGalleryDatasetTestBase):
    """A filtered or paginated miss reads its shared values in one batch."""

    def _miss(self, url: str, query: dict[str, str]) -> tuple[Any, _CountingBackend]:
        counting = _PickledWriteBackend(shared_backend())
        with (
            mock.patch.object(page_cache, "_backend", lambda: counting),
            mock.patch("core.shared_public_cache._backend", lambda: counting),
        ):
            response = self.client.get(url, query)
        self.assertEqual(response.status_code, 200, query)
        self.assertEqual(response.wsgi_request.META.get(PAGE_CACHE_ENVIRON_KEY), "miss", query)
        return response, counting

    def test_new_selections_take_two_round_trips_when_the_worker_has_their_values(self) -> None:
        base = reverse("all_projects")
        for query in _COURSE_QUERIES[1:]:
            if "page" in query and "cohort" in query:
                continue  # these fixture cohorts have only one page
            with self.subTest(query=query):
                # Page one under another URL primes this specific selection.
                self.client.get(base, {**query, "page": "1"})
                _response, counting = self._miss(base, query)
                self.assertEqual(counting.calls, ["get_many", "set"])

    def test_a_course_miss_reads_only_its_packed_index_and_small_values(self) -> None:
        base = reverse("all_projects")
        self.client.get(base, {"course": "de-zoomcamp"})
        site_project_gallery._GALLERY_LOCAL_VALUES.clear()  # a second worker
        _response, counting = self._miss(base, {"course": "de-zoomcamp", "cohort": "2024"})
        index = _course_index("de-zoomcamp")
        index_bytes = len(pickle.dumps(index, pickle.HIGHEST_PROTOCOL))
        # The index plus the site's course names and the score map: never the
        # site's full option rows, nor the facets an unfaceted page ignores.
        self.assertLess(counting.read_bytes, index_bytes + 1024, counting.read_keys)
        self.assertEqual(
            len([key for key in counting.read_keys if ":project-gallery-course-index:" in key]), 1
        )
        for name in (
            ":project-gallery-facets:",
            ":project-gallery-course-keys:",
            ":project-gallery-course-matches:",
        ):
            self.assertFalse([key for key in counting.read_keys if name in key], name)

    def test_a_faceted_course_miss_reads_the_facets_in_the_same_batch(self) -> None:
        base = reverse("all_projects")
        self.client.get(base, {"course": "de-zoomcamp", "cloud": "aws", "page": "1"})
        site_project_gallery._GALLERY_LOCAL_VALUES.clear()  # a second worker
        response, counting = self._miss(base, {"course": "de-zoomcamp", "cloud": "aws"})
        self.assertGreater(response.context["gallery_total"], 0)
        self.assertNotIn("get", counting.calls, counting.calls)
        self.assertLessEqual(len(counting.calls), 2, counting.calls)
        self.assertEqual(
            len([key for key in counting.read_keys if ":project-gallery-course-matches:" in key]),
            1,
        )

    def test_paginated_misses_take_two_round_trips_with_a_warm_worker(self) -> None:
        base = reverse("all_projects")
        self.client.get(base)  # populate the worker-local site row index
        for query in ({"page": "2"}, {"repos": "available"}, {"repos": "available", "page": "2"}):
            with self.subTest(query=query):
                _response, counting = self._miss(base, query)
                self.assertEqual(counting.calls, ["get_many", "set"])

    def test_an_unknown_course_still_404s_and_a_cold_course_stays_within_budget(self) -> None:
        base = reverse("all_projects")
        self.assertEqual(self.client.get(base, {"course": "no-such-course"}).status_code, 404)
        # The worker fetches any missing values in one batch and writes its
        # newly built values alongside the HTML.
        self.client.get(base)
        for query in (
            {"course": "ml-zoomcamp", "page": "2"},
            {"course": "de-zoomcamp", "cloud": "gcp", "page": "2"},
        ):
            with self.subTest(query=query):
                _response, counting = self._miss(base, query)
                self.assertNotIn("get", counting.calls, counting.calls)
                self.assertLessEqual(len(counting.calls), 2, counting.calls)
                # Built once: the next selection under the course finds both.
                _response, warm = self._miss(base, {**query, "repos": "available"})
                self.assertNotIn("get", warm.calls, warm.calls)
                self.assertLessEqual(len(warm.calls), 2, warm.calls)

    def test_first_faceted_page_under_a_warm_course_uses_two_sql_statements(self) -> None:
        base = reverse("all_projects")
        self.client.get(base, {"course": "de-zoomcamp"})
        with CaptureQueriesContext(connection) as captured:
            response, counting = self._miss(base, {"course": "de-zoomcamp", "cloud": "gcp"})
        self.assertIn(self.folder.pk, [row.pk for row in response.context["submissions"]])
        self.assertEqual(len(_app_queries(captured)), 2, _app_queries(captured))
        self.assertEqual(counting.calls, ["get_many", "set_many_pickled"])

    def test_new_facet_combination_reuses_cached_matches_and_hydrates_in_one_query(self) -> None:
        base = reverse("all_projects")
        course = {"course": "de-zoomcamp"}
        self.client.get(base, {**course, "cloud": "gcp"})
        self.client.get(base, {**course, "orchestrator": "airflow"})
        site_project_gallery._GALLERY_LOCAL_VALUES.clear()
        with CaptureQueriesContext(connection) as captured:
            response, counting = self._miss(
                base, {**course, "cloud": "gcp", "orchestrator": "airflow"}
            )
        self.assertIn(self.clone.pk, [row.pk for row in response.context["submissions"]])
        self.assertNotIn(self.folder.pk, [row.pk for row in response.context["submissions"]])
        self.assertEqual(len(_app_queries(captured)), 1, _app_queries(captured))
        self.assertLessEqual(len(counting.calls), 2, counting.calls)

    def test_preview_values_are_rejected_after_a_course_generation_change(self) -> None:
        from courses.models import Course

        base = reverse("all_projects")
        self.client.get(base, {"course": "de-zoomcamp"})
        site_project_gallery._GALLERY_LOCAL_VALUES.clear()
        family = Course.objects.get(slug="de-zoomcamp")
        with self.captureOnCommitCallbacks(execute=True):
            family.title = "Renamed course"
            family.save(update_fields=["title"])
        response, counting = self._miss(base, {"course": "de-zoomcamp", "page": "2"})
        self.assertContains(response, "Renamed course")
        self.assertGreaterEqual(counting.calls.count("get_many"), 2, counting.calls)

    def test_another_anonymous_page_keeps_gallery_generation_hint_current(self) -> None:
        from courses.models import Course

        base = reverse("all_projects")
        self.client.get(base, {"course": "de-zoomcamp"})
        with self.captureOnCommitCallbacks(execute=True):
            family = Course.objects.get(slug="de-zoomcamp")
            family.title = "Renamed course"
            family.save(update_fields=["title"])
        self.assertEqual(self.client.get("/").status_code, 200)

        response, counting = self._miss(base, {"course": "de-zoomcamp", "page": "2"})
        self.assertContains(response, "Renamed course")
        self.assertEqual(counting.calls, ["get_many", "set_many_pickled"])

    def test_signed_in_readers_share_the_page_value_from_the_same_batch(self) -> None:
        member = get_user_model().objects.create_user(
            username="packed-gallery-member", email="packed-gallery-member@example.invalid"
        )
        self.client.force_login(member)
        base = reverse("all_projects")
        query = {"course": "de-zoomcamp", "cohort": "2025", "page": "2"}
        first = self.client.get(base, query)
        counting = _CountingBackend(shared_backend())
        with (
            mock.patch.object(page_cache, "_backend", lambda: counting),
            mock.patch("core.shared_public_cache._backend", lambda: counting),
        ):
            second = self.client.get(base, query)
        self.assertEqual(
            [row.pk for row in first.context["submissions"]],
            [row.pk for row in second.context["submissions"]],
        )
        self.assertNotIn("get", counting.calls, counting.calls)
        self.assertTrue([key for key in counting.read_keys if ":project-gallery-page:" in key])


class _PickledWriteBackend(_CountingBackend):
    """The counting backend with prod's one-``EVAL`` ``set_many_pickled`` write."""

    def set_many_pickled(self, items: dict[str, tuple[bytes, int]]) -> None:
        self.calls.append("set_many_pickled")
        self.pickled_keys = list(items)
        for key, (blob, ttl) in items.items():
            self.real.set(key, pickle.loads(blob), ttl)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class SiteWideGalleryMissTests(PackedGalleryDatasetTestBase):
    """Site-wide misses (no course) read one batch and never the path's manifest.

    Intake f1569b00 at 328d3e7c: ``?cloud=gcp`` after the bare page made six
    cache operations (``get_many`` x3, ``get``, ``set`` x2) -- the facet key
    list in the batch, the path manifest's values (with the ~10 KB unfaceted
    row list a faceted page ignores) in a second ``get_many``, then the key
    list read again and stored on its own -- and a cold course miss's one
    ``set_many`` was a Redis pipeline worth five or six operations.
    """

    _SITE_FACET_QUERIES = (
        {"cloud": "gcp"},
        {"practice": "docker", "page": "2"},
        {"cloud": "gcp", "page": "2"},
        {"cloud": "aws", "repos": "available"},
    )

    def _miss(self, query: dict[str, str], backend_class=_PickledWriteBackend):
        counting = backend_class(shared_backend())
        with (
            mock.patch.object(page_cache, "_backend", lambda: counting),
            mock.patch("core.shared_public_cache._backend", lambda: counting),
        ):
            response = self.client.get(reverse("all_projects"), query)
        self.assertEqual(response.status_code, 200, query)
        self.assertEqual(response.wsgi_request.META.get(PAGE_CACHE_ENVIRON_KEY), "miss", query)
        return response, counting

    def _uncached(self, query: dict[str, str]):
        with mock.patch.object(site_project_gallery, "_prefetch_gallery_selection"):
            return self.client.get(reverse("all_projects"), query)

    def test_site_facet_misses_skip_the_row_list_and_use_one_write(self) -> None:
        self.client.get(reverse("all_projects"))  # warms the bare page and its values
        for query in self._SITE_FACET_QUERIES:
            with self.subTest(query=query):
                response, counting = self._miss(query)
                # The first page may need a batch of cold values. Its HTML
                # and the derived facet selection share a single write.
                self.assertNotIn("get", counting.calls, counting.calls)
                self.assertNotIn("set", counting.calls[:-1], counting.calls)
                self.assertNotIn("set_many", counting.calls, counting.calls)
                self.assertLessEqual(len(counting.calls), 2, counting.calls)
                self.assertEqual(counting.calls[0], "get_many")
                for name in (":project-gallery-site-rows:", ":project-gallery-course-index:"):
                    self.assertFalse([key for key in counting.read_keys if name in key], name)
                self.assertGreater(response.context["gallery_total"], 0, query)
                # The same worker can serve the next page from the local key list.
                if "page" not in query:
                    _response, warm = self._miss({**query, "page": "1"})
                    self.assertEqual(warm.calls, ["get_many", "set"])

    def test_unfaceted_site_misses_read_the_row_list_but_no_facet_key_list(self) -> None:
        self.client.get(reverse("all_projects"))
        for query in ({"page": "2"}, {"repos": "available"}, {"repos": "available", "page": "3"}):
            with self.subTest(query=query):
                site_project_gallery._GALLERY_LOCAL_VALUES.clear()  # a second worker
                _response, counting = self._miss(query)
                # The selection rides the lookup even without worker-local rows.
                self.assertEqual(counting.calls, ["get_many", "set"])
                site_rows = [
                    key for key in counting.read_keys if ":project-gallery-site-rows:" in key
                ]
                self.assertEqual(len(site_rows), 1, counting.read_keys)
                self.assertFalse(
                    [key for key in counting.read_keys if ":project-gallery-pks:" in key]
                )

    def test_a_cold_site_wide_miss_writes_every_built_value_in_one_eval(self) -> None:
        # A course page seeds the generation tokens and the score map but not
        # the site's select options, row list or any facet set's key list.
        self.client.get(reverse("all_projects"), {"course": "de-zoomcamp"})
        for query in ({"cloud": "gcp"}, {"page": "2"}):
            with self.subTest(query=query):
                _response, counting = self._miss(query)
                # The final command stores the HTML and derived values together.
                self.assertEqual(counting.calls, ["get_many", "set_many_pickled"])
                self.assertTrue(any("project-gallery-" in key for key in counting.pickled_keys))
                self.assertTrue(any("/courses/projects" in key for key in counting.pickled_keys))

    def test_a_cold_course_miss_writes_its_values_in_one_eval_not_a_pipeline(self) -> None:
        # Django's set_many is MULTI/MSET/EXPIRE.../EXEC on Redis: prod counted
        # cache_n=8..9 for these misses at 328d3e7c.
        self.client.get(reverse("all_projects"))
        for query in (
            {"course": "ml-zoomcamp", "page": "2"},
            {"course": "de-zoomcamp", "cloud": "gcp", "page": "2"},
        ):
            with self.subTest(query=query):
                _response, counting = self._miss(query)
                # The final command stores the HTML and derived values together.
                self.assertEqual(counting.calls, ["get_many", "set_many_pickled"])
                # (A page past the selection's end renders privately: no page store.)
                self.assertNotIn("set_many", counting.calls, counting.calls)

    def test_site_wide_selections_render_what_the_unbatched_path_renders(self) -> None:
        queries: tuple[dict[str, str], ...] = (
            {},
            {"page": "2"},
            {"repos": "available"},
            *self._SITE_FACET_QUERIES,
            {"cloud": "gcp", "practice": "docker"},
            {"cloud": "azure"},
        )
        for cold in (True, False):
            for query in queries:
                with self.subTest(query=query, cold=cold):
                    if cold:
                        reset_page_cache_state()
                    batched = self.client.get(reverse("all_projects"), query)
                    reset_page_cache_state()
                    reference = self._uncached(query)
                    self.assertEqual(batched.status_code, 200)
                    self.assertEqual(reference.status_code, 200)
                    self.assertEqual(batched.content, reference.content, query)

    def test_values_built_before_the_render_are_stored_as_built(self) -> None:
        # Pickled when built: decorating or linking the page's rows afterwards
        # never leaks into the stored select options or key lists.
        self.client.get(reverse("all_projects"), {"cloud": "gcp"})
        reset_page_cache_state()
        first = self.client.get(reverse("all_projects"), {"cloud": "gcp"})
        second = self.client.get(reverse("all_projects"), {"cloud": "gcp", "page": "1"})
        self.assertEqual(
            [row.pk for row in first.context["submissions"]],
            [row.pk for row in second.context["submissions"]],
        )
