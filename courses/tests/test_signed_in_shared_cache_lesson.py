"""Signed-in lesson and module pages read their public parts from the shared cache (fd400b73).

The lesson bundle (lesson, module, curriculum, course and sibling lessons),
the course rail's module list, the cohort placements, the visible cohorts and
the cohort's projects are the same for every reader, so signed-in requests
read them from ``core.shared_public_cache``; the reader's read state,
enrollment, remembered cohort and homework state stay per request.  These
tests pin fewer warm queries, byte-identical bodies, freshness after a
content write, and that no shared entry ever holds per-user content.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.sessions.middleware import SessionMiddleware
from django.db import connection, router
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from content.tests.test_public_page_query_budgets import _drop_process_caches
from core import db_router, page_cache
from core.db_router import PrimaryReplicaRouter, _is_write_sql
from core.page_cache import PAGE_CACHE_TABLE, reset_page_cache_state
from core.tests.test_shared_public_cache import _CSRF_VALUES, _stored_shared_values
from courses.models import Enrollment, SharedLesson, SharedLessonReadState
from courses.tests.test_shared_course_routes import SharedWorldTestCase, provenance

# CSRF values, plus the timestamp and signature of any django.core.signing
# token: two renders a second apart sign the same payload differently.
_TOKEN = re.compile(rb'value="[A-Za-z0-9]{32,}"|:[0-9A-Za-z]{6}:[A-Za-z0-9_-]{43}')


@contextmanager
def primary_statements() -> Iterator[list[str]]:
    """Record every app statement production would send to the primary.

    Production routes a safe request's reads to the standby until it writes
    (``core.db_router``).  The test database has no standby and a TestCase is
    always inside a transaction, so this replays the production decision: the
    request may read the replica, a statement routed by ``db_for_write`` or by
    a ``db_for_read`` after a write goes to the primary, and so does a
    statement that reached the connection with no routing decision at all
    (an explicit ``using("default")`` or a raw cursor).  Everything still runs
    on the one test database.
    """

    primary: list[str] = []
    state: dict[str, Any] = {"decision": None, "wrote": False}

    class ProbeRouter(PrimaryReplicaRouter):
        def db_for_read(self, model: type[Any], **hints: Any) -> str:
            state["decision"] = "default" if state["wrote"] else "replica"
            return "default"

        def db_for_write(self, model: type[Any], **hints: Any) -> str:
            state["decision"] = "default"
            return "default"

    def record(execute, sql, params, many, context):
        if PAGE_CACHE_TABLE not in sql:
            if _is_write_sql(sql):
                state["wrote"] = True
            if state["decision"] != "replica" or _is_write_sql(sql):
                primary.append(sql)
        state["decision"] = None
        return execute(sql, params, many, context)

    token = db_router._use_replica.set(True)
    try:
        with (
            mock.patch.dict(router.__dict__, {"routers": [ProbeRouter()]}),
            connection.execute_wrapper(record),
        ):
            yield primary
    finally:
        db_router._use_replica.reset(token)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class SignedInLessonSharedCacheTests(SharedWorldTestCase):
    def setUp(self) -> None:
        super().setUp()
        reset_page_cache_state()
        self.lesson_2 = SharedLesson.objects.create(
            module=self.module,
            position=1,
            slug="02-search",
            title="Search",
            content_markdown="# Search\n",
            rendered_html="<h2>Search</h2>\n",
            **provenance("44444444-4444-4444-8444-444444444444", "01-agentic-rag/02-search.md"),
        )
        users = get_user_model()
        self.alice = users.objects.create_user(
            username="lesson-cache-alice",
            email="lesson-cache-alice@example.invalid",
            first_name="Alicelessonname",
        )
        self.bob = users.objects.create_user(
            username="lesson-cache-bob",
            email="lesson-cache-bob@example.invalid",
            first_name="Boblessonname",
        )
        # Alice is enrolled and has read lesson 1; Bob is neither.
        Enrollment.objects.create(student=self.alice, course=self.cohort_2026)
        SharedLessonReadState.objects.create(user=self.alice, shared_lesson=self.lesson)

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _paths(self) -> list[str]:
        return [self.lesson_url(), self.module_url()]

    def _get(self, user, path: str):
        self.client.force_login(user)
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200, path)
        return response

    def _warm_app_queries(self, path: str) -> int:
        self._get(self.alice, path)
        with CaptureQueriesContext(connection) as warm:
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200, path)
        # Production keeps the shared cache in Redis; only the test settings
        # back it with a database table, so its reads are not page queries.
        return sum(1 for query in warm if PAGE_CACHE_TABLE not in query["sql"])

    def test_warm_signed_in_requests_spend_fewer_queries(self) -> None:
        from django.core.cache import cache

        from core.ttl_cache import clear_all_ttl_caches

        for path in self._paths():
            with self.subTest(path=path):
                self.client.force_login(self.alice)
                cache.clear()
                clear_all_ttl_caches()
                with CaptureQueriesContext(connection) as cold:
                    self.assertEqual(self.client.get(path).status_code, 200, path)
                cold_queries = sum(1 for query in cold if PAGE_CACHE_TABLE not in query["sql"])
                with_shared = self._warm_app_queries(path)
                self.assertLess(with_shared, cold_queries, path)
                if path == self.lesson_url():
                    self.assertLessEqual(with_shared, 2, path)

    def test_body_is_unchanged_by_the_shared_cache(self) -> None:
        for path in self._paths():
            for user in (self.alice, self.bob):
                with self.subTest(path=path, user=user.username):
                    with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=False):
                        plain = self._get(user, path).content
                    self._get(user, path)
                    cached = self._get(user, path).content
                    self.assertEqual(_TOKEN.sub(b"", cached), _TOKEN.sub(b"", plain))

    def test_shared_entries_hold_no_per_user_content(self) -> None:
        secrets: list[bytes] = []
        for user in (self.alice, self.bob):
            secrets.extend(value.encode() for value in (user.email, user.username, user.first_name))
            for path in self._paths():
                secrets.extend(_CSRF_VALUES.findall(self._get(user, path).content))
        stored = _stored_shared_values()
        self.assertTrue(stored, "lesson pages stored no shared public value")
        for value in stored:
            for secret in secrets:
                self.assertNotIn(secret, value)
            self.assertNotIn(b"SharedLessonReadState", value)
            self.assertNotIn(b"Enrollment", value)
            self.assertNotIn(b"WSGIRequest", value)

    def test_each_member_sees_only_their_own_read_state(self) -> None:
        read_mark = b'<span class="read-indicator is-read" aria-hidden="true">'
        module = self.module_url()
        alice_body = self._get(self.alice, module).content
        bob_body = self._get(self.bob, module).content
        self.assertIn(read_mark, alice_body)
        self.assertNotIn(read_mark, bob_body)
        self.assertIn(self.bob.email.encode(), bob_body)
        self.assertNotIn(self.alice.email.encode(), bob_body)
        # And back: Alice's page after Bob's warm request is still hers.
        alice_again = self._get(self.alice, module).content
        self.assertIn(read_mark, alice_again)
        self.assertNotIn(self.bob.email.encode(), alice_again)

    def test_a_content_write_shows_fresh_data(self) -> None:
        self._get(self.alice, self.lesson_url())
        with self.captureOnCommitCallbacks(execute=True):
            SharedLesson.objects.filter(pk=self.lesson_2.pk).update(title="Search, renamed")
            # ``update`` sends no post_save; the sync paths save rows, which
            # bump the generation exactly like this explicit save does.
            lesson_2 = SharedLesson.objects.get(pk=self.lesson_2.pk)
            lesson_2.save()
        body = self._get(self.alice, self.lesson_url()).content
        self.assertIn(b"Search, renamed", body)

    def test_generation_is_read_at_most_once_per_request(self) -> None:
        # Every shared value's key embeds the generation; before the request
        # memo each one cost its own Redis GET (9 Dec 2026: 9-18 round trips
        # on lesson and cohort pages).  Counted per generation key (the
        # global one and each family's), warm and on a cold cache, where the
        # absent tokens are seeded without being read back.
        real_backend = page_cache._backend()
        generation_keys = set(page_cache._all_generation_keys())
        reads: list[str] = []

        class CountingBackend:
            def __getattr__(self, name):
                return getattr(real_backend, name)

            def get(self, key, *args, **kwargs):
                if key in generation_keys:
                    reads.append(key)
                return real_backend.get(key, *args, **kwargs)

            def get_many(self, keys, *args, **kwargs):
                reads.extend(key for key in keys if key in generation_keys)
                return real_backend.get_many(keys, *args, **kwargs)

        def assert_each_key_read_at_most_once(label: str) -> None:
            for key in generation_keys:
                self.assertLessEqual(reads.count(key), 1, f"{label}: {key}")

        cohort_lesson = f"{self.lesson_url()}?cohort={self.cohort_2026.identifier}"
        for path in (*self._paths(), cohort_lesson):
            for user in (self.alice, self.bob):
                for cold in (False, True):
                    with self.subTest(path=path, user=user.username, cold=cold):
                        self._get(user, path)
                        if cold:
                            reset_page_cache_state()
                        reads.clear()
                        with mock.patch.object(page_cache, "_backend", lambda: CountingBackend()):
                            self._get(user, path)
                        if path == self.module_url():
                            self.assertTrue(reads, path)
                        assert_each_key_read_at_most_once(path)
        # And anonymously: the page-cache lookup's read serves the render and
        # the store too, cold (a miss that seeds every token) and warm.
        self.client.logout()
        for path in self._paths():
            for cold in (True, False):
                with self.subTest(path=path, anonymous=True, cold=cold):
                    if cold:
                        reset_page_cache_state()
                    reads.clear()
                    with mock.patch.object(page_cache, "_backend", lambda: CountingBackend()):
                        self.assertEqual(self.client.get(path).status_code, 200)
                    self.assertTrue(reads, path)
                    assert_each_key_read_at_most_once(path)

    def test_a_cold_cache_seeds_each_token_once_and_the_page_is_stored(self) -> None:
        self.client.logout()
        reset_page_cache_state()
        first = self.client.get(self.lesson_url())
        self.assertEqual(first.status_code, 200)
        self.assertNotEqual(first.get("X-Page-Cache"), "HIT")
        # The miss stored its page on the tokens it seeded: the next request hits.
        second = self.client.get(self.lesson_url())
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.get("X-Page-Cache"), "HIT")

    def _cohort_page(self, cohort) -> str:
        return reverse(
            "cohort",
            kwargs={"course_slug": self.course.slug, "cohort_identifier": cohort.identifier},
        )

    def _remembering_alice(self) -> None:
        # Alice is in two cohorts and has visited one cohort page and a lesson.
        Enrollment.objects.create(student=self.alice, course=self.cohort_self_paced)
        self._get(self.alice, self._cohort_page(self.cohort_2026))
        self._get(self.alice, self.lesson_url())

    def _assert_no_primary_statement(self, path: str) -> None:
        self._get(self.alice, path)
        with primary_statements() as primary:
            self.assertEqual(self.client.get(path).status_code, 200)
        self.assertEqual(primary, [], path)

    def test_cohort_page_views_write_nothing(self) -> None:
        # A cohort is never kept in the session, so a cohort page view by a
        # learner in several cohorts never modifies it: a modified session is
        # an UPDATE plus a WAL position read on the primary.
        self._remembering_alice()
        with CaptureQueriesContext(connection) as warm:
            self.assertEqual(
                self.client.get(self._cohort_page(self.cohort_self_paced)).status_code, 200
            )
        writes = [
            query["sql"]
            for query in warm
            if PAGE_CACHE_TABLE not in query["sql"] and _is_write_sql(query["sql"])
        ]
        self.assertEqual(writes, [])
        self.assertNotIn(f"course-context:{self.course.slug}", self.client.session)

    def test_repeat_cohort_page_view_sends_nothing_to_the_primary(self) -> None:
        # prod dbp_n=2 (session UPDATE + WAL position read) on 26% of
        # signed-in lesson renders before the cohort left the session.
        self._remembering_alice()
        self._assert_no_primary_statement(self._cohort_page(self.cohort_2026))

    def test_repeat_cohort_query_lesson_view_sends_nothing_to_the_primary(self) -> None:
        # ?cohort= no longer selects a cohort (fed3a200); a repeat lesson view
        # carrying it must still read only the standby and save no session.
        self._remembering_alice()
        self._assert_no_primary_statement(
            f"{self.lesson_url()}?cohort={self.cohort_2026.identifier}"
        )

    def test_the_probe_sees_a_session_write(self) -> None:
        # Guards the probe: a request that saves its session is caught.
        self._remembering_alice()
        path = f"{self.lesson_url()}?cohort={self.cohort_2026.identifier}"
        process_request = SessionMiddleware.process_request

        def process_and_touch(middleware: SessionMiddleware, request: Any) -> None:
            process_request(middleware, request)
            request.session["probe"] = 1

        with (
            mock.patch.object(SessionMiddleware, "process_request", process_and_touch),
            primary_statements() as primary,
        ):
            self.assertEqual(self.client.get(path).status_code, 200)
        self.assertTrue(any("django_session" in sql for sql in primary), primary)

    def test_unknown_lesson_still_404s(self) -> None:
        missing = reverse(
            "shared_lesson",
            kwargs={
                "course_slug": self.course.slug,
                "module_slug": self.module.slug,
                "lesson_slug": "no-such-lesson",
            },
        )
        self.client.force_login(self.alice)
        self.assertEqual(self.client.get(missing).status_code, 404)
        self.assertEqual(self.client.get(missing).status_code, 404)


class _CountingBackend:
    """Every call a request makes on the shared (anonymous_pages) backend."""

    def __init__(self, real) -> None:
        self.real = real
        self.calls: list[str] = []

    def __getattr__(self, name):
        attribute = getattr(self.real, name)
        if name not in {"get", "get_many", "set", "add", "delete", "set_many", "delete_many"}:
            return attribute

        def counted(*args, **kwargs):
            self.calls.append(name)
            return attribute(*args, **kwargs)

        return counted


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class SharedCacheRoundTripTests(SharedWorldTestCase):
    """Intake 949f18e6: course, cohort and lesson pages make at most 3 round trips."""

    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()
        self.member = get_user_model().objects.create_user(
            username="round-trip-member", email="round-trip-member@example.invalid"
        )
        Enrollment.objects.create(student=self.member, course=self.cohort_2026)
        self.client.force_login(self.member)

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _round_trips(self, path: str) -> tuple[list[str], bytes]:
        counting = _CountingBackend(page_cache._backend())
        with (
            mock.patch.object(page_cache, "_backend", lambda: counting),
            mock.patch("core.shared_public_cache._backend", lambda: counting),
        ):
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200, path)
        return counting.calls, response.content

    def test_warm_course_cohort_and_lesson_pages_make_at_most_three_round_trips(self) -> None:
        cohort = reverse(
            "cohort",
            kwargs={"course_slug": self.course.slug, "cohort_identifier": "2026"},
        )
        family = reverse("course_family", kwargs={"course_slug": self.course.slug})
        for path in (family, cohort, self.lesson_url(), self.module_url()):
            with self.subTest(path=path):
                cold, _ = self._round_trips(path)
                self._round_trips(path)  # the manifest learnt on the cold render
                warm, body = self._round_trips(path)
                # The generation tokens with the page's manifest, then one
                # get_many for every listed value -- or zero anonymous_pages
                # ops when the route bundles its public values in default
                # SharedTTLCache alongside LearnerState (cohort & lesson).
                self.assertLessEqual(len(warm), 3, (path, warm, cold))
                if path in (cohort, self.lesson_url()):
                    self.assertEqual(warm, [], (path, warm, cold))
                else:
                    self.assertGreater(len(cold), len(warm))
                self.assertNotIn("set", warm)
                self.assertTrue(body)

    def test_prefetched_pages_render_the_same_bytes(self) -> None:
        cohort = reverse(
            "cohort",
            kwargs={"course_slug": self.course.slug, "cohort_identifier": "2026"},
        )
        token = re.compile(rb'value="[A-Za-z0-9]{32,}"|:[0-9A-Za-z]{6}:[A-Za-z0-9_-]{43}')
        for path in (cohort, self.lesson_url()):
            with self.subTest(path=path):
                _, cold = self._round_trips(path)
                self._round_trips(path)
                _, warm = self._round_trips(path)
                self.assertEqual(token.sub(b"", warm), token.sub(b"", cold))

    def test_access_log_fields_count_shared_hits_and_misses(self) -> None:
        from core.request_phases import SPC_HIT_KEY, SPC_MISS_KEY, VIEW_MS_KEY

        cold = self.client.get(self.module_url())
        warm = self.client.get(self.module_url())
        self.assertGreater(int(cold.wsgi_request.META[SPC_MISS_KEY]), 0)
        self.assertEqual(int(warm.wsgi_request.META[SPC_MISS_KEY]), 0)
        self.assertGreater(int(warm.wsgi_request.META[SPC_HIT_KEY]), 0)
        self.assertGreaterEqual(int(warm.wsgi_request.META[VIEW_MS_KEY]), 0)

    def test_running_cohort_lesson_without_module_project_skips_peer_review_and_batches_default(
        self,
    ) -> None:
        from datetime import timedelta

        from django.core.cache import caches
        from django.utils import timezone

        from core import ttl_cache
        from courses.models import Project, ProjectState

        self.cohort_2026.start_date = timezone.localdate() - timedelta(days=7)
        self.cohort_2026.end_date = timezone.localdate() + timedelta(days=30)
        self.cohort_2026.finished = False
        self.cohort_2026.save()
        Project.objects.create(
            course=self.cohort_2026,
            slug="unplaced-capstone",
            title="Capstone",
            submission_due_date=timezone.now() + timedelta(days=14),
            peer_review_due_date=timezone.now() + timedelta(days=21),
            state=ProjectState.COLLECTING_SUBMISSIONS.value,
        )

        path = self.lesson_url()
        self.assertEqual(self.client.get(path).status_code, 200)
        for registered in list(ttl_cache._registered_caches):
            if isinstance(
                registered,
                (ttl_cache.MonotonicTTLCache, ttl_cache.TieredTTLCache),
            ):
                registered.clear()

        default_backend = caches["default"]
        original_get_many = default_backend.get_many
        default_calls: list[list[str]] = []

        def spy_get_many(keys, *args, **kwargs):
            default_calls.append(list(keys))
            return original_get_many(keys, *args, **kwargs)

        with (
            mock.patch.object(default_backend, "get_many", spy_get_many),
            CaptureQueriesContext(connection) as captured,
        ):
            response = self.client.get(path)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(default_calls), 1, default_calls)
        peer_review_sql = [
            query["sql"] for query in captured if "courses_peerreview" in query["sql"]
        ]
        self.assertEqual(peer_review_sql, [])

    def test_past_deadline_live_cohort_lesson_avoids_duplicate_deadline_get(self) -> None:
        from datetime import timedelta

        from django.utils import timezone

        self.cohort_2026.start_date = timezone.localdate() - timedelta(days=90)
        self.cohort_2026.end_date = timezone.localdate() - timedelta(days=10)
        self.cohort_2026.finished = False
        self.cohort_2026.save()

        path = self.lesson_url()
        self._round_trips(path)
        self._round_trips(path)
        warm_calls, _ = self._round_trips(path)
        self.assertEqual(warm_calls, [])


class SeedTokensRaceTests(SimpleTestCase):
    """A cold cache seeds each generation token with one write and no read-back.

    Guards the cold-cache half of the once-per-request generation read
    (intake 633ca85c): only the loser of a seeding race reads the token back,
    and it adopts the winner's token rather than its own.
    """

    class _Backend:
        def __init__(self, stored: dict[str, str], add_wins: bool) -> None:
            self.stored = stored
            self.add_wins = add_wins
            self.calls: list[tuple[str, str]] = []

        def add(self, key: str, value: str, timeout: int) -> bool:
            self.calls.append(("add", key))
            if self.add_wins:
                self.stored[key] = value
            return self.add_wins

        def get(self, key: str) -> str | None:
            self.calls.append(("get", key))
            return self.stored.get(key)

    def _seed(self, backend: _Backend, found: dict[str, str], keys: list[str]):
        with mock.patch.object(page_cache, "_backend", lambda: backend):
            return page_cache._seed_tokens(found, keys)

    def test_the_winner_writes_once_and_reads_nothing_back(self) -> None:
        backend = self._Backend({}, add_wins=True)
        tokens = self._seed(backend, {"present": "kept"}, ["present", "absent"])
        self.assertEqual(backend.calls, [("add", "absent")])
        self.assertEqual(tokens, {"present": "kept", "absent": backend.stored["absent"]})

    def test_the_loser_adopts_the_winners_token(self) -> None:
        backend = self._Backend({"absent": "winner"}, add_wins=False)
        tokens = self._seed(backend, {}, ["absent"])
        self.assertEqual(backend.calls, [("add", "absent"), ("get", "absent")])
        self.assertEqual(tokens, {"absent": "winner"})

    def test_a_token_lost_and_gone_means_no_generation(self) -> None:
        # add refused yet nothing stored: the backend is misbehaving, so the
        # caller must not trust or store anything this request.
        backend = self._Backend({}, add_wins=False)
        self.assertIsNone(self._seed(backend, {}, ["absent"]))
