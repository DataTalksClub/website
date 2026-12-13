"""Uncached lesson renders: Redis round trips, statements and query handling (intake fa3ac061).

Measured on 10 Dec 2026 an anonymous lesson miss made 11 Redis calls: the
page's prefetch manifest was stamped with every family's generation, so any
bump anywhere discarded it, and it was rewritten once per value the page read.
The manifest now lists key templates (the generation is filled in per
request) and every write of a request goes out in one round trip when it ends.
Signed-in lessons rebuilt their shared parts every hour; they now live a day
and a lesson write or sync still refreshes them on the next request.  And
``?cohort=``, read nowhere since fed3a200, no longer bypasses the page cache.
"""

from __future__ import annotations

import functools
import re
from datetime import timedelta
from typing import Any, cast
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from content.tests.test_public_page_query_budgets import _drop_process_caches
from core import page_cache
from core.access_log_context import PAGE_CACHE_ENVIRON_KEY
from core.page_cache import (
    COURSES_FAMILY,
    EVENTS_FAMILY,
    KNOWLEDGE_BASE_FAMILY,
    PAGE_CACHE_TABLE,
    drop_stored_pages,
    invalidate_anonymous_page_cache,
    reset_page_cache_state,
)
from core.request_phases import SPC_HIT_KEY, SPC_MISS_KEY
from courses.models import SharedLesson
from courses.services.curriculum_import import _note_update
from courses.tests.test_shared_course_routes import SharedWorldTestCase, provenance

LESSON_VIEW = "courses.views.shared_course.shared_lesson_view"
MODULE_VIEW = "courses.views.course.course_view"

#: CSRF values and django.core.signing timestamps differ between two renders.
_TOKEN = re.compile(rb'value="[A-Za-z0-9]{32,}"|:[0-9A-Za-z]{6}:[A-Za-z0-9_-]{43}')

_COUNTED = frozenset(
    {"get", "get_many", "set", "add", "delete", "set_many", "delete_many", "set_many_pickled"}
)


class _CountingBackend:
    """Every call a request makes on the shared (anonymous_pages) backend."""

    def __init__(self, real: Any) -> None:
        self.real = real
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self.real, name)
        if name not in _COUNTED:
            return attribute

        def counted(*args: Any, **kwargs: Any) -> Any:
            self.calls.append(name)
            return attribute(*args, **kwargs)

        return counted


class _OneTripBackend(_CountingBackend):
    """The production backend's shape: a request's writes are one ``set_many_pickled``."""

    def set_many_pickled(self, items: dict[str, tuple[bytes, int]]) -> None:
        import pickle

        self.calls.append("set_many_pickled")
        for key, (blob, ttl) in items.items():
            self.real.set(key, pickle.loads(blob), ttl)


def _later(hours: int) -> Any:
    """The database cache's clock, ``hours`` ahead (entries expire by it)."""

    real_now = timezone.now
    return mock.patch(
        "django.core.cache.backends.db.tz_now", lambda: real_now() + timedelta(hours=hours)
    )


def _app_statements(captured: CaptureQueriesContext) -> list[str]:
    # Tests back the shared cache with a database table (production: Redis),
    # and the test transaction adds savepoints; neither is a page statement.
    return [
        query["sql"]
        for query in captured.captured_queries
        if PAGE_CACHE_TABLE not in query["sql"] and "SAVEPOINT" not in query["sql"]
    ]


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class AnonymousLessonRoundTripTests(SharedWorldTestCase):
    """AC1: a cold anonymous lesson makes at most 6 Redis calls, a warm one at most 3."""

    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _get(self, path: str, backend_class: type[_CountingBackend] = _OneTripBackend):
        counting = backend_class(page_cache._backend())
        with (
            mock.patch.object(page_cache, "_backend", lambda: counting),
            mock.patch("core.shared_public_cache._backend", lambda: counting),
        ):
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200, path)
        return response, counting.calls

    def _miss(self, path: str, backend_class: type[_CountingBackend] = _OneTripBackend):
        drop_stored_pages(LESSON_VIEW, [path])
        response, calls = self._get(path, backend_class)
        self.assertEqual(response.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "miss")
        return response, calls

    def test_cold_and_warm_misses_stay_within_their_round_trips(self) -> None:
        path = self.lesson_url()
        self._get(path)  # the page's first render ever: it learns its manifest
        # A lesson write bumps the courses family: the page and every value it
        # reads are stale, the manifest still names them.  The budgets below
        # measure the synchronous render path (intake 60469e10 serves the
        # stale copy to visitors while the worker re-renders), so the
        # post-bump read bypasses the stale serve.
        invalidate_anonymous_page_cache(family=COURSES_FAMILY)
        with page_cache.force_sync_render():
            cold, cold_calls = self._get(path)
        self.assertEqual(cold.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "miss")
        self.assertGreater(int(cold.wsgi_request.META[SPC_MISS_KEY]), 0)
        self.assertLessEqual(len(cold_calls), 6, cold_calls)
        # Every value built, and nothing else, in one write.
        self.assertEqual(cold_calls.count("set_many_pickled"), 1, cold_calls)
        warm, warm_calls = self._miss(path)
        self.assertEqual(int(warm.wsgi_request.META[SPC_MISS_KEY]), 0)
        self.assertGreater(int(warm.wsgi_request.META[SPC_HIT_KEY]), 0)
        # The page lookup (with the manifest), the values, the page store.
        self.assertLessEqual(len(warm_calls), 3, warm_calls)
        self.assertNotIn("set_many_pickled", warm_calls)

    def test_without_a_one_trip_writer_values_are_still_written_once_per_lifetime(self) -> None:
        # The database cache in tests and any other backend: grouped set_many.
        path = self.lesson_url()
        self._get(path, _CountingBackend)
        invalidate_anonymous_page_cache(family=COURSES_FAMILY)
        _, calls = self._miss(path, _CountingBackend)
        self.assertEqual(calls.count("set"), 1, calls)  # only the page store is a lone set
        self.assertLessEqual(calls.count("set_many"), 2, calls)

    def test_the_manifest_survives_a_bump_of_a_family_the_page_does_not_read(self) -> None:
        path = self.lesson_url()
        self._get(path)
        self._miss(path)
        invalidate_anonymous_page_cache(family=EVENTS_FAMILY)
        invalidate_anonymous_page_cache(family=KNOWLEDGE_BASE_FAMILY)
        response, calls = self._miss(path)
        # Every value came from the prefetch; nothing was read one by one or
        # rebuilt, and the manifest was not rewritten.
        self.assertEqual(int(response.wsgi_request.META[SPC_MISS_KEY]), 0)
        self.assertLessEqual(len(calls), 3, calls)
        self.assertNotIn("get", calls)
        self.assertNotIn("set_many_pickled", calls)

    def test_shared_values_refresh_on_a_bump_of_a_family_the_page_reads(self) -> None:
        from core.public_page_refresh import refresh_stale_pending

        path = self.lesson_url()
        self.assertContains(self._get(path)[0], "Introduction")
        with self.captureOnCommitCallbacks(execute=True):
            self.lesson.title = "Introduction, revised"
            self.lesson.save()
        # The orphaned entry is served stale while the worker re-renders it
        # (intake 60469e10); the worker's refresh restores the revised bytes.
        stale, _ = self._get(path)
        self.assertEqual(stale.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "stale")
        self.assertNotContains(stale, "Introduction, revised")
        self.assertEqual(refresh_stale_pending().refreshed, 1)
        response, _ = self._get(path)
        self.assertEqual(response.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "hit")
        self.assertContains(response, "Introduction, revised")

    def test_a_value_read_twice_in_one_request_is_built_once(self) -> None:
        # Built values are written when the request ends; a second read in the
        # same request is served a fresh copy of the pending value.
        from core.request_cache import bind_request_memo, reset_request_memo
        from core.shared_public_cache import shared_public_value

        builds: list[int] = []

        def build() -> dict[str, list[int]]:
            builds.append(1)
            return {"rows": [1, 2]}

        token = bind_request_memo("/courses/probe-twice")
        try:
            first = shared_public_value("probe-twice", build, parts=(1,))
            first["rows"].append(3)  # a caller mutating its copy
            second = shared_public_value("probe-twice", build, parts=(1,))
        finally:
            reset_request_memo(token)
        self.assertEqual(second, {"rows": [1, 2]})
        token = bind_request_memo("/courses/probe-twice")
        try:
            third = shared_public_value("probe-twice", build, parts=(1,))
        finally:
            reset_request_memo(token)
        self.assertEqual(third, {"rows": [1, 2]})
        self.assertEqual(len(builds), 1)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class LessonDefaultCacheRoundTripTests(SharedWorldTestCase):
    """The Redis calls of a lesson miss outside the page's own values (12 Dec 2026).

    Production anonymous lesson misses still carried 7 Redis calls after AC1:
    the rail's curriculum modules (every miss) and the cohort's projects (a
    cold build) were default-cache TTL entries, a round trip each, and the
    site announcement and masthead navigation were two more whenever a
    worker's 5 s local copies had lapsed.  The rail values now ride the
    page's prefetch, and the two chrome entries are read in one round trip.
    """

    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _miss_default_calls(self, path: str) -> list[str]:
        from django.core.cache import caches

        from core.ttl_cache import SharedTTLCache

        drop_stored_pages(LESSON_VIEW, [path])
        counting = _CountingBackend(caches["default"])
        with mock.patch.object(SharedTTLCache, "_backend", staticmethod(lambda: counting)):
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200, path)
        self.assertEqual(response.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "miss")
        return counting.calls

    def test_a_lesson_miss_reads_the_rail_from_the_page_prefetch(self) -> None:
        path = self.lesson_url()
        self._get_twice(path)
        # A courses write: every value is cold, the manifest still names them.
        invalidate_anonymous_page_cache(family=COURSES_FAMILY)
        self.assertEqual(self._miss_default_calls(path), [])
        self.assertEqual(self._miss_default_calls(path), [])

    def test_lapsed_chrome_copies_are_read_in_one_round_trip(self) -> None:
        from core import navigation, site_settings

        path = self.lesson_url()
        self._get_twice(path)
        site_settings._ANNOUNCEMENT_CACHE.clear()
        navigation._NAVIGATION_CACHE.clear()
        self.assertEqual(self._miss_default_calls(path), ["get_many"])

    def _get_twice(self, path: str) -> None:
        for _ in range(2):
            self.assertEqual(self.client.get(path).status_code, 200)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class ManifestTemplateTests(SimpleTestCase):
    """The manifest names templates and drops the ones nothing reads any more."""

    databases = {"default"}

    def setUp(self) -> None:
        super().setUp()
        reset_page_cache_state()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _request(self, path: str, *names: str) -> None:
        from core.request_cache import bind_request_memo, reset_request_memo
        from core.shared_public_cache import shared_public_value

        token = bind_request_memo(path)
        try:
            for name in names:
                shared_public_value(name, functools.partial(dict, name=name), parts=(1,))
        finally:
            reset_request_memo(token)

    def _manifest(self, path: str) -> list[str]:
        from core.shared_public_cache import _manifest_key

        manifest = page_cache._backend().get(_manifest_key(path))
        return list(manifest["keys"]) if isinstance(manifest, dict) else []

    def test_templates_carry_no_generation_and_stale_ones_are_dropped(self) -> None:
        from core.page_cache import cache_generation
        from core.shared_public_cache import _resolve

        path = "/courses/manifest-probe"
        self._request(path, "probe-a", "probe-b")
        listed = self._manifest(path)
        self.assertEqual(len(listed), 2)
        generation = cache_generation()
        assert generation is not None
        self.assertFalse(any(generation in template for template in listed))
        # probe-a's value is gone (evicted, or its builder changed in a
        # release) and the page now reads probe-c instead.
        key_a = _resolve(next(template for template in listed if ":probe-a:" in template))
        assert key_a is not None
        page_cache._backend().delete(key_a)
        self._request(path, "probe-b", "probe-c")
        listed = self._manifest(path)
        self.assertEqual(len(listed), 2, listed)
        self.assertFalse(any(":probe-a:" in template for template in listed))
        self.assertTrue(any(":probe-c:" in template for template in listed))


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class SignedInLessonStatementTests(SharedWorldTestCase):
    """AC3: shared parts built within 24 h keep a signed-in lesson at 4 statements."""

    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()
        self.member = get_user_model().objects.create_user(
            username="lesson-cost-member", email="lesson-cost-member@example.invalid"
        )
        self.client.force_login(self.member)

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _statements(self, path: str) -> list[str]:
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200, path)
        return _app_statements(captured)

    def test_shared_parts_built_hours_ago_still_serve_the_request(self) -> None:
        # The floor of a signed-in lesson: the session, the user, the reader's
        # enrollments and read marks.  No homework is open, so there is no
        # learner homework state to read.
        self.end_cohort()
        path = self.lesson_url()
        self._statements(path)
        # Two hours later: past the old one-hour lifetime, inside the new day.
        with _later(hours=2):
            statements = self._statements(path)
        self.assertLessEqual(len(statements), 4, statements)
        for sql in statements:
            for shared_table in ('FROM "courses_sharedlesson"', '"courses_cohortsharedmodule"'):
                self.assertNotIn(shared_table, sql)

    def test_an_open_homework_reads_only_the_readers_own_rows(self) -> None:
        # A running cohort's homework adds the learner's submission and draft
        # only: the questions are shared and the enrollment comes from the
        # shared learner value, not a statement.
        path = self.lesson_url()
        self._statements(path)
        statements = self._statements(path)
        tables = [re.findall(r'FROM "([a-z0-9_]+)"', sql)[0] for sql in statements]
        self.assertNotIn("courses_question", tables, statements)
        self.assertNotIn("courses_enrollment", tables, statements)
        self.assertNotIn("courses_submission", tables, statements)
        self.assertNotIn("cb_homework_steps_homeworkdraft", tables, statements)
        self.assertLessEqual(len(statements), 6, statements)

    def test_a_lesson_edit_is_visible_on_the_next_request(self) -> None:
        path = self.lesson_url()
        self._statements(path)
        with self.captureOnCommitCallbacks(execute=True):
            self.lesson.rendered_html = "<h2>Introduction</h2>\n<p>Edited body.</p>\n"
            self.lesson.save()
        self.assertContains(self.client.get(path), "Edited body.")

    def test_a_sync_that_retires_a_lesson_is_visible_on_the_next_request(self) -> None:
        sibling = SharedLesson.objects.create(
            module=self.module,
            position=1,
            slug="02-retired",
            title="Soon retired",
            content_markdown="# Soon retired\n",
            rendered_html="<h2>Soon retired</h2>\n",
            **provenance("55555555-5555-4555-8555-555555555555", "01-agentic-rag/02-retired.md"),
        )
        path = self.lesson_url()
        self.assertContains(self.client.get(path), "Soon retired")
        # The import retires lessons with a queryset update (no post_save).
        with self.captureOnCommitCallbacks(execute=True):
            _note_update(
                SharedLesson,
                SharedLesson.objects.filter(pk=sibling.pk).update(
                    published=False, retired_at=timezone.now()
                ),
            )
        self.assertNotContains(self.client.get(path), "Soon retired")


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class LessonBundleMetaTests(SharedWorldTestCase):
    """The lesson bundle carries its rendered meta, and the view reuses it.

    The lesson body (leading heading stripped, Notes removed, images
    optimized), the head description and the document title are pure functions
    of the stored rows: building them once in the shared ``_lesson_bundle``
    instead of re-parsing the HTML on every request.  The view also builds the
    course rail itself so the template tag reuses it instead of rebuilding the
    rail inside the outermost render.
    """

    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def test_bundle_precomputes_meta_matching_the_helpers(self) -> None:
        from courses.services.lesson_page_meta import (
            lesson_body_html,
            lesson_description,
            lesson_document_title,
        )
        from courses.views.shared_course import _lesson_bundle

        bundle = _lesson_bundle(self.course.slug, self.module.slug, self.lesson.slug)
        assert bundle is not None
        lesson, _siblings, body_html, description, document_title = bundle
        self.assertEqual(body_html, lesson_body_html(lesson.rendered_html, lesson.title))
        self.assertEqual(
            description,
            lesson_description(
                lesson.rendered_html,
                fallback=lesson.summary
                or (
                    f"{lesson.title}: a lesson of "
                    f"{lesson.module.display_title} in {lesson.module.curriculum.course.title}."
                ),
            ),
        )
        self.assertEqual(
            document_title,
            lesson_document_title(lesson, lesson.module, lesson.module.curriculum.course),
        )

    def test_lesson_view_passes_rail_and_precomputed_meta(self) -> None:
        from courses.views.shared_course import _lesson_bundle

        response = self.client.get(self.lesson_url())
        self.assertEqual(response.status_code, 200)
        self.assertIn("rail", response.context)
        self.assertIsNotNone(response.context["rail"])
        bundle = _lesson_bundle(self.course.slug, self.module.slug, self.lesson.slug)
        assert bundle is not None
        _lesson, _siblings, body_html, description, document_title = bundle
        # The view reuses the bundle's precomputed meta (the body is empty
        # here: the fixture's HTML is a lone heading matching the title).
        self.assertEqual(response.context["lesson_html"], body_html)
        self.assertEqual(response.context["lesson_description"], description)
        self.assertEqual(response.context["lesson_document_title"], document_title)
        # The curriculum's one module is the rail's current row.
        self.assertEqual(len(response.context["rail"].modules), 1)
        self.assertTrue(response.context["rail"].modules[0].is_current)

    def test_anchored_lesson_reads_enrollments_once(self) -> None:
        from courses.models import Question

        Question.objects.create(
            homework=self.homework,
            text="Anchored?",
            question_type="FF",
            lesson=self.lesson,
        )
        member = get_user_model().objects.create_user(username="anchored-reader")
        from courses.models import Enrollment

        Enrollment.objects.create(student=member, course=self.cohort_2026)
        self.client.force_login(member)
        path = self.lesson_url()
        self.client.get(path)  # warm the shared values
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200, path)
        statements = _app_statements(captured)
        enrollment_reads = sum("courses_enrollment" in sql for sql in statements)
        # The delivery context reads the reader's enrollments; the anchored
        # homework lookup reuses them (via viewer_enrollments' request memo)
        # instead of reading the table a third time.  The practice notice
        # shares the same memoized rows, so an anchored lesson costs at most
        # the context read plus the viewer memo's one fill.
        self.assertLessEqual(enrollment_reads, 2, statements)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class CohortQueryTests(SharedWorldTestCase):
    """AC4: ``?cohort=`` lesson and module URLs are served the bare page from the cache."""

    def setUp(self) -> None:
        super().setUp()
        reset_page_cache_state()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def test_cohort_query_urls_hit_the_bare_pages_entry(self) -> None:
        for path in (self.lesson_url(), self.module_url()):
            with self.subTest(path=path):
                bare = self.client.get(path)
                self.assertEqual(bare.status_code, 200)
                for query in (f"cohort={self.cohort_2026.identifier}", "cohort=nope&utm_source=x"):
                    response = self.client.get(f"{path}?{query}")
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "hit")
                    self.assertEqual(
                        _TOKEN.sub(b"", response.content), _TOKEN.sub(b"", bare.content)
                    )

    def test_rendering_with_the_cohort_query_gives_the_bare_bytes(self) -> None:
        # The query is read nowhere: with the cache off, the bytes match too.
        with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=False):
            for path in (self.lesson_url(), self.module_url()):
                with self.subTest(path=path):
                    bare = self.client.get(path).content
                    with_query = self.client.get(f"{path}?cohort={self.cohort_2026.identifier}")
                    self.assertEqual(_TOKEN.sub(b"", with_query.content), _TOKEN.sub(b"", bare))


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class AnonymousModulePageCacheTests(SharedWorldTestCase):
    """The dispatched module page is keyed, familied and aged as a module (intake 769f237b).

    ``/courses/<family>/<module>`` resolves to ``course_view`` but renders the
    shared module page (``cache_view_override``).  Keying it as the cohort
    page kept every family, the count rule and the one-hour TTL, so event and
    knowledge-base writes and every registration re-missed it within the TTL
    without a logged invalidation while lessons kept hitting.
    """

    MODULE_VIEW = "courses.views.shared_course.shared_module_view"
    COURSE_VIEW = "courses.views.course.course_view"

    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def test_module_page_is_stored_under_the_dispatched_view(self) -> None:
        from core.page_cache import lookup_key

        path = self.module_url()
        first = self.client.get(path)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "miss")
        key = lookup_key(first.wsgi_request)
        self.assertIsNotNone(key)
        assert key is not None
        self.assertIn(self.MODULE_VIEW, key)
        self.assertNotIn(self.COURSE_VIEW, key)
        second = self.client.get(path)
        self.assertEqual(second.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "hit")
        self.assertEqual(_TOKEN.sub(b"", second.content), _TOKEN.sub(b"", first.content))

    def test_module_page_survives_events_knowledge_base_and_counts(self) -> None:
        from core.page_cache import (
            EVENTS_FAMILY,
            KNOWLEDGE_BASE_FAMILY,
            mark_public_counts_changed,
        )

        path = self.module_url()
        self.assertEqual(self.client.get(path).status_code, 200)
        self.assertEqual(self.client.get(path).wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "hit")
        invalidate_anonymous_page_cache(family=EVENTS_FAMILY)
        invalidate_anonymous_page_cache(family=KNOWLEDGE_BASE_FAMILY)
        mark_public_counts_changed()
        response = self.client.get(path)
        self.assertEqual(response.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "hit")

    def test_module_page_is_count_free_and_release_stable(self) -> None:
        from core.page_cache import (
            COUNT_FREE_VIEWS,
            COURSE_CATALOGUE_FAMILY,
            COURSES_FAMILY,
            RELEASE_STABLE_PAGE_TTL_SECONDS,
            view_families,
            view_ttl,
        )

        self.assertIn(self.MODULE_VIEW, COUNT_FREE_VIEWS)
        self.assertEqual(view_families(self.MODULE_VIEW), (COURSE_CATALOGUE_FAMILY, COURSES_FAMILY))
        self.assertEqual(view_ttl(self.MODULE_VIEW), RELEASE_STABLE_PAGE_TTL_SECONDS)

    def test_module_page_bumped_by_a_courses_write(self) -> None:
        from core.public_page_refresh import refresh_stale_pending

        path = self.module_url()
        self.assertEqual(self.client.get(path).status_code, 200)
        self.assertEqual(self.client.get(path).wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "hit")
        with self.captureOnCommitCallbacks(execute=True):
            self.lesson.title = "Introduction, revised"
            self.lesson.save()
        # The orphaned module entry is served stale while the worker
        # re-renders it (intake 60469e10), not synchronously.
        stale = self.client.get(path)
        self.assertEqual(stale.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "stale")
        self.assertEqual(refresh_stale_pending().refreshed, 1)
        response = self.client.get(path)
        self.assertEqual(response.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "hit")
        self.assertContains(response, "Agentic RAG")

    def test_cohort_page_stays_count_sensitive(self) -> None:
        from core.page_cache import COUNT_FREE_VIEWS

        self.assertNotIn(self.COURSE_VIEW, COUNT_FREE_VIEWS)


class OneRoundTripWriterTests(SimpleTestCase):
    """``FailOpenRedisCache.set_many_pickled`` sends one ``EVAL`` and fails open."""

    def test_one_eval_with_each_entry_and_its_lifetime(self) -> None:
        import pickle

        from redis.exceptions import ConnectionError as RedisConnectionError

        from core.cache_backends import FailOpenRedisCache

        backend = FailOpenRedisCache("redis://127.0.0.1:1/0", {})
        client = mock.Mock()
        with mock.patch.object(cast(Any, backend)._cache, "get_client", return_value=client):
            backend.set_many_pickled(
                {"a": (pickle.dumps({"x": 1}), 3600), "b": (pickle.dumps([2]), 86400)}
            )
        client.eval.assert_called_once()
        args = client.eval.call_args.args
        self.assertEqual(args[1], 2)
        self.assertEqual(
            args[2:4], (backend.make_and_validate_key("a"), backend.make_and_validate_key("b"))
        )
        self.assertEqual(args[5], 3600)
        self.assertEqual(args[7], 86400)
        client.eval.side_effect = RedisConnectionError("down")
        with mock.patch.object(cast(Any, backend)._cache, "get_client", return_value=client):
            backend.set_many_pickled({"a": (pickle.dumps(1), 60)})  # no exception
