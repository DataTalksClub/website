"""Signed-in cohort pages read their public parts from the shared cache (intake fd400b73).

``/courses/<family>/<cohort>`` is never page-cached for a signed-in reader,
because it carries the reader's enrollment, registration, submissions and
CSRF token.  The rows behind it -- the cohort and its family, the homework
and project rows, the curriculum placements, the active campaigns, the
materials link and the sibling editions -- are the same for every reader, so
they come from ``core.shared_public_cache`` and only the reader's own state
is read per request.  These tests pin:

* fewer queries on a warm signed-in request with the shared cache on;
* no shared entry ever holds a member's address, name, username or CSRF
  token, nor their submissions;
* each member sees only their own enrollment and submission state;
* the page is byte-identical with the shared cache on and off;
* a content write (the generation bump) is visible on the next request.
"""

from __future__ import annotations

import base64
import pickle
import re

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from content.tests.test_public_page_query_budgets import _drop_process_caches
from core.page_cache import PAGE_CACHE_TABLE, reset_page_cache_state
from courses.models import Enrollment
from courses.models.homework import Submission
from courses.tests.test_shared_course_routes import SharedWorldTestCase

COHORT_PATH = "/courses/llm-zoomcamp/2026"
_CSRF_VALUES = re.compile(rb'(?:name="csrfmiddlewaretoken"|id="csrf-token") value="([^"]+)"')
# CSRF values, plus the timestamp and signature of any django.core.signing
# token: two renders a second apart sign the same payload differently.
_TOKEN = re.compile(rb'value="[A-Za-z0-9]{32,}"|:[0-9A-Za-z]{6}:[A-Za-z0-9_-]{43}')


def _stored_shared_values() -> list[bytes]:
    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT value FROM {PAGE_CACHE_TABLE} WHERE cache_key LIKE %s",
            ["%anon-page:shared:%"],
        )
        rows = cursor.fetchall()
    return [base64.b64decode(value) for (value,) in rows]


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class SignedInCohortSharedCacheTests(SharedWorldTestCase):
    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()
        model = get_user_model()
        self.learner = model.objects.create_user(
            username="cohort-shared-learner",
            email="cohort-shared-learner@example.invalid",
            first_name="Learnersharedname",
        )
        self.visitor = model.objects.create_user(
            username="cohort-shared-visitor",
            email="cohort-shared-visitor@example.invalid",
            first_name="Visitorsharedname",
        )
        enrollment = Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        self.submission = Submission.objects.create(
            homework=self.homework,
            student=self.learner,
            enrollment=enrollment,
            homework_link="https://github.com/cohort-shared-learner/private-homework-link",
        )

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _get(self, user):
        self.client.force_login(user)
        response = self.client.get(COHORT_PATH)
        self.assertEqual(response.status_code, 200)
        return response

    def _warm_app_queries(self) -> int:
        self.client.force_login(self.learner)
        self.client.get(COHORT_PATH)
        with CaptureQueriesContext(connection) as warm:
            response = self.client.get(COHORT_PATH)
        self.assertEqual(response.status_code, 200)
        # Production keeps the shared cache in Redis; only the test settings
        # back it with a database table, so its reads are not page queries.
        return sum(1 for query in warm if PAGE_CACHE_TABLE not in query["sql"])

    def test_warm_signed_in_cohort_page_spends_fewer_queries(self) -> None:
        from django.core.cache import cache

        from core.ttl_cache import clear_all_ttl_caches

        self.client.force_login(self.learner)
        cache.clear()
        clear_all_ttl_caches()
        with CaptureQueriesContext(connection) as cold:
            self.assertEqual(self.client.get(COHORT_PATH).status_code, 200)
        cold_queries = sum(1 for query in cold if PAGE_CACHE_TABLE not in query["sql"])
        with_shared = self._warm_app_queries()
        self.assertLess(with_shared, cold_queries)
        self.assertLessEqual(with_shared, 2)

    def test_shared_entries_hold_no_per_user_content(self) -> None:
        secrets: list[bytes] = [(self.submission.homework_link or "").encode()]
        for user in (self.learner, self.visitor, self.learner):
            secrets.extend(value.encode() for value in (user.email, user.username, user.first_name))
            secrets.extend(_CSRF_VALUES.findall(self._get(user).content))
        stored = _stored_shared_values()
        self.assertTrue(stored, "the cohort page stored no shared public value")
        for value in stored:
            for secret in secrets:
                self.assertNotIn(secret, value)
            self.assertNotIn(b"AnonymousUser", value)
            self.assertNotIn(b"WSGIRequest", value)
            # A shared homework row never carries a reader's submissions.
            for row in _flatten(pickle.loads(value)):
                self.assertNotIn("submissions", getattr(row, "__dict__", {}))

    def test_each_member_sees_only_their_own_state(self) -> None:
        # Warm the shared entries with the learner first, then the visitor
        # reads them; then the other way round.
        for first, second in ((self.learner, self.visitor), (self.visitor, self.learner)):
            reset_page_cache_state()
            self._get(first)
            response = self._get(second)
            body = response.content
            other = self.learner if second is self.visitor else self.visitor
            self.assertIn(second.email.encode(), body)
            self.assertNotIn(other.email.encode(), body)
            self.assertNotIn(other.first_name.encode(), body)
            homework = next(h for h in response.context["homeworks"] if h.pk == self.homework.pk)
            if second is self.learner:
                self.assertTrue(response.context["has_enrollment"])
                self.assertTrue(homework.submitted)
            else:
                self.assertFalse(response.context["has_enrollment"])
                self.assertFalse(homework.submitted)
                self.assertEqual(homework.submissions, [])

    def test_body_is_unchanged_by_the_shared_cache(self) -> None:
        for user in (self.learner, self.visitor):
            with self.subTest(user=user.username):
                with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=False):
                    plain = self._get(user).content
                self._get(user)
                cached = self._get(user).content
                self.assertEqual(_TOKEN.sub(b"", cached), _TOKEN.sub(b"", plain))

    def test_content_write_is_visible_on_the_next_request(self) -> None:
        self._get(self.visitor)
        self.homework.title = "Homework renamed after the cache was warm"
        # The generation bump runs on commit, as it does on prod.
        with self.captureOnCommitCallbacks(execute=True):
            self.homework.save()
        self.assertIn(b"Homework renamed after the cache was warm", self._get(self.visitor).content)

    def test_unknown_cohort_still_404s(self) -> None:
        self.client.force_login(self.visitor)
        for _ in range(2):
            self.assertEqual(
                self.client.get("/courses/llm-zoomcamp/no-such-cohort").status_code, 404
            )


def _flatten(value):
    if isinstance(value, (list, tuple)):
        for item in value:
            yield from _flatten(item)
    else:
        yield value
