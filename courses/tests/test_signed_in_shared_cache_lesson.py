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
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from content.tests.test_public_page_query_budgets import _drop_process_caches
from core import page_cache
from core.db_router import _is_write_sql
from core.page_cache import PAGE_CACHE_TABLE, reset_page_cache_state
from core.tests.test_shared_public_cache import _CSRF_VALUES, _stored_shared_values
from courses.models import Enrollment, SharedLesson, SharedLessonReadState
from courses.services.course_context import COHORT_SESSION_KEY_PREFIX
from courses.tests.test_shared_course_routes import SharedWorldTestCase, provenance

# CSRF values, plus the timestamp and signature of any django.core.signing
# token: two renders a second apart sign the same payload differently.
_TOKEN = re.compile(rb'value="[A-Za-z0-9]{32,}"|:[0-9A-Za-z]{6}:[A-Za-z0-9_-]{43}')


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
        for path in self._paths():
            with self.subTest(path=path):
                with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=False):
                    without = self._warm_app_queries(path)
                with_shared = self._warm_app_queries(path)
                self.assertLess(with_shared, without, path)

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
        # on lesson and cohort pages).
        real_backend = page_cache._backend()
        reads: list[str] = []

        class CountingBackend:
            def __getattr__(self, name):
                return getattr(real_backend, name)

            def get(self, key, *args, **kwargs):
                if key == page_cache._GENERATION_KEY:
                    reads.append(key)
                return real_backend.get(key, *args, **kwargs)

            def get_many(self, keys, *args, **kwargs):
                reads.extend(key for key in keys if key == page_cache._GENERATION_KEY)
                return real_backend.get_many(keys, *args, **kwargs)

        cohort_lesson = f"{self.lesson_url()}?cohort={self.cohort_2026.identifier}"
        for path in (*self._paths(), cohort_lesson):
            for user in (self.alice, self.bob):
                with self.subTest(path=path, user=user.username):
                    self._get(user, path)
                    reads.clear()
                    with mock.patch.object(page_cache, "_backend", lambda: CountingBackend()):
                        self._get(user, path)
                    self.assertLessEqual(len(reads), 1, path)
        # And anonymously: the page-cache lookup's read serves the render too.
        self.client.logout()
        reads.clear()
        with mock.patch.object(page_cache, "_backend", lambda: CountingBackend()):
            self.assertEqual(self.client.get(self.lesson_url()).status_code, 200)
        self.assertLessEqual(len(reads), 1)

    def _cohort_page(self, cohort) -> str:
        return reverse(
            "cohort",
            kwargs={"course_slug": self.course.slug, "cohort_identifier": cohort.identifier},
        )

    def test_repeat_cohort_page_view_writes_nothing(self) -> None:
        # remember_path_cohort assigns only when the cohort changes: a
        # modified session is an UPDATE plus a WAL position read on the
        # primary (prod dbp_n=2 on 26% of signed-in lesson renders).
        Enrollment.objects.create(student=self.alice, course=self.cohort_self_paced)
        self._get(self.alice, self._cohort_page(self.cohort_2026))
        self._get(self.alice, self.lesson_url())
        self._get(self.alice, self._cohort_page(self.cohort_2026))
        with CaptureQueriesContext(connection) as warm:
            self.assertEqual(self.client.get(self._cohort_page(self.cohort_2026)).status_code, 200)
        writes = [
            query["sql"]
            for query in warm
            if PAGE_CACHE_TABLE not in query["sql"] and _is_write_sql(query["sql"])
        ]
        self.assertEqual(writes, [])
        key = f"{COHORT_SESSION_KEY_PREFIX}{self.course.slug}"
        self.assertEqual(self.client.session.get(key), self.cohort_2026.identifier)

    def test_changing_the_cohort_still_remembers_it(self) -> None:
        Enrollment.objects.create(student=self.alice, course=self.cohort_self_paced)
        self._get(self.alice, self._cohort_page(self.cohort_2026))
        self._get(self.alice, self._cohort_page(self.cohort_self_paced))
        key = f"{COHORT_SESSION_KEY_PREFIX}{self.course.slug}"
        self.assertEqual(self.client.session.get(key), self.cohort_self_paced.identifier)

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
                # get_many for every listed value.
                self.assertLessEqual(len(warm), 2, (path, warm, cold))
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

        cold = self.client.get(self.lesson_url())
        warm = self.client.get(self.lesson_url())
        self.assertGreater(int(cold.wsgi_request.META[SPC_MISS_KEY]), 0)
        self.assertEqual(int(warm.wsgi_request.META[SPC_MISS_KEY]), 0)
        self.assertGreater(int(warm.wsgi_request.META[SPC_HIT_KEY]), 0)
        self.assertGreaterEqual(int(warm.wsgi_request.META[VIEW_MS_KEY]), 0)
