"""Signed-in course family pages read their public half from the shared cache (intake 912defc0).

``/courses/<family>`` is never page-cached for a signed-in reader: it carries
the reader's primary action (register, registered, continue), the
registration wall and panel, the account menu and a CSRF token.  Everything
else -- the rows, counts, hero, syllabus, gallery, stories and the rendered
public chapters -- is the same for every reader, so it is built once in
the default shared cache and only the reader's own state is computed per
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

import pickle
import re
from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import caches
from django.db import connection
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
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
        from courses.views.course_page_context import _family_public_key

        secrets: list[bytes] = [self.submission.github_link.encode()]
        for user in (self.learner, self.visitor, self.learner):
            secrets.extend(value.encode() for value in (user.email, user.username, user.first_name))
            secrets.extend(_CSRF_VALUES.findall(self._get(user).content))
        key = _family_public_key(self.family.slug, timezone.localdate(), self.path)
        public = caches["default"].get(key)
        self.assertIsNotNone(public, "the family page stored no shared public value")
        value = pickle.dumps(public)
        for secret in secrets:
            self.assertNotIn(secret, value)
        self.assertNotIn(b"WSGIRequest", value)
        self.assertNotIn(b"csrfmiddlewaretoken", value)

    def test_warm_family_uses_two_cache_reads_and_only_authentication_sql(self) -> None:
        self.visitor.newsletter_preference_changed_at = timezone.now()
        self.visitor.save(update_fields=["newsletter_preference_changed_at"])
        self.client.force_login(self.visitor, backend="accounts.backends.DurableAccountBackend")
        self.assertEqual(self.client.get(self.path).status_code, 200)
        _drop_process_caches()
        default = caches["default"]
        pages = caches["anonymous_pages"]
        with (
            mock.patch.object(default, "get_many", wraps=default.get_many) as default_reads,
            mock.patch.object(default, "get", wraps=default.get) as default_single,
            mock.patch.object(pages, "get_many", wraps=pages.get_many) as generation_reads,
            mock.patch.object(pages, "get", wraps=pages.get) as page_single,
            CaptureQueriesContext(connection) as captured,
        ):
            response = self.client.get(self.path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(default_reads.call_count, 1)
        self.assertEqual(generation_reads.call_count, 1)
        keys = default_reads.call_args.args[0]
        # LocMemCache implements get_many using its own get method.
        self.assertEqual([call.args[0] for call in default_single.call_args_list], keys)
        page_single.assert_not_called()
        self.assertTrue(any("course-family-page" in key for key in keys))
        tables = [
            match.group(1)
            for row in captured
            if PAGE_CACHE_TABLE not in row["sql"]
            if (match := re.search(r'FROM "([a-z_]+)"', row["sql"]))
        ]
        self.assertEqual(tables, ["django_session", "accounts_user"])

    def test_cold_family_reads_both_learner_row_sets_in_one_query(self) -> None:
        from courses.models import CourseRegistration
        from courses.views.course_page_context import _build_family_learner_state

        campaign = RegistrationCampaign.objects.get(slug="shared-family")
        campaign.current_course = None
        campaign.save(update_fields=["current_course"])
        registration = CourseRegistration.objects.create(
            campaign=campaign,
            email=self.learner.email,
            email_normalized=self.learner.email.lower(),
            name="Learner",
            role="other",
            email_confirmed=True,
        )
        with self.assertNumQueries(1):
            state = _build_family_learner_state(self.learner, self.learner.email.lower())
        self.assertEqual([row.course_id for row in state.enrollments], [self.cohort.pk])
        self.assertEqual(state.enrollments[0].family_id, self.family.pk)
        self.assertEqual(state.enrollments[0].start_date, self.cohort.start_date)
        self.assertEqual([row.id for row in state.registrations], [registration.pk])
        self.assertEqual(state.registrations[0].created_at, registration.created_at)
        self.assertIsNone(state.registrations[0].course)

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

    def test_hidden_family_invalidates_the_batched_public_value(self) -> None:
        self._get(self.visitor)
        self.family.visible = False
        self.family.save(update_fields=["visible"])
        self.assertEqual(self.client.get(self.path).status_code, 404)

    @override_settings(SHARED_PUBLIC_FAMILY_AUDIT=True)
    def test_event_generation_change_keeps_the_family_public_value(self) -> None:
        from core.page_cache import EVENTS_FAMILY, invalidate_anonymous_page_cache
        from courses.views import course_page_context

        self._get(self.visitor)
        invalidate_anonymous_page_cache(family=EVENTS_FAMILY)
        with mock.patch.object(
            course_page_context,
            "_build_and_store_family_public",
            wraps=course_page_context._build_and_store_family_public,
        ) as build:
            response = self.client.get(self.path)
        self.assertEqual(response.status_code, 200)
        build.assert_not_called()

    def test_between_cohorts_worker_cold_renders_batch_default_and_skip_campaign_queries(
        self,
    ) -> None:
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

    def test_signed_in_family_page_meets_sql_and_cache_budget_across_states(self) -> None:
        from django.core.cache import caches

        from core import public_page_refresh, ttl_cache
        from core.db_router import _is_write_sql
        from courses.models import CourseRegistration
        from courses.models.learner_profile import ensure_learner_profile
        from courses.services import learner_state as ls
        from courses.views.course_page_context import _family_learner_entry_key
        from test_support.cache_calls import count_cache_calls

        other_family = Course.objects.create(
            slug="cross-sell-family",
            title="Cross Sell Zoomcamp",
            visible=True,
        )
        other_start = timezone.localdate() + timedelta(days=20)
        other_cohort = make_cohort(other_family, other_start.year + 1, start_date=other_start)
        suggested = RegistrationCampaign.objects.create(
            slug="cross-sell-family",
            title=other_family.title,
            current_course=other_cohort,
            is_active=True,
        )

        approval_family = Course.objects.create(
            slug="approval-family",
            title="Approval Course",
            visible=True,
        )
        approval_cohort = make_cohort(
            approval_family,
            other_start.year + 1,
            start_date=other_start,
        )
        approval_cohort.requires_registration_approval = True
        approval_cohort.save()
        RegistrationCampaign.objects.create(
            slug="approval-family",
            title=approval_family.title,
            current_course=approval_cohort,
            requires_approval=True,
            is_active=True,
        )
        approval_path = reverse("course_family", args=[approval_family.slug])

        campaign = RegistrationCampaign.objects.get(slug="shared-family")
        campaign.suggested_campaigns.add(suggested)

        registered_user = get_user_model().objects.create_user(
            username="family-registered-member",
            email="family-registered-member@example.invalid",
            first_name="Registeredmember",
        )
        for account in (self.learner, self.visitor, registered_user):
            ensure_learner_profile(account)
        CourseRegistration.objects.create(
            campaign=campaign,
            course=self.cohort,
            user=registered_user,
            email=registered_user.email,
            email_normalized=registered_user.email.lower(),
            name="Registered Member",
            role="other",
            email_confirmed=True,
            accepted_newsletter=True,
        )

        def _clear_worker_local() -> None:
            _drop_process_caches()
            for registered in list(ttl_cache._registered_caches):
                if isinstance(
                    registered,
                    (ttl_cache.MonotonicTTLCache, ttl_cache.TieredTTLCache),
                ):
                    registered.clear()

        def _measured_sql(captured) -> list[str]:
            return [
                query["sql"]
                for query in captured
                if PAGE_CACHE_TABLE not in query["sql"]
                and not query["sql"].startswith(("SAVEPOINT ", "RELEASE SAVEPOINT "))
            ]

        with self.captureOnCommitCallbacks(execute=True):
            public_page_refresh.refresh_once(force=True)
        # Prime shared site chrome once in Redis (as in steady-state production).
        self._get(self.visitor)

        # 1. Cold-user landing (no full or family LearnerState in Redis, cold worker):
        #    <= 5 SQL statements, 0 write/primary statements, and no unused
        #    homework/draft/invite/people queries.
        default_cache = caches["default"]
        for viewer, target_path in (
            (self.learner, self.path),
            (registered_user, self.path),
            (self.visitor, self.path),
            (self.visitor, approval_path),
        ):
            with self.subTest(phase="cold-user", viewer=viewer.username, path=target_path):
                self.client.force_login(viewer)
                default_cache.delete_many(
                    [ls._entry_key(viewer.pk), _family_learner_entry_key(viewer.pk)]
                )
                _clear_worker_local()
                with CaptureQueriesContext(connection) as captured:
                    response = self.client.get(target_path)
                self.assertEqual(response.status_code, 200)
                sql_list = _measured_sql(captured)
                self.assertLessEqual(len(sql_list), 5, sql_list)
                self.assertEqual([s for s in sql_list if _is_write_sql(s)], [])
                for unused_table in (
                    "courses_submission",
                    "courses_answer",
                    "cb_homework_steps_homeworkdraft",
                    "courses_unitreadstate",
                    "courses_sharedlessonreadstate",
                    "courses_invitecode",
                    "content_synceddocument",
                ):
                    self.assertFalse(
                        any(unused_table in s for s in sql_list),
                        f"{unused_table} queried on cold family GET: {sql_list}",
                    )

        # 2. Warm Redis (even on a cold worker with all process-local caches cleared):
        #    <= 5 SQL (<= 3 in steady state), 0 write SQL, and <= 3 cache calls.
        for viewer, target_path in (
            (self.learner, self.path),
            (registered_user, self.path),
            (self.visitor, self.path),
            (self.visitor, approval_path),
        ):
            with self.subTest(
                phase="warm-redis-cold-worker", viewer=viewer.username, path=target_path
            ):
                self.client.force_login(viewer)
                _clear_worker_local()
                with (
                    count_cache_calls() as cache_calls,
                    CaptureQueriesContext(connection) as captured,
                ):
                    response = self.client.get(target_path)
                self.assertEqual(response.status_code, 200)
                sql_list = _measured_sql(captured)
                self.assertLessEqual(len(sql_list), 5, sql_list)
                self.assertEqual([s for s in sql_list if _is_write_sql(s)], [])
                self.assertLessEqual(cache_calls.total, 3, cache_calls)
                self.assertFalse(
                    any("content_synceddocument" in s for s in sql_list),
                    sql_list,
                )
                if viewer is registered_user and target_path == self.path:
                    also_open = response.context["registration_also_open"]
                    self.assertEqual(
                        [item.campaign.slug for item in also_open], ["cross-sell-family"]
                    )

    def test_event_newsletter_tick_rides_the_batched_learner_read(self) -> None:
        """An undecided member's form check spends no live event query (intake 61a4d1af).

        The event half of ``has_newsletter_decision`` is read in the same
        UNION ALL as the reader's enrollments and registrations and cached
        with them, so a warm render is authentication SQL only, and the
        answer -- box shown or not -- is the live helper's.
        """

        from community_base.events.models import EventRegistration

        from accounts.services.newsletter_consent import has_newsletter_decision
        from events.identity import create_event_identity
        from test_support.event_pictures import TEST_EVENT_PICTURE

        event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            title="Family consent event",
            event_type="webinar",
            speakers=[("janedoe", "Jane Doe")],
            description="x",
            starts_at=timezone.now() + timedelta(days=3),
        )
        model = get_user_model()
        ticked = model.objects.create_user(
            username="family-event-ticked",
            email="family-event-ticked@example.invalid",
            first_name="Tickedmember",
        )
        EventRegistration.objects.create(
            event=event,
            original_email=ticked.email,
            normalized_email=ticked.email,
            status=EventRegistration.Status.CONFIRMED,
            newsletter_consent=True,
        )
        undecided = self.visitor
        for user, decided in ((ticked, True), (undecided, False)):
            with self.subTest(user=user.username):
                self.assertEqual(has_newsletter_decision(user), decided)
                self._get(user)
                with CaptureQueriesContext(connection) as warm:
                    response = self._get(user)
                event_reads = [
                    query["sql"] for query in warm if "events_eventregistration" in query["sql"]
                ]
                self.assertEqual(event_reads, [])
                self.assertEqual(b'name="accepted_newsletter"' in response.content, not decided)

    def test_family_learner_entry_isolates_cohort_state_and_honors_stamp_bumps(self) -> None:
        from django.core.cache import caches

        from courses.models import CourseRegistration
        from courses.services import learner_state as ls
        from courses.views.course_page_context import _family_learner_entry_key

        default_cache = caches["default"]
        default_cache.delete_many(
            [
                ls._entry_key(self.learner.pk),
                _family_learner_entry_key(self.learner.pk),
                ls._entry_key(self.visitor.pk),
                _family_learner_entry_key(self.visitor.pk),
            ]
        )

        # Visiting the family landing populates the narrow family entry without
        # clobbering the full LearnerState needed by the cohort page.
        self.assertEqual(self._get(self.learner).status_code, 200)
        self.assertIsNotNone(default_cache.get(_family_learner_entry_key(self.learner.pk)))
        self.assertIsNone(default_cache.get(ls._entry_key(self.learner.pk)))

        cohort_path = reverse("cohort", args=[self.family.slug, self.cohort.identifier])
        cohort_response = self.client.get(cohort_path)
        self.assertEqual(cohort_response.status_code, 200)
        (project_row,) = cohort_response.context["projects"]
        self.assertTrue(getattr(project_row, "submitted", False))

        # Registration write immediately invalidates the visitor's family entry via learner stamps.
        self.assertEqual(self._get(self.visitor).context["family_action"].kind, REGISTER)
        campaign = RegistrationCampaign.objects.get(slug="shared-family")
        with self.captureOnCommitCallbacks(execute=True):
            CourseRegistration.objects.create(
                campaign=campaign,
                course=self.cohort,
                user=self.visitor,
                email=self.visitor.email,
                email_normalized=self.visitor.email.lower(),
                name="Visitor Shared",
                role="other",
                email_confirmed=True,
            )
        self.assertEqual(self._get(self.visitor).context["family_action"].kind, REGISTERED)

    def test_invite_query_reuses_cached_family_campaign(self) -> None:
        from core import public_page_refresh

        with self.captureOnCommitCallbacks(execute=True):
            public_page_refresh.refresh_once(force=True)
        self._get(self.visitor)
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(f"{self.path}?ref=not-a-code")
        self.assertEqual(response.status_code, 200)
        campaign_queries = [
            q["sql"]
            for q in captured
            if PAGE_CACHE_TABLE not in q["sql"] and "courses_registrationcampaign" in q["sql"]
        ]
        self.assertEqual(campaign_queries, [])


class CourseFamilyWritePinTests(SimpleTestCase):
    def test_get_after_post_uses_standby_only_when_it_has_replayed_the_write(self) -> None:
        from core import db_router

        factory = RequestFactory()
        router = db_router.PrimaryReplicaRouter()
        write_position = "16/B374D848"
        primary_state = {"registered": False}
        replica_state = {"registered": False}

        def view(request):
            if request.method == "POST":
                db_router._mark_writes(lambda *_: None, "UPDATE registration", None, False, {})
                primary_state["registered"] = True
            alias = router.db_for_read(object)
            state = replica_state if alias == "replica" else primary_state
            return HttpResponse(f"{alias}:{state['registered']}")

        middleware = db_router.ReadReplicaMiddleware(view)
        databases = {**settings.DATABASES, "replica": settings.DATABASES["default"]}
        with (
            override_settings(DATABASES=databases),
            mock.patch.object(db_router, "primary_wal_lsn", return_value=write_position),
        ):
            response = middleware(factory.post("/courses/register/shared-family/"))
            self.assertEqual(response.content, b"default:True")
            cookie = response.cookies[db_router.READ_YOUR_OWN_WRITES_COOKIE].value
            request = factory.get(
                "/courses/shared-family",
                HTTP_COOKIE=(
                    f"{db_router.READ_YOUR_OWN_WRITES_COOKIE}={cookie}; "
                    f"{settings.SESSION_COOKIE_NAME}=test-session"
                ),
            )
            for caught_up, expected in ((False, b"default:True"), (True, b"replica:True")):
                replica_state["registered"] = caught_up
                with mock.patch.object(
                    db_router, "replica_has_replayed", return_value=caught_up
                ) as replayed:
                    self.assertEqual(middleware(request).content, expected)
                replayed.assert_called_once_with(
                    write_position, wait_seconds=db_router._COURSE_FAMILY_REPLAY_GRACE_SECONDS
                )


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class WorkerRefreshOfWebPickledRowsTests(TestCase):
    """The worker's refresher builds every family from rows a web container cached.

    Web containers read the standby, so every model row they put in a shared
    cache unpickles with ``_state.db == "replica"``.  The worker has no
    standby alias; without a router Django sent a related query on such a row
    to "replica" and the refresh raised ``ConnectionDoesNotExist`` for 5 of 7
    production families on every tick (intake 61a4d1af), leaving signed-in
    visitors to build the family's shared public half (8-21 SQL) themselves.
    """

    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()
        for index in range(2):
            family = Course.objects.create(
                slug=f"worker-family-{index}",
                title=f"Worker Family {index} Zoomcamp",
                github_repo_url=f"https://github.com/example/worker-family-{index}",
                visible=True,
            )
            start = timezone.localdate() + timedelta(days=30 + index)
            cohort = make_cohort(family, start.year + 1, project_count=1, start_date=start)
            RegistrationCampaign.objects.create(
                slug=family.slug, title=family.title, current_course=cohort, is_active=True
            )
        first, second = RegistrationCampaign.objects.order_by("slug")
        first.suggested_campaigns.add(second)

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _refresh_twice_with_web_pickled_rows(self) -> tuple[list[str], list[str]]:
        from django.db.models import base

        from courses.views.course_page_context import refresh_course_family_public_entries

        original = base.Model.__getstate__

        def pickled_by_web(instance):
            state = original(instance)
            state["_state"].db = "replica"
            return state

        with mock.patch.object(base.Model, "__getstate__", pickled_by_web):
            first = refresh_course_family_public_entries()
            # The next tick reads the entries back from the shared backend.
            _drop_process_caches()
            second = refresh_course_family_public_entries()
        return first, second

    def test_refresher_without_standby_alias_builds_every_family(self) -> None:
        self.assertNotIn("replica", settings.DATABASES)
        expected = ["/courses/worker-family-0", "/courses/worker-family-1"]
        with override_settings(DATABASE_ROUTERS=["core.db_router.PrimaryReplicaRouter"]):
            with self.assertNoLogs("courses.views.course_page_context", level="WARNING"):
                first, second = self._refresh_twice_with_web_pickled_rows()
        self.assertEqual(first, expected)
        self.assertEqual(second, expected)

    def test_without_the_router_web_pickled_rows_break_the_refresh(self) -> None:
        # The production failure, kept as the proof this test reproduces it.
        with override_settings(DATABASE_ROUTERS=[]):
            with self.assertLogs("courses.views.course_page_context", level="WARNING") as logs:
                self._refresh_twice_with_web_pickled_rows()
        self.assertTrue(
            any("course_family_refresh_failed" in line for line in logs.output), logs.output
        )
