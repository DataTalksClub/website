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

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from core.page_cache import PAGE_CACHE_TABLE, reset_page_cache_state
from core.tests.test_shared_public_cache import _CSRF_VALUES, _stored_shared_values
from courses.models import Enrollment, SharedLesson, SharedLessonReadState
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
