"""Signed-in ``/courses/projects`` reuses its public data from the shared cache (intake fd400b73).

Signed-in readers bypass the anonymous page cache, so before this change each
of them re-ran the facet ``DISTINCT``, the paginator ``COUNT``, the page rows
and the repository enrichment.  The facets and the decorated page are the same
for every viewer and now live in ``core.shared_public_cache``; these tests pin
fewer queries, unchanged bodies, freshness after a write and that no shared
entry ever holds the viewer's identity or CSRF token.
"""

from __future__ import annotations

import base64
import pickle
import re

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from core.page_cache import PAGE_CACHE_TABLE, reset_page_cache_state
from courses.tests.test_site_project_gallery_query_budget import GalleryDatasetTestBase
from courses.views.project_gallery_groups import site_project_submissions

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
class SignedInProjectGallerySharedCacheTests(GalleryDatasetTestBase):
    def setUp(self) -> None:
        super().setUp()
        reset_page_cache_state()
        model = get_user_model()
        self.alice = model.objects.create_user(
            username="gallery-cache-alice",
            email="gallery-cache-alice@example.invalid",
            first_name="Alicegalleryname",
        )
        self.bob = model.objects.create_user(
            username="gallery-cache-bob",
            email="gallery-cache-bob@example.invalid",
            first_name="Bobgalleryname",
        )

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _paths(self) -> list[str]:
        base = reverse("all_projects")
        return [
            base,
            f"{base}?page=2",
            f"{base}?sort=votes",
            reverse("family_projects", args=["de-zoomcamp"]),
        ]

    def _get(self, user, path: str):
        self.client.force_login(user)
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200, path)
        return response

    def _warm_app_queries(self, path: str) -> int:
        self.client.force_login(self.alice)
        self.client.get(path)
        with CaptureQueriesContext(connection) as warm:
            self.client.get(path)
        return sum(1 for query in warm if PAGE_CACHE_TABLE not in query["sql"])

    def test_warm_signed_in_gallery_spends_fewer_queries(self) -> None:
        for path in self._paths():
            with self.subTest(path=path):
                with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=False):
                    without = self._warm_app_queries(path)
                with_shared = self._warm_app_queries(path)
                self.assertLess(with_shared, without, path)

    def test_signed_in_body_is_unchanged_by_the_shared_cache(self) -> None:
        for path in self._paths():
            with self.subTest(path=path):
                with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=False):
                    plain = self._get(self.alice, path).content
                self._get(self.alice, path)
                cached = self._get(self.alice, path).content
                self.assertEqual(_TOKEN.sub(b"", cached), _TOKEN.sub(b"", plain), path)

    def test_shared_entries_hold_no_per_user_content_and_members_see_their_own(self) -> None:
        secrets: list[bytes] = []
        for user in (self.alice, self.bob):
            secrets.extend(value.encode() for value in (user.email, user.username, user.first_name))
            for path in self._paths():
                secrets.extend(_CSRF_VALUES.findall(self._get(user, path).content))
        stored = _stored_shared_values()
        self.assertTrue(stored, "the gallery stored no shared public value")
        for value in stored:
            for secret in secrets:
                self.assertNotIn(secret, value)
            self.assertNotIn(b"WSGIRequest", value)
            self.assertNotIn(b"AnonymousUser", value)
            pickle.loads(value)
        for path in self._paths():
            with self.subTest(path=path):
                self._get(self.alice, path)
                body = self._get(self.bob, path).content
                self.assertIn(self.bob.email.encode(), body)
                self.assertNotIn(self.alice.email.encode(), body)

    def test_a_committed_content_write_shows_fresh_rows(self) -> None:
        # Submission and vote writes never bump the generation (they are
        # learner work, see core.page_cache); the shared gallery entries carry
        # a one-minute TTL for them.  A content write re-renders at once.
        path = reverse("all_projects")
        self._get(self.alice, path)
        project = site_project_submissions().filter(passed=True).first().project
        with self.captureOnCommitCallbacks(execute=True):
            project.title = "Renamed Capstone Assignment"
            project.save(update_fields=["title"])
        self.assertIn(b"Renamed Capstone Assignment", self._get(self.alice, path).content)

    def test_shared_gallery_entries_expire_within_a_minute(self) -> None:
        from courses.views.site_project_gallery import GALLERY_SHARED_TTL_SECONDS

        self.assertLessEqual(GALLERY_SHARED_TTL_SECONDS, 60)
