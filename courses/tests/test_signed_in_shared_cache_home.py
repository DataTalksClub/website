"""The signed-in home reuses its public rows from the shared cache (intake fd400b73).

The member home is per-viewer by nature, but some of what it reads is public:
the cohort and family rows of the editions a member registered for, and which
campaign promotes a finished edition's successor.  Those now come from
``core.shared_public_cache`` keyed by public ids, and the unconfirmed
registrations are read from the viewer's registrations already loaded for the
request.  These tests pin fewer queries, unchanged bodies, fresh data after a
write and that no shared entry ever holds a member's identity or CSRF token.
"""

from __future__ import annotations

import base64
import pickle
import re
from datetime import date

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from content.tests.test_public_page_query_budgets import _drop_process_caches
from core.page_cache import PAGE_CACHE_TABLE, reset_page_cache_state
from courses.models.cohort import CourseRegistration, Enrollment, RegistrationCampaign
from test_support.course_catalog import make_cohort, make_family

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
class SignedInMemberHomeSharedCacheTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()
        model = get_user_model()
        self.alice = model.objects.create_user(
            username="home-cache-alice",
            email="home-cache-alice@example.invalid",
            first_name="Alicehomename",
        )
        self.bob = model.objects.create_user(
            username="home-cache-bob",
            email="home-cache-bob@example.invalid",
            first_name="Bobhomename",
        )
        # A finished edition whose successor is promoted by a campaign.
        finished_family = make_family("finished-zoomcamp", "Finished Zoomcamp")
        self.finished = make_cohort(finished_family, 2024, start_date=date(2024, 1, 6))
        self.finished.finished = True
        self.finished.first_homework_scored = True
        self.finished.registration_url = (
            "https://courses.datatalks.club/register/finished-zoomcamp/"
        )
        self.finished.save(update_fields=["finished", "first_homework_scored", "registration_url"])
        self.campaign = RegistrationCampaign.objects.create(
            slug="finished-zoomcamp", title="Finished Zoomcamp next"
        )
        # An upcoming edition each member holds only through a registration.
        upcoming_family = make_family("upcoming-zoomcamp", "Upcoming Zoomcamp")
        self.upcoming = make_cohort(upcoming_family, 2027, start_date=date(2027, 1, 6))
        other_campaign = RegistrationCampaign.objects.create(
            slug="upcoming-zoomcamp", title="Upcoming Zoomcamp", current_course=self.upcoming
        )
        for user in (self.alice, self.bob):
            Enrollment.objects.create(student=user, course=self.finished, total_score=50)
            CourseRegistration.objects.create(
                campaign=other_campaign,
                course=self.upcoming,
                user=user,
                email=user.email,
                name=f"{user.first_name} Registrant",
                country="Germany",
                region="Europe",
                role=CourseRegistration.Role.OTHER,
                email_confirmed=True,
            )
        # Only Alice still has an unconfirmed registration.
        CourseRegistration.objects.create(
            campaign=self.campaign,
            user=self.alice,
            email=self.alice.email,
            name="Alicehomename Pending",
            country="Germany",
            region="Europe",
            role=CourseRegistration.Role.OTHER,
            email_confirmed=False,
        )

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _get(self, user):
        self.client.force_login(user)
        response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 200)
        return response

    def _warm_app_queries(self) -> int:
        self._get(self.alice)
        with CaptureQueriesContext(connection) as warm:
            self._get(self.alice)
        return sum(
            1
            for query in warm
            if PAGE_CACHE_TABLE not in query["sql"] and "django_session" not in query["sql"]
        )

    def test_warm_signed_in_home_spends_fewer_queries(self) -> None:
        from core.ttl_cache import clear_all_ttl_caches

        _drop_process_caches()
        reset_page_cache_state()
        clear_all_ttl_caches()
        self.client.force_login(self.alice)
        with CaptureQueriesContext(connection) as cold:
            self.assertEqual(self.client.get(reverse("home")).status_code, 200)
        cold_queries = sum(
            1
            for query in cold
            if PAGE_CACHE_TABLE not in query["sql"] and "django_session" not in query["sql"]
        )
        warm_queries = self._warm_app_queries()
        self.assertLess(warm_queries, cold_queries)

    def test_signed_in_body_is_unchanged_by_the_shared_cache(self) -> None:
        with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=False):
            plain = self._get(self.alice).content
        self._get(self.alice)
        cached = self._get(self.alice).content
        self.assertEqual(_TOKEN.sub(b"", cached), _TOKEN.sub(b"", plain))
        self.assertIn(b"Register for the next edition", cached)
        self.assertIn(b"Upcoming Zoomcamp", cached)

    def test_shared_entries_hold_no_per_user_content(self) -> None:
        from courses.services.member_home import _PUBLIC_CATALOGUE_CACHE

        secrets: list[bytes] = []
        for user in (self.alice, self.bob):
            secrets.extend(value.encode() for value in (user.email, user.username, user.first_name))
            secrets.extend(_CSRF_VALUES.findall(self._get(user).content))
        secrets.append(b"Registrant")
        secrets.append(b"Pending")
        shared = _PUBLIC_CATALOGUE_CACHE._shared
        entry_key = shared._entry_key("default")
        cached_entry = shared._backend().get(entry_key)
        self.assertIsNotNone(cached_entry, "the member home stored no shared public value")
        stored = [pickle.dumps(cached_entry)]
        for value in stored:
            for secret in secrets:
                self.assertNotIn(secret, value)
            self.assertNotIn(b"WSGIRequest", value)
            self.assertNotIn(b"AnonymousUser", value)
            pickle.loads(value)

    def test_each_member_sees_only_their_own_state(self) -> None:
        alice_body = self._get(self.alice).content
        bob_body = self._get(self.bob).content
        self.assertIn(self.bob.email.encode(), bob_body)
        self.assertNotIn(self.alice.email.encode(), bob_body)
        self.assertNotIn(self.alice.first_name.encode(), bob_body)
        # Alice's unconfirmed registration is hers alone.
        alice_unconfirmed = alice_body.count(b"Finished Zoomcamp next")
        self.assertGreater(alice_unconfirmed, bob_body.count(b"Finished Zoomcamp next"))

    def test_a_committed_write_shows_fresh_public_rows(self) -> None:
        self.assertIn(b"Upcoming Zoomcamp", self._get(self.alice).content)
        with self.captureOnCommitCallbacks(execute=True):
            self.upcoming.title = "Renamed Upcoming Edition"
            self.upcoming.save(update_fields=["title"])
        self.assertIn(b"Renamed Upcoming Edition", self._get(self.alice).content)
