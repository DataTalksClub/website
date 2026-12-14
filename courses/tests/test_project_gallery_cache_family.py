"""Project enrichment and facet writes no longer empty the course pages (intake 5dc7f3e2).

On 10 Dec 2026 an enrichment import through the management API wrote
``courses.projectrepoenrichment`` and ``courses.projectrepofacet`` rows that
fell through to the courses family: 3,696 bumps in 77 minutes, each orphaning
home, course, cohort, module, lesson, homework, leaderboard and gallery
pages, the shared values on that family and the member home.  The two models
now form the opt-in project-gallery family, read only by the gallery and the
course landing's showcase; an import call bumps it once and its token turns
over at most once a minute.
"""

from __future__ import annotations

import logging
import re
from contextlib import contextmanager
from datetime import timedelta
from typing import Any
from unittest import mock

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.cache import caches
from django.db import connection
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse
from django.utils import timezone

from content.tests.test_public_page_query_budgets import _drop_process_caches
from core import page_cache, shared_public_cache
from core.page_cache import (
    ALL_FAMILIES,
    COURSES_FAMILY,
    FAMILIES,
    FAMILY_MIN_RERENDER_SECONDS,
    PROJECT_GALLERY_FAMILY,
    _backend,
    _family_key,
    _handle_model_write,
    _new_token,
    _write_family,
    _write_kind,
    invalidate_anonymous_page_cache,
    reset_page_cache_state,
    view_families,
)
from courses.models import (
    Cohort,
    Homework,
    HomeworkState,
    ProjectRepoEnrichment,
    ProjectRepoFacet,
)
from courses.tests.test_site_project_gallery_query_budget import GalleryDatasetTestBase
from test_support.cache_clearing import clear_all_read_caches

GALLERY_TABLES = {
    ProjectRepoEnrichment._meta.db_table,
    ProjectRepoFacet._meta.db_table,
}
WINDOW = FAMILY_MIN_RERENDER_SECONDS[PROJECT_GALLERY_FAMILY]


def _tables(statements: list[dict[str, Any]]) -> set[str]:
    tables: set[str] = set()
    for query in statements:
        tables.update(re.findall(r'(?:FROM|JOIN)\s+"([a-z0-9_]+)"', query["sql"]))
    return tables


def _family_by_table() -> dict[str, str]:
    found: dict[str, str] = {}
    for model in apps.get_models(include_auto_created=True):
        family = _write_family(model)
        if family is not None and _write_kind(model) != "private":
            found[model._meta.db_table] = family
    return found


def _cold() -> None:
    _drop_process_caches()
    clear_all_read_caches()
    caches["default"].clear()
    reset_page_cache_state()


@contextmanager
def _clock_at(moment: float):
    with mock.patch.object(page_cache, "_clock", return_value=moment):
        yield


def _invalidations(records: list[logging.LogRecord], family: str) -> int:
    return sum(
        1
        for record in records
        if "anonymous_page_cache_invalidated" in record.getMessage()
        and f"family={family}" in record.getMessage()
    )


class _CoursePages(GalleryDatasetTestBase):
    """The gallery dataset plus a homework, and one path per page that must stay warm."""

    cohort: Cohort

    @classmethod
    def setUpTestData(cls) -> None:
        super().setUpTestData()
        cls.cohort = Cohort.objects.get(slug="de-zoomcamp-2025")
        Homework.objects.create(
            course=cls.cohort,
            title="Homework 1",
            description="Homework",
            due_date=timezone.now() + timedelta(days=3),
            state=HomeworkState.OPEN.value,
            slug="hw1",
        )

    def setUp(self) -> None:
        super().setUp()
        _cold()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def kept_pages(self) -> dict[str, str]:
        """Pages that read no enrichment or facet row (they must survive an import)."""

        family, identifier = self.cohort.course.slug, self.cohort.identifier
        return {
            "core.views.home": "/",
            "courses.views.course_list.course_list": "/courses",
            "courses.views.course.course_view": f"/courses/{family}/{identifier}",
            "courses.views.homework.homework_view": (
                f"/courses/{family}/{identifier}/homework/hw1"
            ),
            "courses.views.course_leaderboard.leaderboard_view": (
                f"/courses/{family}/{identifier}/leaderboard"
            ),
        }

    def gallery_pages(self) -> dict[str, str]:
        """The pages that read them: the gallery and the course landing's showcase."""

        return {
            "courses.views.site_project_gallery.site_project_gallery_view": reverse("all_projects"),
            "courses.views.course.course_family_view": f"/courses/{self.cohort.course.slug}",
        }

    def check_views(self, pages: dict[str, str]) -> None:
        for view_path, path in pages.items():
            match = resolve(path)
            self.assertEqual(f"{match.func.__module__}.{match.func.__name__}", view_path, path)

    def get(self, path: str) -> Any:
        return Client().get(path)

    def store(self, *paths: str) -> None:
        for path in paths:
            self.assertEqual(self.get(path).status_code, 200, path)
            self.assertEqual(self.get(path).headers.get("X-Page-Cache"), "HIT", path)

    def is_hit(self, path: str) -> bool:
        return bool(self.get(path).headers.get("X-Page-Cache") == "HIT")

    def commit_write(self, label: str) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            _handle_model_write(sender=apps.get_model(label))

    def age_gallery_token(self, seconds: float = 2 * WINDOW) -> None:
        """Make the stored gallery token ``seconds`` old, as on a site that has run a while."""

        _backend().set(
            _family_key(PROJECT_GALLERY_FAMILY),
            _new_token(page_cache._clock() - seconds),
            3600,
        )


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class GalleryFamilyScopeTests(_CoursePages):
    def test_the_two_models_form_the_opt_in_gallery_family(self) -> None:
        for label in ("courses.projectrepoenrichment", "courses.projectrepofacet"):
            self.assertEqual(_write_family(apps.get_model(label)), PROJECT_GALLERY_FAMILY)
        self.assertNotIn(PROJECT_GALLERY_FAMILY, FAMILIES)
        self.assertIn(PROJECT_GALLERY_FAMILY, ALL_FAMILIES)
        # An unreviewed view keys on the default families only.
        self.assertNotIn(PROJECT_GALLERY_FAMILY, view_families("some.unreviewed.view"))

    def test_a_view_reads_the_gallery_tables_only_if_it_opted_in(self) -> None:
        """The cold-render guard: a page reading either table must list the family."""

        family_by_table = _family_by_table()
        self.assertEqual(
            {family_by_table[table] for table in GALLERY_TABLES}, {PROJECT_GALLERY_FAMILY}
        )
        kept, gallery = self.kept_pages(), self.gallery_pages()
        self.check_views(kept)
        self.check_views(gallery)
        for view_path, path in {**kept, **gallery}.items():
            with self.subTest(view=view_path):
                _cold()
                with CaptureQueriesContext(connection) as captured:
                    response = self.get(path)
                self.assertEqual(response.status_code, 200, path)
                tables = _tables(captured.captured_queries)
                read = {family_by_table[table] for table in tables if table in family_by_table}
                self.assertLessEqual(read, set(view_families(view_path)), tables)
                if view_path in gallery:
                    # The guard is live: these pages do read the tables.
                    self.assertTrue(tables & GALLERY_TABLES, view_path)
                else:
                    self.assertNotIn(PROJECT_GALLERY_FAMILY, view_families(view_path))

    def test_an_enrichment_or_facet_write_leaves_course_pages_and_refreshes_the_gallery(
        self,
    ) -> None:
        kept, gallery = self.kept_pages(), self.gallery_pages()
        for label in ("courses.projectrepoenrichment", "courses.projectrepofacet"):
            with self.subTest(write=label):
                _cold()
                self.age_gallery_token()
                self.store(*kept.values(), *gallery.values())
                with self.assertLogs("core.page_cache", logging.INFO) as logs:
                    self.commit_write(label)
                self.assertEqual(_invalidations(logs.records, COURSES_FAMILY), 0)
                self.assertEqual(_invalidations(logs.records, PROJECT_GALLERY_FAMILY), 1)
                for path in kept.values():
                    self.assertTrue(self.is_hit(path), path)
                for path in gallery.values():
                    self.assertFalse(self.is_hit(path), path)

    def test_a_course_write_still_refreshes_the_course_pages(self) -> None:
        kept = self.kept_pages()
        self.store(*kept.values())
        self.commit_write("courses.homework")
        for path in kept.values():
            self.assertFalse(self.is_hit(path), path)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class GalleryFamilySharedValueTests(_CoursePages):
    def _value(self, builder: Any, **kwargs: Any) -> Any:
        return shared_public_cache.shared_public_value("gallery-family-test", builder, **kwargs)

    def test_course_values_and_the_member_home_survive_a_gallery_bump(self) -> None:
        from courses.services.member_home_cache import cached_member_home_context

        builds: mock.Mock = mock.Mock()
        builds.side_effect = lambda: builds.call_count
        member = get_user_model().objects.create_user(
            username="gallery-member", email="gallery-member@example.invalid"
        )
        homes: mock.Mock = mock.Mock()
        homes.side_effect = lambda: {"n": homes.call_count}
        families = shared_public_cache.COURSE_FAMILIES
        self.age_gallery_token()
        self.assertEqual(self._value(builds, families=families), 1)
        self.assertEqual(self._value(builds), 2)  # unscoped: the default families
        self.assertEqual(cached_member_home_context(member, homes), {"n": 1})

        invalidate_anonymous_page_cache(family=PROJECT_GALLERY_FAMILY)

        self.assertEqual(self._value(builds, families=families), 1)
        self.assertEqual(self._value(builds), 2)
        self.assertEqual(cached_member_home_context(member, homes), {"n": 1})
        self.assertEqual(builds.call_count, 2)

    def test_gallery_values_and_the_landing_showcase_refresh_on_a_gallery_bump(self) -> None:
        from courses.views import site_project_gallery
        from courses.views.course_page_context import _family_public_key

        builds: mock.Mock = mock.Mock()
        builds.side_effect = lambda: builds.call_count
        self.age_gallery_token()
        family_slug = self.cohort.course.slug
        today = timezone.localdate()
        landing_key = _family_public_key(family_slug, today, f"/courses/{family_slug}")
        self.assertIsNotNone(landing_key)
        self.assertEqual(self._value(builds, families=ALL_FAMILIES), 1)
        invalidate_anonymous_page_cache(family=PROJECT_GALLERY_FAMILY)
        self.assertEqual(self._value(builds, families=ALL_FAMILIES), 2)
        self.assertEqual(
            shared_public_cache.value_families(site_project_gallery.optional_all_projects_url),
            ALL_FAMILIES,
        )
        self.assertNotEqual(
            _family_public_key(family_slug, today, f"/courses/{family_slug}"), landing_key
        )

    @override_settings(SHARED_PUBLIC_FAMILY_AUDIT=True)
    def test_signed_in_gallery_and_landing_values_declare_what_they_read(self) -> None:
        member = get_user_model().objects.create_user(
            username="gallery-audit", email="gallery-audit@example.invalid"
        )
        self.client.force_login(member)
        for path in (*self.gallery_pages().values(), *self.kept_pages().values()):
            with self.subTest(path=path):
                _cold()
                self.assertEqual(self.client.get(path).status_code, 200, path)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class GalleryFamilyThrottleTests(_CoursePages):
    """At most one turnover a minute, and no write is lost."""

    def test_writes_inside_the_window_wait_and_the_first_lookup_after_it_applies_them(
        self,
    ) -> None:
        from core.public_page_refresh import refresh_stale_pending

        gallery = self.gallery_pages()[
            "courses.views.site_project_gallery.site_project_gallery_view"
        ]
        start = page_cache._clock()
        self.age_gallery_token()
        with _clock_at(start):
            self.store(gallery)
            with self.assertLogs("core.page_cache", logging.INFO) as first:
                self.commit_write("courses.projectrepofacet")
            self.assertEqual(_invalidations(first.records, PROJECT_GALLERY_FAMILY), 1)
            # Rendered again once, after the turnover: the next request is
            # served stale while the worker re-renders it (intake 60469e10).
            stale = self.get(gallery)
            self.assertEqual(stale.headers.get("X-Page-Cache"), "STALE")
            self.assertEqual(refresh_stale_pending().refreshed, 1)
            self.assertTrue(self.is_hit(gallery))
        # Three more import calls within the minute: no turnover, no log line.
        for offset in (5, 20, 40):
            with _clock_at(start + offset):
                with self.assertNoLogs("core.page_cache", logging.INFO):
                    self.commit_write("courses.projectrepoenrichment")
                self.assertTrue(self.is_hit(gallery))
        # A minute after the turnover the pending writes apply, once.
        with _clock_at(start + WINDOW + 1):
            with self.assertLogs("core.page_cache", logging.INFO) as later:
                self.assertFalse(self.is_hit(gallery))
                self.assertEqual(refresh_stale_pending().refreshed, 1)
                self.assertTrue(self.is_hit(gallery))
                self.assertTrue(self.is_hit(gallery))
            self.assertEqual(_invalidations(later.records, PROJECT_GALLERY_FAMILY), 1)
        # Nothing pending: the next minute serves the stored page.
        with _clock_at(start + 3 * WINDOW):
            self.assertTrue(self.is_hit(gallery))

    def test_a_token_records_when_it_was_made(self) -> None:
        self.assertEqual(page_cache._token_born(_new_token(1796874794.859)), 1796874794.859)
        self.assertIsNone(page_cache._token_born("0123abcd"))  # a token from before dating

    def test_a_quiet_family_turns_over_at_once(self) -> None:
        gallery = self.gallery_pages()[
            "courses.views.site_project_gallery.site_project_gallery_view"
        ]
        self.age_gallery_token(seconds=WINDOW + 5)
        self.store(gallery)
        self.commit_write("courses.projectrepoenrichment")
        self.assertFalse(self.is_hit(gallery))
