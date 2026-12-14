"""Signed-in pages reuse their public parts from the shared cache (intake fd400b73).

Signed-in requests bypass the anonymous page cache, so before this change
every one of them recomputed the public catalogue, article view and event Q&A
link.  These tests pin the three properties the intake asks for:

* the public values are built once per page-cache generation and then served
  from the shared backend, so a repeat signed-in request spends fewer queries;
* a committed write (the generation bump) and a new release orphan them;
* no shared entry ever holds per-user content: after two different members
  load each route, no stored value carries either member's address, name or
  CSRF token, and each member still sees only their own identity.
"""

from __future__ import annotations

import base64
import pickle
import re
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from content import catalogue
from content.tests.test_public_page_query_budgets import _drop_process_caches
from core.page_cache import (
    PAGE_CACHE_TABLE,
    invalidate_anonymous_page_cache,
    reset_page_cache_state,
)
from core.shared_public_cache import shared_public_key, shared_public_value
from courses.models.cohort import Cohort
from courses.tests.test_shared_course_routes import SharedWorldTestCase
from courses.views.url_utils import cohort_url
from events.queries import published_event_records

_CSRF_VALUES = re.compile(rb'(?:name="csrfmiddlewaretoken"|id="csrf-token") value="([^"]+)"')


def _stored_shared_values() -> list[bytes]:
    """Every shared-public entry in the cache table, as pickled bytes."""

    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT value FROM {PAGE_CACHE_TABLE} WHERE cache_key LIKE %s",
            ["%anon-page:shared:%"],
        )
        rows = cursor.fetchall()
    return [base64.b64decode(value) for (value,) in rows]


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class SharedPublicValueTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        reset_page_cache_state()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def test_builds_once_per_generation(self) -> None:
        calls: list[int] = []

        def build() -> tuple[str, ...]:
            calls.append(1)
            return ("public",)

        self.assertEqual(shared_public_value("probe", build, parts=(1,)), ("public",))
        self.assertEqual(shared_public_value("probe", build, parts=(1,)), ("public",))
        self.assertEqual(len(calls), 1)
        # Different public identifiers and buckets are different entries.
        shared_public_value("probe", build, parts=(2,))
        shared_public_value("probe", build, parts=(1,), bucket="tomorrow")
        self.assertEqual(len(calls), 3)
        invalidate_anonymous_page_cache()
        shared_public_value("probe", build, parts=(1,))
        self.assertEqual(len(calls), 4)

    def test_own_generation_value_ignores_the_global_and_other_family_bumps(self) -> None:
        # Intake d981bebb: the gallery's course index survives an article sync
        # (global bump) and an events write, and only its own families orphan it.
        calls: list[int] = []

        def build() -> int:
            calls.append(1)
            return 7

        own = ("courses",)
        shared_public_value("probe-own", build, own_generation=own)
        invalidate_anonymous_page_cache()
        invalidate_anonymous_page_cache(family="events")
        with override_settings(SOURCE_SHA="c" * 40):
            self.assertEqual(shared_public_value("probe-own", build, own_generation=own), 7)
        self.assertEqual(len(calls), 1)
        invalidate_anonymous_page_cache(family="courses")
        shared_public_value("probe-own", build, own_generation=own)
        self.assertEqual(len(calls), 2)

    def test_a_release_that_keeps_the_value_shape_keeps_the_value(self) -> None:
        # Intake 949f18e6: the release is not part of the key any more.
        calls: list[int] = []

        def build() -> int:
            calls.append(1)
            return 5

        with override_settings(SOURCE_SHA="a" * 40):
            key_a = shared_public_key("probe", builder=build)
            shared_public_value("probe", build)
        with override_settings(SOURCE_SHA="b" * 40):
            key_b = shared_public_key("probe", builder=build)
            self.assertEqual(shared_public_value("probe", build), 5)
        self.assertEqual(key_a, key_b)
        self.assertEqual(len(calls), 1)

    def test_a_release_that_changes_the_value_shape_misses(self) -> None:
        calls: list[int] = []

        def build() -> int:
            calls.append(1)
            return 5

        shared_public_value("probe", build)
        # A new migration (model fields) or a changed builder source file.
        with mock.patch(
            "core.shared_public_cache.migration_fingerprint", return_value="new-migrations"
        ):
            shared_public_value("probe", build)
        with mock.patch("core.shared_public_cache.source_digest", return_value="new-source"):
            shared_public_value("probe", build)
        with mock.patch("core.shared_public_cache.SHARED_PUBLIC_CACHE_VERSION", 99):
            shared_public_value("probe", build)
        self.assertEqual(len(calls), 4)

    def test_value_scope_names_the_builder_source_file(self) -> None:
        from core.shared_public_cache import builder_fingerprint, value_scope

        def build() -> int:
            return 1

        self.assertTrue(builder_fingerprint(build))
        self.assertEqual(builder_fingerprint(build), builder_fingerprint(lambda: 2))
        self.assertNotEqual(builder_fingerprint(build), builder_fingerprint(dict.fromkeys))
        self.assertTrue(value_scope(build).startswith(value_scope(None)[:-1]))

    def test_a_value_that_does_not_unpickle_is_a_miss_and_is_replaced(self) -> None:
        from core.page_cache import _backend

        def build() -> int:
            return 9

        key = shared_public_key("probe", builder=build)
        assert key is not None
        backend = _backend()
        backend.set(key, "placeholder")
        with connection.cursor() as cursor:
            cursor.execute(
                f"UPDATE {PAGE_CACHE_TABLE} SET value = %s WHERE cache_key LIKE %s",
                [base64.b64encode(b"\x80\x05not-a-pickle").decode(), f"%{key}"],
            )
        with self.assertRaises((pickle.UnpicklingError, EOFError, ValueError)):
            backend.get(key)
        with self.assertLogs("core.shared_public_cache", level="WARNING"):
            self.assertEqual(shared_public_value("probe", build), 9)
        self.assertEqual(backend.get(key), 9)

    def test_disabled_cache_always_builds(self) -> None:
        calls: list[int] = []
        with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=False):
            shared_public_value("probe", lambda: calls.append(1))
            shared_public_value("probe", lambda: calls.append(1))
        self.assertEqual(len(calls), 2)

    def test_backend_failure_fails_open(self) -> None:
        broken = mock.Mock()
        broken.get.side_effect = RuntimeError("down")
        with (
            mock.patch("core.shared_public_cache._backend", return_value=broken),
            self.assertLogs("core.shared_public_cache", level="WARNING"),
        ):
            self.assertEqual(shared_public_value("probe", lambda: 7), 7)

    def test_falsy_values_are_cached_too(self) -> None:
        calls: list[int] = []

        def build() -> None:
            calls.append(1)

        shared_public_value("probe-none", build)
        shared_public_value("probe-none", build)
        self.assertEqual(len(calls), 1)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class SignedInPublicPartIsolationTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()
        model = get_user_model()
        self.alice = model.objects.create_user(
            username="shared-cache-alice",
            email="shared-cache-alice@example.invalid",
            first_name="Alicesharedname",
        )
        self.bob = model.objects.create_user(
            username="shared-cache-bob",
            email="shared-cache-bob@example.invalid",
            first_name="Bobsharedname",
        )

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _signed_in_paths(self) -> list[str]:
        paths = ["/"]
        articles = catalogue.articles()
        if articles:
            paths.append(articles[0]["public_path"])
        events = published_event_records()
        if events:
            paths.append(events[0]["public_path"])
        cohort = Cohort.objects.filter(course__visible=True).order_by("pk").first()
        if cohort is not None:
            paths.append(cohort_url(cohort))
        return paths

    def _get(self, user, path: str):
        self.client.force_login(user)
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200, path)
        return response

    def test_shared_entries_hold_no_per_user_content(self) -> None:
        secrets: list[bytes] = []
        for user in (self.alice, self.bob):
            secrets.extend(value.encode() for value in (user.email, user.username, user.first_name))
            for path in self._signed_in_paths():
                secrets.extend(_CSRF_VALUES.findall(self._get(user, path).content))
        stored = _stored_shared_values()
        self.assertTrue(stored, "signed-in pages stored no shared public value")
        for value in stored:
            for secret in secrets:
                self.assertNotIn(secret, value)
            # A stored value is public data, never a user or request object.
            self.assertNotIn(b"AnonymousUser", value)
            self.assertNotIn(b"WSGIRequest", value)
            pickle.loads(value)

    def test_each_member_sees_only_their_own_identity(self) -> None:
        for path in self._signed_in_paths():
            with self.subTest(path=path):
                self._get(self.alice, path)
                body = self._get(self.bob, path).content
                self.assertIn(self.bob.email.encode(), body)
                self.assertNotIn(self.alice.email.encode(), body)
                self.assertNotIn(self.alice.first_name.encode(), body)

    def _warm_query_count(self, path: str) -> int:
        self.client.force_login(self.alice)
        self.client.get(path)
        with CaptureQueriesContext(connection) as warm:
            self.client.get(path)
        # Production keeps the shared cache in Redis; only the test settings
        # back it with a database table, so its reads are not page queries.
        return sum(1 for query in warm if PAGE_CACHE_TABLE not in query["sql"])

    # The per-member home cache (68aa34d5) serves a warm signed-in ``/`` with
    # no page queries in either case; it is a separate layer with its own
    # tests (core.tests.test_member_home), so it is off while this measures
    # what the shared public cache saves.
    @override_settings(MEMBER_HOME_CONTEXT_TTL=0)
    def test_warm_signed_in_request_spends_fewer_queries_with_the_shared_cache(self) -> None:
        for path in self._signed_in_paths():
            with self.subTest(path=path):
                with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=False):
                    without = self._warm_query_count(path)
                with_shared = self._warm_query_count(path)
                print(f"QUERIES {path} without={without} with={with_shared}")
                self.assertLess(with_shared, without, path)

    def test_signed_in_body_is_unchanged_by_the_shared_cache(self) -> None:
        token = re.compile(rb'value="[A-Za-z0-9]{32,}"')
        for path in self._signed_in_paths():
            with self.subTest(path=path):
                with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=False):
                    plain = self._get(self.alice, path).content
                self._get(self.alice, path)
                cached = self._get(self.alice, path).content
                self.assertEqual(token.sub(b"", cached), token.sub(b"", plain), path)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class CohortAndModuleRouteTests(SharedWorldTestCase):
    """``/courses/<family>/<segment>`` asks "is it a module?" from the shared cache."""

    def setUp(self) -> None:
        super().setUp()
        reset_page_cache_state()
        model = get_user_model()
        self.alice = model.objects.create_user(
            username="cohort-cache-alice", email="cohort-cache-alice@example.invalid"
        )
        self.bob = model.objects.create_user(
            username="cohort-cache-bob", email="cohort-cache-bob@example.invalid"
        )

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _app_queries(self, path: str) -> int:
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200, path)
        return sum(1 for query in captured if PAGE_CACHE_TABLE not in query["sql"])

    def test_warm_signed_in_cohort_page_spends_fewer_queries(self) -> None:
        from content.tests.test_public_page_query_budgets import _drop_process_caches

        path = "/courses/llm-zoomcamp/2026"
        self.client.force_login(self.alice)
        _drop_process_caches()
        reset_page_cache_state()
        cold = self._app_queries(path)
        warm = self._app_queries(path)
        print(f"QUERIES {path} cold={cold} warm={warm}")
        self.assertLess(warm, cold)
        self.assertLessEqual(warm, 2)

    def test_cohort_and_module_pages_render_unchanged_and_per_member(self) -> None:
        token = re.compile(rb'value="[A-Za-z0-9]{32,}"')
        for path, marker in (
            ("/courses/llm-zoomcamp/2026", b"LLM Zoomcamp"),
            ("/courses/llm-zoomcamp/01-agentic-rag", b"Agentic RAG"),
        ):
            with self.subTest(path=path):
                self.client.force_login(self.alice)
                with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=False):
                    plain = self.client.get(path).content
                self.client.get(path)
                cached = self.client.get(path).content
                self.assertIn(marker, cached)
                self.assertEqual(token.sub(b"", cached), token.sub(b"", plain), path)
                self.client.force_login(self.bob)
                body = self.client.get(path).content
                self.assertIn(self.bob.email.encode(), body)
                self.assertNotIn(self.alice.email.encode(), body)
        for value in _stored_shared_values():
            self.assertNotIn(self.alice.email.encode(), value)
            self.assertNotIn(self.bob.email.encode(), value)

    def test_unknown_segment_still_404s(self) -> None:
        self.client.force_login(self.alice)
        self.assertEqual(self.client.get("/courses/llm-zoomcamp/no-such-thing").status_code, 404)
        self.assertEqual(self.client.get("/courses/llm-zoomcamp/no-such-thing").status_code, 404)
