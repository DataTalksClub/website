"""Signed-in course family pages read their public half from the shared cache (intake 912defc0).

``/courses/<family>`` is never page-cached for a signed-in reader: it carries
the reader's primary action (register, registered, continue), the
registration wall and panel, the account menu and a CSRF token.  Everything
else -- the rows, counts, hero, syllabus, gallery, stories and the rendered
public chapters -- is the same for every reader, so it is built once in
``core.shared_public_cache`` and only the reader's own state is computed per
request.  These tests pin:

* a warm signed-in request spends fewer queries with the shared cache on;
* no shared entry holds a member's address, name, username, CSRF token or
  their own submission;
* an enrolled member, a member who is not enrolled and an anonymous visitor
  each get their own primary action whichever of them warmed the entry;
* the page is byte-identical with the shared cache on and off;
* a content write is visible on the next request.
"""

from __future__ import annotations

import base64
import re
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from content.tests.test_public_page_query_budgets import _drop_process_caches
from core.page_cache import PAGE_CACHE_TABLE, reset_page_cache_state
from courses.models import (
    Course,
    Enrollment,
    ProjectSubmission,
    RegistrationCampaign,
    SharedCurriculum,
    SharedModule,
)
from courses.views.family_primary_action import REGISTER, REGISTERED
from test_support.course_catalog import make_cohort

_CSRF_VALUES = re.compile(rb'(?:name="csrfmiddlewaretoken"|id="csrf-token") value="([^"]+)"')
# CSRF values, plus the timestamp and signature of any django.core.signing
# token: two renders a second apart sign the same payload differently.
_TOKEN = re.compile(rb'value="[A-Za-z0-9]{32,}"|:[0-9A-Za-z]{6}:[A-Za-z0-9_-]{43}')


def _stored_shared_values() -> list[bytes]:
    with connection.cursor() as cursor:
        cursor.execute(
            f"SELECT value FROM {PAGE_CACHE_TABLE} WHERE cache_key LIKE %s",
            ["%anon-page:shared:%course-family-page%"],
        )
        rows = cursor.fetchall()
    return [base64.b64decode(value) for (value,) in rows]


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class SignedInFamilySharedCacheTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()
        self.family = Course.objects.create(
            slug="shared-family",
            title="Shared Family Zoomcamp",
            starting_point="You can write Python.",
            prerequisites="You can use the command line.",
            github_repo_url="https://github.com/example/shared-family",
        )
        start = timezone.localdate() + timedelta(days=40)
        self.cohort = make_cohort(self.family, start.year + 1, project_count=1, start_date=start)
        RegistrationCampaign.objects.create(
            slug="shared-family", title=self.family.title, current_course=self.cohort
        )
        curriculum = SharedCurriculum.objects.create(course=self.family)
        SharedModule.objects.create(
            curriculum=curriculum, position=0, slug="intro", title="Prepare the data"
        )
        model = get_user_model()
        self.learner = model.objects.create_user(
            username="family-shared-learner",
            email="family-shared-learner@example.invalid",
            first_name="Learnersharedname",
        )
        self.visitor = model.objects.create_user(
            username="family-shared-visitor",
            email="family-shared-visitor@example.invalid",
            first_name="Visitorsharedname",
        )
        enrollment = Enrollment.objects.create(student=self.learner, course=self.cohort)
        self.submission = ProjectSubmission.objects.create(
            project=self.cohort.project_set.get(),
            student=self.learner,
            enrollment=enrollment,
            github_link="https://github.com/family-shared-learner/private-project-link",
            passed=False,
        )
        self.path = reverse("course_family", args=[self.family.slug])

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _get(self, user):
        if user is None:
            self.client.logout()
        else:
            self.client.force_login(user)
        response = self.client.get(self.path)
        self.assertEqual(response.status_code, 200)
        return response

    def _warm_app_queries(self) -> int:
        self._get(self.visitor)
        with CaptureQueriesContext(connection) as warm:
            self._get(self.visitor)
        # Production keeps the shared cache in Redis; only the test settings
        # back it with a database table, so its reads are not page queries.
        return sum(1 for query in warm if PAGE_CACHE_TABLE not in query["sql"])

    def test_warm_signed_in_family_page_spends_fewer_queries(self) -> None:
        with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=False):
            without = self._warm_app_queries()
        with_shared = self._warm_app_queries()
        self.assertLess(with_shared, without)

    def test_shared_entries_hold_no_per_user_content(self) -> None:
        secrets: list[bytes] = [self.submission.github_link.encode()]
        for user in (self.learner, self.visitor, self.learner):
            secrets.extend(value.encode() for value in (user.email, user.username, user.first_name))
            secrets.extend(_CSRF_VALUES.findall(self._get(user).content))
        stored = _stored_shared_values()
        self.assertTrue(stored, "the family page stored no shared public value")
        for value in stored:
            for secret in secrets:
                self.assertNotIn(secret, value)
            self.assertNotIn(b"WSGIRequest", value)
            self.assertNotIn(b"csrfmiddlewaretoken", value)

    def test_each_viewer_gets_their_own_primary_action(self) -> None:
        expected = {self.learner: REGISTERED, self.visitor: REGISTER, None: REGISTER}
        orders = (
            (self.learner, self.visitor, None),
            (self.visitor, None, self.learner),
            (None, self.learner, self.visitor),
        )
        for order in orders:
            reset_page_cache_state()
            for viewer in order:
                with self.subTest(order=order, viewer=viewer):
                    response = self._get(viewer)
                    context = response.context
                    self.assertEqual(context["family_action"].kind, expected[viewer])
                    self.assertEqual(context["is_authenticated"], viewer is not None)
                    body = response.content
                    for other in (self.learner, self.visitor):
                        if other is not viewer:
                            self.assertNotIn(other.email.encode(), body)
                    if viewer is not None:
                        self.assertIn(viewer.email.encode(), body)
                    # No cohort has ended: no "Previous cohorts" for anyone.
                    self.assertNotIn(b'id="editions-heading"', body)

    def test_body_is_unchanged_by_the_shared_cache(self) -> None:
        for user in (self.learner, self.visitor, None):
            with self.subTest(user=getattr(user, "username", "anonymous")):
                with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=False):
                    plain = self._get(user).content
                self._get(user)
                cached = self._get(user).content
                self.assertEqual(_TOKEN.sub(b"", cached), _TOKEN.sub(b"", plain))

    def test_faq_structured_data_names_the_page(self) -> None:
        body = self._get(self.visitor).content
        self.assertIn(b'"@type": "FAQPage", "url": "', body)
        self.assertIn(f'{self.path}", "mainEntity"'.encode(), body)

    def test_content_write_is_visible_on_the_next_request(self) -> None:
        self._get(self.visitor)
        self.family.prerequisites = "Prerequisites rewritten after the cache was warm"
        # The generation bump runs on commit, as it does on prod.
        with self.captureOnCommitCallbacks(execute=True):
            self.family.save()
        self.assertIn(
            b"Prerequisites rewritten after the cache was warm", self._get(self.visitor).content
        )

    def test_between_cohorts_worker_cold_renders_batch_default_and_skip_campaign_queries(
        self,
    ) -> None:
        from unittest import mock

        from django.core.cache import caches

        from core import ttl_cache
        from courses.models import CourseRegistration, DeliveryMode
        from courses.models.learner_profile import ensure_learner_profile

        past_start = timezone.localdate() - timedelta(days=120)
        self.cohort.start_date = past_start
        self.cohort.end_date = past_start + timedelta(days=60)
        self.cohort.finished = True
        self.cohort.registration_url = "https://courses.datatalks.club/register/shared-family/"
        self.cohort.save()
        self_paced_cohort = make_cohort(self.family, 2099, project_count=0)
        self_paced_cohort.delivery_mode = DeliveryMode.SELF_PACED
        self_paced_cohort.identifier = "self-paced"
        self_paced_cohort.save()

        campaign = RegistrationCampaign.objects.get(slug="shared-family")
        campaign.current_course = None
        campaign.save()

        ensure_learner_profile(self.visitor)
        ensure_learner_profile(self.learner)
        Enrollment.objects.create(student=self.learner, course=self_paced_cohort)
        # Email-matched registration with user=None (legacy/pre-account import shape).
        CourseRegistration.objects.create(
            campaign=campaign,
            course=None,
            user=None,
            email=self.learner.email,
            email_normalized=self.learner.email.lower(),
            name="Shared Learner",
            role="other",
            email_confirmed=True,
        )

        default_backend = caches["default"]
        original_get_many = default_backend.get_many

        for viewer in (self.visitor, self.learner):
            with self.subTest(viewer=viewer.username):
                self.client.force_login(viewer)
                self.assertEqual(self.client.get(self.path).status_code, 200)
                for registered in list(ttl_cache._registered_caches):
                    if isinstance(
                        registered,
                        (ttl_cache.MonotonicTTLCache, ttl_cache.TieredTTLCache),
                    ):
                        registered.clear()

                default_calls: list[list[str]] = []

                def spy_get_many(
                    keys,
                    *args,
                    _calls=default_calls,
                    **kwargs,
                ):
                    _calls.append(list(keys))
                    return original_get_many(keys, *args, **kwargs)

                with (
                    mock.patch.object(default_backend, "get_many", spy_get_many),
                    CaptureQueriesContext(connection) as captured,
                ):
                    response = self.client.get(self.path)

                self.assertEqual(response.status_code, 200)
                self.assertEqual(len(default_calls), 1, default_calls)
                app_sql = [
                    query["sql"]
                    for query in captured
                    if PAGE_CACHE_TABLE not in query["sql"]
                    and not query["sql"].startswith(("SAVEPOINT ", "RELEASE SAVEPOINT "))
                    and 'FROM "accounts_user"' not in query["sql"]
                    and 'FROM "django_session"' not in query["sql"]
                    and 'FROM "courses_learnerprofile"' not in query["sql"]
                    and 'FROM "events_eventregistration"' not in query["sql"]
                ]
                self.assertEqual(app_sql, [])
                if viewer is self.learner:
                    self.assertEqual(
                        response.context["registration_self_paced_start_url"],
                        reverse("shared_module", args=[self.family.slug, "intro"]),
                    )
