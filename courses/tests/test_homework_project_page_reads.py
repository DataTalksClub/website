"""Homework and project pages: shared stats, one read per row, no enrolment on view.

Intake a3e1ee17 (9 Dec 2026), from production logs:

* the homework stats page aggregated every Answer row of the homework on each
  request and called ``get_or_create`` on the primary; it now serves one
  shared entry per homework, replaced when the homework is rescored;
* the signed-in homework page read the learner's Submission three times, the
  Enrollment twice, the questions uncached and the draft twice; it now reads
  each once (12 statements on the closed path became 7);
* a signed-in project page view enrolled the reader (a primary write on a
  GET); only the submit enrols now;
* the anonymous project list rebuilt its rows (vote and review counts) on
  every miss; they now come from the shared public cache, with each viewer's
  vote state applied per request.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any
from unittest import mock

from django.db import connection, connections, router
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from content.tests.test_public_page_query_budgets import _drop_process_caches
from core import db_router
from core.db_router import PrimaryReplicaRouter
from core.page_cache import PAGE_CACHE_TABLE, force_sync_render, reset_page_cache_state
from core.public_page_refresh import refresh_stale_pending
from core.ttl_cache import clear_all_ttl_caches
from courses.models import (
    Answer,
    Cohort,
    Enrollment,
    HomeworkState,
    Project,
    ProjectState,
    ProjectSubmission,
    Question,
    RegistrationCampaign,
    Submission,
    User,
)
from courses.models.homework import HomeworkStatistics
from courses.models.learner_profile import ensure_learner_profile
from courses.models.project import ProjectVote
from courses.scoring import score_homework_submissions
from courses.tests.homework_view_base import HomeworkDetailViewTestBase, credentials
from courses.tests.project_view_base import ProjectViewTestBase
from courses.tests.project_view_base import credentials as project_credentials
from courses.tests.test_shared_course_routes import SharedWorldTestCase


@contextmanager
def primary_routing() -> Iterator[list[str]]:
    """Install the production router and record every statement sent to the primary.

    The middleware runs with a standby configured, so a safe request reads
    from it unless the client is pinned (``READ_YOUR_OWN_WRITES_COOKIE``) or
    the request wrote.  Both ``db_for_write`` (an INSERT/UPDATE, or the lookup
    of ``get_or_create``) and every ``db_for_read`` that would land on the
    primary in production are recorded, so an empty list means the request
    sent no statement to the primary.  Only the two transactions ``TestCase``
    wraps each test in are discounted; an ``atomic`` block the request opens
    itself still counts as primary reads.
    """

    calls: list[str] = []
    outer_atomic_depth = len(connections["default"].atomic_blocks)

    class SpyRouter(PrimaryReplicaRouter):
        def db_for_read(self, model: type[Any], **hints: Any) -> str:
            reads_standby = (
                db_router._use_replica.get()
                and not db_router._wrote_in_request.get()
                and len(connections["default"].atomic_blocks) <= outer_atomic_depth
            )
            if not reads_standby:
                calls.append(f"read:{model._meta.label_lower}")
            return super().db_for_read(model, **hints)

        def db_for_write(self, model: type[Any], **hints: Any) -> str:
            calls.append(f"write:{model._meta.label_lower}")
            return super().db_for_write(model, **hints)

    databases = {**db_router.settings.DATABASES, "replica": {}}
    with (
        mock.patch.dict(router.__dict__, {"routers": [SpyRouter()]}),
        mock.patch.object(db_router.settings, "DATABASES", databases),
    ):
        yield calls


def _app_queries(captured: CaptureQueriesContext) -> list[str]:
    # The test settings back the shared cache with a database table;
    # production keeps it in Redis, so those reads are not page statements.
    return [query["sql"] for query in captured if PAGE_CACHE_TABLE not in query["sql"]]


def _reads_of(queries: list[str], table: str) -> int:
    return sum(1 for sql in queries if f'FROM "{table}"' in sql)


def _drop_local_ttl_caches() -> None:
    """Expire process-local ``MonotonicTTLCache`` copies while keeping shared entries warm."""

    from core import ttl_cache

    for cached in list(ttl_cache._registered_caches):
        if isinstance(cached, ttl_cache.MonotonicTTLCache):
            cached.clear()


class HomeworkStatsSharedCacheTests(HomeworkDetailViewTestBase):
    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        self.homework.state = HomeworkState.SCORED.value
        self.homework.save()
        self.enrollment = Enrollment.objects.create(student=self.user, course=self.course)
        self.submission = Submission.objects.create(
            homework=self.homework, student=self.user, enrollment=self.enrollment
        )
        Answer.objects.create(
            submission=self.submission,
            question=self.question1,
            answer_text="1",
            is_correct=True,
        )
        self.client.login(**credentials)

    def stats_url(self) -> str:
        return reverse(
            "cohort_homework_statistics",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
                "homework_slug": self.homework.slug,
            },
        )

    def _question1_stat(self, response: Any) -> Any:
        return next(
            stat
            for stat in response.context["question_stats"]
            if stat.question_id == self.question1.pk
        )

    def test_first_view_writes_nothing_and_sends_nothing_to_the_primary(self) -> None:
        """Intake 5dc7f3e2: the first view used to create the row on the primary (8 of 17)."""

        self.assertFalse(HomeworkStatistics.objects.filter(homework=self.homework).exists())

        with primary_routing() as primary, CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.stats_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(primary, [])
        writes = [
            sql
            for sql in _app_queries(captured)
            if sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        ]
        self.assertEqual(writes, [])
        self.assertFalse(HomeworkStatistics.objects.filter(homework=self.homework).exists())
        # The page shows the row the worker will store, computed in memory.
        self.assertEqual(response.context["stats"].total_submissions, 1)
        self.assertEqual(self._question1_stat(response).total, 1)

    def test_the_worker_stores_missing_and_stale_rows(self) -> None:
        from courses.assignment_statistics import backfill_homework_statistics

        self.assertEqual(backfill_homework_statistics(), 1)
        stored = HomeworkStatistics.objects.get(homework=self.homework)
        self.assertEqual(stored.total_submissions, 1)
        self.assertEqual(backfill_homework_statistics(), 0)
        HomeworkStatistics.objects.filter(pk=stored.pk).update(total_submissions=0)
        self.assertEqual(backfill_homework_statistics(), 1)
        self.assertEqual(HomeworkStatistics.objects.get(pk=stored.pk).total_submissions, 1)

    def test_the_backfill_is_a_worker_schedule(self) -> None:
        from community_base.jobs.registry import registered_schedules
        from django.conf import settings

        from courses.homework_statistics_jobs import HOMEWORK_STATISTICS_SCHEDULE

        self.assertIn(HOMEWORK_STATISTICS_SCHEDULE, {item.name for item in registered_schedules()})
        # The production worker's settings cannot load under test settings;
        # its default allowlist must name the schedule or it never fires.
        worker_settings = (settings.BASE_DIR / "website" / "settings" / "worker.py").read_text()
        self.assertIn(f'"{HOMEWORK_STATISTICS_SCHEDULE},"', worker_settings)

    def test_a_stored_row_is_read_without_the_primary(self) -> None:
        from courses.assignment_statistics import backfill_homework_statistics

        backfill_homework_statistics()
        clear_all_ttl_caches()  # the shared entry expired: only the database row is left

        with primary_routing() as primary, CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.stats_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(primary, [])
        self.assertEqual(_reads_of(_app_queries(captured), "courses_answer"), 0)
        self.assertEqual(
            response.context["stats"].pk,
            HomeworkStatistics.objects.get(homework=self.homework).pk,
        )

    def test_second_request_runs_no_aggregation_and_no_primary_statement(self) -> None:
        first = self.client.get(self.stats_url())

        with primary_routing() as primary, CaptureQueriesContext(connection) as captured:
            second = self.client.get(self.stats_url())

        queries = _app_queries(captured)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(primary, [])
        self.assertEqual(_reads_of(queries, "courses_answer"), 0)
        self.assertEqual(_reads_of(queries, "courses_homeworkstatistics"), 0)
        self.assertEqual(_reads_of(queries, "courses_question"), 0)
        self.assertEqual(second.context["question_stats"], first.context["question_stats"])
        self.assertEqual(
            second.context["stats"].total_submissions, first.context["stats"].total_submissions
        )

    def test_a_row_stored_by_the_worker_replaces_the_computed_one(self) -> None:
        from courses.assignment_statistics import backfill_homework_statistics

        first = self.client.get(self.stats_url())
        self.assertIsNone(first.context["stats"].pk)
        backfill_homework_statistics()

        second = self.client.get(self.stats_url())

        self.assertEqual(
            second.context["stats"].pk,
            HomeworkStatistics.objects.get(homework=self.homework).pk,
        )
        self.assertEqual(second.context["question_stats"], first.context["question_stats"])

    def test_rescoring_replaces_the_cached_statistics(self) -> None:
        before = self.client.get(self.stats_url())
        self.assertEqual(self._question1_stat(before).total, 1)

        other = User.objects.create_user(username="second-learner", password="12345")
        other_enrollment = Enrollment.objects.create(student=other, course=self.course)
        other_submission = Submission.objects.create(
            homework=self.homework, student=other, enrollment=other_enrollment
        )
        Answer.objects.create(submission=other_submission, question=self.question1, answer_text="2")
        self.homework.state = HomeworkState.OPEN.value
        self.homework.due_date = timezone.now() - timedelta(days=1)
        self.homework.save()
        status, message = score_homework_submissions(self.homework.pk, force=True)
        self.assertEqual(status.name, "OK", message)

        after = self.client.get(self.stats_url())

        self.assertEqual(after.status_code, 200)
        self.assertEqual(self._question1_stat(after).total, 2)
        self.assertEqual(after.context["stats"].total_submissions, 2)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class AnonymousHomeworkStatsPageCacheTests(HomeworkDetailViewTestBase):
    """Intake 5dc7f3e2: the anonymous stats page was always ``pcache=bypass``."""

    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()
        self.homework.state = HomeworkState.SCORED.value
        self.homework.save()
        enrollment = Enrollment.objects.create(student=self.user, course=self.course)
        submission = Submission.objects.create(
            homework=self.homework, student=self.user, enrollment=enrollment
        )
        Answer.objects.create(
            submission=submission, question=self.question1, answer_text="1", is_correct=True
        )
        self.client.logout()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def stats_url(self) -> str:
        return reverse(
            "cohort_homework_statistics",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
                "homework_slug": self.homework.slug,
            },
        )

    def test_a_repeat_anonymous_view_is_served_from_the_page_cache_without_the_answer_key(
        self,
    ) -> None:
        first = self.client.get(self.stats_url())
        self.assertEqual(first.status_code, 200)
        self.assertNotEqual(first.headers.get("X-Page-Cache"), "HIT")

        with primary_routing() as primary, CaptureQueriesContext(connection) as captured:
            second = self.client.get(self.stats_url())

        self.assertEqual(second.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(primary, [])
        self.assertEqual(_app_queries(captured), [])
        self.assertEqual(second.content, first.content)
        self.assertNotContains(second, "correct answer")
        self.assertNotContains(second, 'class="stats-option stats-option-correct"')

    def test_a_signed_in_view_is_never_stored_and_keeps_the_answer_key(self) -> None:
        self.client.get(self.stats_url())
        self.client.login(**credentials)
        signed_in = self.client.get(self.stats_url())
        self.assertNotEqual(signed_in.headers.get("X-Page-Cache"), "HIT")
        self.assertContains(signed_in, "correct answer")
        self.client.logout()
        self.assertNotContains(self.client.get(self.stats_url()), "correct answer")

    def test_rescoring_refreshes_the_stored_page(self) -> None:
        self.client.get(self.stats_url())
        self.assertEqual(self.client.get(self.stats_url()).headers.get("X-Page-Cache"), "HIT")

        other = User.objects.create_user(username="third-learner", password="12345")
        other_enrollment = Enrollment.objects.create(student=other, course=self.course)
        other_submission = Submission.objects.create(
            homework=self.homework, student=other, enrollment=other_enrollment
        )
        Answer.objects.create(submission=other_submission, question=self.question1, answer_text="2")
        self.homework.state = HomeworkState.OPEN.value
        self.homework.due_date = timezone.now() - timedelta(days=1)
        self.homework.save()
        with self.captureOnCommitCallbacks(execute=True):
            status, message = score_homework_submissions(self.homework.pk, force=True)
        self.assertEqual(status.name, "OK", message)

        after = self.client.get(self.stats_url())

        self.assertEqual(after.headers.get("X-Page-Cache"), "STALE")
        with force_sync_render():
            rendered = self.client.get(self.stats_url())
        self.assertEqual(rendered.context["stats"].total_submissions, 2)
        self.assertEqual(refresh_stale_pending().refreshed, 1)
        self.assertEqual(self.client.get(self.stats_url()).headers.get("X-Page-Cache"), "HIT")

    def test_a_row_stored_by_the_worker_alone_refreshes_the_page(self) -> None:
        from courses.assignment_statistics import backfill_homework_statistics

        self.client.get(self.stats_url())
        backfill_homework_statistics()
        self.assertNotEqual(self.client.get(self.stats_url()).headers.get("X-Page-Cache"), "HIT")


class SignedInHomeworkLandingReadsTests(HomeworkDetailViewTestBase):
    """The closed and scored landing reads each learner row once."""

    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        self.homework.learning_in_public_cap = 0
        self.homework.save()
        Enrollment.objects.create(student=self.user, course=self.course)
        self.client.login(**credentials)

    def _warm_landing(self) -> tuple[Any, list[str]]:
        self.client.get(self.homework_url())
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.homework_url())
        self.assertEqual(response.status_code, 200)
        return response, _app_queries(captured)

    def _cold_landing(self) -> tuple[Any, list[str]]:
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.homework_url())
        self.assertEqual(response.status_code, 200)
        return response, _app_queries(captured)

    def assert_builds_each_learner_row_once(self, queries: list[str]) -> None:
        """The cold render behind the shared value reads every learner table once."""

        self.assertLessEqual(_reads_of(queries, "courses_submission"), 1)
        self.assertLessEqual(_reads_of(queries, "courses_enrollment"), 1)
        self.assertLessEqual(_reads_of(queries, "cb_homework_steps_homeworkdraft"), 1)
        self.assertLessEqual(_reads_of(queries, "courses_projectsubmission"), 1)
        self.assertLessEqual(_reads_of(queries, "courses_courseregistration"), 1)

    def assert_reads_each_learner_row_once(self, queries: list[str]) -> None:
        """The warm render serves every learner row from the shared value: no learner SQL."""

        self.assertEqual(_reads_of(queries, "courses_submission"), 0)
        self.assertEqual(_reads_of(queries, "courses_enrollment"), 0)
        self.assertEqual(_reads_of(queries, "cb_homework_steps_homeworkdraft"), 0)
        self.assertEqual(_reads_of(queries, "courses_projectsubmission"), 0)
        self.assertEqual(_reads_of(queries, "courses_courseregistration"), 0)
        self.assertEqual(_reads_of(queries, "courses_invitecode"), 0)
        self.assertEqual(_reads_of(queries, "courses_answer"), 0)
        self.assertEqual(_reads_of(queries, "courses_question"), 0)

    def test_closed_landing_reads_each_row_once(self) -> None:
        self.homework.state = HomeworkState.CLOSED.value
        self.homework.save()

        _, cold = self._cold_landing()
        self.assert_builds_each_learner_row_once(cold)
        response, queries = self._warm_landing()

        self.assert_reads_each_learner_row_once(queries)
        # 12 before intake a3e1ee17, 7 with per-row reads (intake 8885c3d4):
        # the warm render keeps session, user and the questions row.
        self.assertLessEqual(len(queries), 4, queries)
        self.assertTemplateUsed(response, "homework/homework.html")
        self.assertEqual(response.context["homework_state"].value, "closed_not_submitted")
        self.assertContains(response, 'data-homework-state="closed_not_submitted"')

    def test_scored_landing_reads_each_row_once(self) -> None:
        self.homework.state = HomeworkState.SCORED.value
        self.homework.save()

        _, cold = self._cold_landing()
        self.assert_builds_each_learner_row_once(cold)
        response, queries = self._warm_landing()

        self.assert_reads_each_learner_row_once(queries)
        self.assertLessEqual(len(queries), 4, queries)
        self.assertEqual(response.context["homework_state"].value, "closed_not_submitted")

    def test_preloaded_state_matches_a_fresh_read(self) -> None:
        from courses.views.homework_states import learner_homework_state

        self.homework.state = HomeworkState.CLOSED.value
        self.homework.save()
        response, _queries = self._warm_landing()

        self.assertEqual(
            response.context["homework_state"], learner_homework_state(self.user, self.homework)
        )

    def test_open_landing_with_submission_reads_answers_once(self) -> None:
        """The render and the learner state share one answers read."""

        submission = Submission.objects.create(
            homework=self.homework,
            student=self.user,
            enrollment=Enrollment.objects.get(student=self.user, course=self.course),
        )
        Answer.objects.create(submission=submission, question=self.question1, answer_text="1")

        response, queries = self._warm_landing()

        self.assertEqual(response.status_code, 200)
        self.assert_reads_each_learner_row_once(queries)
        self.assertLessEqual(len(queries), 4, queries)


class ProjectPageViewDoesNotEnrollTests(ProjectViewTestBase):
    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        Enrollment.objects.all().delete()
        self.client.login(**project_credentials)

    def test_first_time_visitor_view_creates_no_enrollment_and_no_primary_statement(
        self,
    ) -> None:
        self.client.get(self.project_url())  # warm the shared rows

        with primary_routing() as primary:
            response = self.client.get(self.project_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(primary, [])
        self.assertFalse(Enrollment.objects.filter(student=self.user).exists())
        self.assertIsNone(response.context["submission"])

    def test_cold_view_also_sends_nothing_to_the_primary(self) -> None:
        with primary_routing() as primary:
            response = self.client.get(self.project_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(primary, [])
        self.assertFalse(Enrollment.objects.exists())

    def test_view_after_the_standby_replayed_a_recent_write_stays_off_the_primary(
        self,
    ) -> None:
        self.client.get(self.project_url())
        self.client.cookies[db_router.READ_YOUR_OWN_WRITES_COOKIE] = "16/B374D848"

        with (
            mock.patch.object(db_router, "replica_has_replayed", return_value=True),
            primary_routing() as primary,
        ):
            response = self.client.get(self.project_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(primary, [])
        self.assertNotIn(db_router.READ_YOUR_OWN_WRITES_COOKIE, response.cookies)

    def test_view_sets_no_recent_write_pin(self) -> None:
        """A GET that writes nothing never pins the reader's next views to the primary."""

        with primary_routing():
            response = self.client.get(self.project_url())

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(db_router.READ_YOUR_OWN_WRITES_COOKIE, response.cookies)

    def test_spy_sees_reads_of_a_client_whose_own_write_is_not_on_the_standby_yet(
        self,
    ) -> None:
        """The only primary reads left on this GET are the site-wide read-your-writes rule.

        ``ReadReplicaMiddleware`` keeps a client on the primary only until the
        standby has replayed that client's own write (an LSN cookie, at most
        ``READ_YOUR_OWN_WRITES_PIN_SECONDS``), e.g. the redirect right after
        the project submit, which must show the submission it just stored.
        The page itself adds nothing: no write, no pin.  This also proves the
        spy above counts primary reads, not only writes.
        """

        self.client.get(self.project_url())
        self.client.cookies[db_router.READ_YOUR_OWN_WRITES_COOKIE] = "16/B374D848"

        with (
            mock.patch.object(db_router, "replica_has_replayed", return_value=False),
            primary_routing() as primary,
        ):
            response = self.client.get(self.project_url())

        self.assertEqual(response.status_code, 200)
        self.assertTrue(primary)
        self.assertTrue(all(call.startswith("read:") for call in primary), primary)
        self.assertNotIn(db_router.READ_YOUR_OWN_WRITES_COOKIE, response.cookies)
        self.assertFalse(Enrollment.objects.exists())

    def test_profile_certificate_name_prefills_without_an_enrollment(self) -> None:
        profile = ensure_learner_profile(self.user)
        profile.certificate_name = "Profile Certificate Name"
        profile.save(update_fields=["certificate_name"])

        response = self.client.get(self.project_url())

        self.assertEqual(
            response.context["project_form"].initial["certificate_recipient"],
            "Profile Certificate Name",
        )

    @mock.patch("requests.head")
    @mock.patch("requests.get")
    def test_submit_still_enrolls(self, mock_get: Any, mock_head: Any) -> None:
        self.mock_url_check_status(mock_get, mock_head, 200)
        self.client.get(self.project_url())
        self.assertFalse(Enrollment.objects.exists())

        response = self.post_project(self.project_submission_data())

        self.assertEqual(response.status_code, 302)
        enrollment = Enrollment.objects.get(student=self.user, course=self.course)
        submission = ProjectSubmission.objects.get(student=self.user, project=self.project)
        self.assertEqual(submission.enrollment, enrollment)
        # The page after the submit reads the enrollment the submit created.
        page = self.client.get(self.project_url())
        self.assertEqual(page.context["submission"], submission)

    def test_enrolled_learner_page_reads_their_enrollment(self) -> None:
        enrollment = Enrollment.objects.create(student=self.user, course=self.course)

        response = self.client.get(self.project_url())

        self.assertEqual(response.context["project_form"].enrollment, enrollment)

    def test_warm_signed_in_view_without_submission_or_enrollment_skips_learner_tables(
        self,
    ) -> None:
        from django.core.cache import caches

        ensure_learner_profile(self.user)
        self.client.get(self.project_url())
        _drop_process_caches()
        _drop_local_ttl_caches()

        default_backend = caches["default"]
        original_get_many = default_backend.get_many
        default_calls: list[list[str]] = []

        def spy_get_many(keys: Any, *args: Any, **kwargs: Any) -> Any:
            default_calls.append(list(keys))
            return original_get_many(keys, *args, **kwargs)

        with (
            mock.patch.object(default_backend, "get_many", spy_get_many),
            CaptureQueriesContext(connection) as captured,
        ):
            response = self.client.get(self.project_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(default_calls), 1, default_calls)
        queries = _app_queries(captured)
        self.assertEqual(_reads_of(queries, "courses_projectsubmission"), 0, queries)
        self.assertEqual(_reads_of(queries, "courses_enrollment"), 0, queries)

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_shared_module_walled_project_batches_default_and_skips_anon_and_leaked_queries(
        self,
    ) -> None:
        from django.core.cache import caches

        from courses.models import SharedCurriculum, SharedLesson, SharedModule

        curriculum = SharedCurriculum.objects.create(course=self.course.course)
        self.course.curriculum_format = "shared"
        self.course.shared_curriculum = curriculum
        self.course.requires_registration_approval = True
        self.course.save()
        module = SharedModule.objects.create(
            curriculum=curriculum,
            position=1,
            slug="01-module",
            title="Module 1",
        )
        SharedLesson.objects.create(
            module=module,
            position=1,
            slug="01-lesson",
            title="Lesson 1",
            content_markdown="Body",
        )
        self.project.shared_module = module
        self.project.save()

        self.client.get(self.project_url())
        _drop_process_caches()
        _drop_local_ttl_caches()

        default_backend = caches["default"]
        anon_backend = caches["anonymous_pages"]
        original_get_many = default_backend.get_many
        default_calls: list[list[str]] = []

        def spy_get_many(keys: Any, *args: Any, **kwargs: Any) -> Any:
            default_calls.append(list(keys))
            return original_get_many(keys, *args, **kwargs)

        with (
            mock.patch.object(default_backend, "get_many", spy_get_many),
            mock.patch.object(anon_backend, "get_many") as anon_get_many,
            mock.patch.object(anon_backend, "get") as anon_get,
            CaptureQueriesContext(connection) as captured,
        ):
            response = self.client.get(self.project_url())

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["registration_wall_blocked"])
        self.assertEqual(len(default_calls), 1, default_calls)
        anon_get_many.assert_not_called()
        anon_get.assert_not_called()
        app_sql = [
            sql
            for sql in _app_queries(captured)
            if 'FROM "accounts_user"' not in sql
            and 'FROM "django_session"' not in sql
            and 'FROM "courses_peerreview"' not in sql
        ]
        self.assertEqual(app_sql, [])


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class AnonymousProjectListSharedRowsTests(TestCase):
    def setUp(self) -> None:
        _drop_process_caches()
        reset_page_cache_state()
        self.cohort = Cohort.objects.create(title="Shared List Course", slug="shared-list-course")
        self.project = Project.objects.create(
            course=self.cohort,
            slug="shared-list-project",
            title="Shared list project",
            submission_due_date="2026-01-01T00:00:00Z",
            peer_review_due_date="2026-01-08T00:00:00Z",
            state=ProjectState.COMPLETED.value,
        )
        self.authors = [
            User.objects.create_user(username=f"author-{n}", password="12345") for n in range(3)
        ]
        self.submissions = []
        for author in self.authors:
            enrollment = Enrollment.objects.create(student=author, course=self.cohort)
            self.submissions.append(
                ProjectSubmission.objects.create(
                    project=self.project,
                    student=author,
                    enrollment=enrollment,
                    github_link=f"https://github.com/{author.username}/project",
                    commit_id="abc",
                )
            )
        self.voter = User.objects.create_user(username="list-voter", password="12345")
        Enrollment.objects.create(student=self.voter, course=self.cohort)
        ProjectVote.objects.create(submission=self.submissions[0], voter=self.voter)

    def tearDown(self) -> None:
        reset_page_cache_state()

    def list_url(self) -> str:
        return reverse(
            "cohort_project_list",
            kwargs={
                "course_slug": self.cohort.course.slug,
                "cohort_identifier": self.cohort.identifier,
                "project_slug": self.project.slug,
            },
        )

    def _anonymous_render(self) -> tuple[Any, list[str]]:
        # Bypass the whole-page cache so the view itself renders each time.
        with (
            mock.patch("core.page_cache.lookup_candidates", return_value=None),
            CaptureQueriesContext(connection) as captured,
        ):
            response = self.client.get(self.list_url())
        self.assertEqual(response.status_code, 200)
        return response, _app_queries(captured)

    def test_anonymous_render_reads_rows_from_the_shared_cache(self) -> None:
        first, first_queries = self._anonymous_render()
        _drop_process_caches()  # another worker
        second, second_queries = self._anonymous_render()

        self.assertGreater(_reads_of(first_queries, "courses_projectsubmission"), 0)
        self.assertEqual(_reads_of(second_queries, "courses_projectsubmission"), 0)
        self.assertEqual(_reads_of(second_queries, "courses_project"), 0)
        self.assertEqual(
            [row.pk for row in second.context["submissions"]],
            [row.pk for row in first.context["submissions"]],
        )
        voted_row = next(
            row for row in second.context["submissions"] if row.pk == self.submissions[0].pk
        )
        self.assertEqual(voted_row.vote_count, 1)
        self.assertEqual(second.context["voted_submission_ids"], set())

    def test_signed_in_voter_sees_their_own_votes_after_an_anonymous_render(self) -> None:
        self._anonymous_render()
        self.client.force_login(self.voter)

        response = self.client.get(self.list_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["voted_submission_ids"], {self.submissions[0].pk})
        ProjectVote.objects.create(submission=self.submissions[1], voter=self.voter)
        after_vote = self.client.get(self.list_url())
        self.assertEqual(
            after_vote.context["voted_submission_ids"],
            {self.submissions[0].pk, self.submissions[1].pk},
        )
        counted = {row.pk: row.vote_count for row in after_vote.context["submissions"]}
        self.assertEqual(counted[self.submissions[1].pk], 1)

    def test_shared_rows_carry_no_viewer_flags(self) -> None:
        self.client.force_login(self.authors[0])
        own = self.client.get(self.list_url())
        self.client.logout()
        anonymous, _queries = self._anonymous_render()

        own_rows = {row.pk: row.own for row in own.context["submissions"]}
        self.assertTrue(own_rows[self.submissions[0].pk])
        self.assertFalse(any(row.own for row in anonymous.context["submissions"]))


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class AnonymousProjectStatsPageCacheTests(ProjectViewTestBase):
    """Intake 14588913: the anonymous project stats page was always ``pcache=bypass``
    and opened a primary transaction (``get_or_create``) on every view."""

    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()
        self.create_existing_project_submission(project_score=7)
        self.project.state = ProjectState.COMPLETED.value
        self.project.save()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def stats_url(self) -> str:
        return reverse(
            "cohort_project_statistics",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
                "project_slug": self.project.slug,
            },
        )

    def test_first_anonymous_view_writes_nothing_and_sends_nothing_to_the_primary(self) -> None:
        from courses.models.project import ProjectStatistics

        with primary_routing() as primary:
            response = self.client.get(self.stats_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(primary, [])
        self.assertFalse(ProjectStatistics.objects.filter(project=self.project).exists())
        self.assertEqual(response.context["stats"].total_submissions, 1)

    def test_a_repeat_anonymous_view_is_served_from_the_page_cache(self) -> None:
        first = self.client.get(self.stats_url())
        self.assertEqual(first.status_code, 200)
        self.assertNotEqual(first.headers.get("X-Page-Cache"), "HIT")

        with primary_routing() as primary, CaptureQueriesContext(connection) as captured:
            second = self.client.get(self.stats_url())

        self.assertEqual(second.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(primary, [])
        self.assertEqual(_app_queries(captured), [])
        self.assertEqual(second.content, first.content)

    def test_a_new_submission_refreshes_the_stored_page(self) -> None:
        self.client.get(self.stats_url())
        self.assertEqual(self.client.get(self.stats_url()).headers.get("X-Page-Cache"), "HIT")

        other = User.objects.create_user(username="second-author", password="12345")
        enrollment = Enrollment.objects.create(student=other, course=self.course)
        ProjectSubmission.objects.create(
            project=self.project,
            student=other,
            enrollment=enrollment,
            github_link="https://github.com/other/repo",
            commit_id="abcdef1",
            project_score=9,
        )

        after = self.client.get(self.stats_url())
        self.assertEqual(after.headers.get("X-Page-Cache"), "STALE")
        with force_sync_render():
            rendered = self.client.get(self.stats_url())
        self.assertEqual(rendered.context["stats"].total_submissions, 2)
        self.assertEqual(refresh_stale_pending().refreshed, 1)
        self.assertEqual(self.client.get(self.stats_url()).headers.get("X-Page-Cache"), "HIT")

    def test_a_signed_in_view_is_never_stored_and_keeps_the_stored_row(self) -> None:
        from courses.models.project import ProjectStatistics

        self.client.get(self.stats_url())
        self.client.login(**project_credentials)
        signed_in = self.client.get(self.stats_url())
        self.assertNotEqual(signed_in.headers.get("X-Page-Cache"), "HIT")
        self.assertTrue(ProjectStatistics.objects.filter(project=self.project).exists())
        self.client.logout()
        # The stored row's write replaced the generation: the next anonymous view re-renders.
        self.assertNotEqual(self.client.get(self.stats_url()).headers.get("X-Page-Cache"), "HIT")


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class HomeworkPageReadBudgetTests(SharedWorldTestCase):
    """A cohort homework GET stays lean: one placement read, one shared round trip.

    Intake (Dec 2026 production): ``auth=anon`` on
    ``GET /courses/<course>/<cohort>/homework/<hw>`` paid ~15 Redis calls and
    ~3 SQL without serving leanly from cache; ``auth=user`` paid ~12 SQL.  The
    page now keeps every viewer-independent row (objects, placement, lessons,
    solution publication) in one shared entry -- one round trip per GET --
    instead of querying the placement per request and the navigation rows in
    a second entry, leaves the module/lesson bodies it never draws out of the
    cached rows, builds the module rail in the view (the template tag reuses
    it), and reuses the request's viewer snapshot for the enrollment instead
    of reading it twice.
    """

    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()
        self.learner = User.objects.create_user(username="hw-reader", password="x")
        Question.objects.create(
            homework=self.homework, text="Q?", question_type="FF", answer_type="ANY"
        )
        RegistrationCampaign.objects.create(
            slug="hw-camp",
            title="HW camp",
            is_active=True,
            current_course=self.cohort_2026,
        )

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def homework_url(self) -> str:
        return reverse(
            "cohort_homework",
            kwargs={
                "course_slug": self.course.slug,
                "cohort_identifier": self.cohort_2026.identifier,
                "homework_slug": self.homework.slug,
            },
        )

    def _anonymous_render(self) -> tuple[Any, list[str]]:
        # Bypass the whole-page cache so the view itself renders each time.
        with (
            mock.patch("core.page_cache.lookup_candidates", return_value=None),
            CaptureQueriesContext(connection) as captured,
        ):
            response = self.client.get(self.homework_url())
        self.assertEqual(response.status_code, 200)
        return response, _app_queries(captured)

    def test_cold_render_reads_the_placement_once(self) -> None:
        """The redirect check, the navigation rows and the rail share one read."""

        _, queries = self._anonymous_render()

        self.assertEqual(_reads_of(queries, "courses_cohortsharedmodule"), 1, queries)
        course_queries = [sql for sql in queries if '"courses_' in sql]
        self.assertLessEqual(len(course_queries), 3, course_queries)

    def test_viewer_independent_rows_share_one_round_trip(self) -> None:
        """Objects, placement, lessons and solution publication are one shared entry."""

        from django.core.cache import caches

        backend = caches["default"]
        calls: list[list[str]] = []
        original = backend.get_many

        def spy(keys: Any, *args: Any, **kwargs: Any) -> Any:
            calls.append(list(keys))
            return original(keys, *args, **kwargs)

        with mock.patch.object(backend, "get_many", spy):
            self._anonymous_render()

        homework_batches = [keys for keys in calls if any("homework_page" in key for key in keys)]
        self.assertEqual(len(homework_batches), 1, homework_batches)
        self.assertTrue(
            any("homework_page_objects" in key for key in homework_batches[0]),
            homework_batches,
        )

    def test_warm_shared_render_needs_no_app_query(self) -> None:
        """A miss with warm shared entries renders without touching the database.

        This also pins the deferred module/lesson bodies: any template or rail
        read of a deferred column would show up here as a lazy query.
        """

        self._anonymous_render()
        _drop_process_caches()
        _drop_local_ttl_caches()  # another worker: process copies gone, shared entries stay

        _, queries = self._anonymous_render()

        self.assertEqual(queries, [])

    def test_signed_in_reads_enrollment_once_and_reuses_the_rail(self) -> None:
        Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        self.client.force_login(self.learner)
        self.client.get(self.homework_url())  # warm the shared entries

        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.homework_url())

        self.assertEqual(response.status_code, 200)
        queries = _app_queries(captured)
        # The learner's rows come from the shared value: no per-learner
        # statement on a warm render (the value subsumes the viewer snapshot
        # this test pinned before, intake 4f405218).
        self.assertEqual(_reads_of(queries, "courses_enrollment"), 0, queries)
        self.assertEqual(_reads_of(queries, "courses_submission"), 0, queries)
        self.assertEqual(_reads_of(queries, "cb_homework_steps_homeworkdraft"), 0, queries)
        self.assertEqual(_reads_of(queries, "courses_question"), 0, queries)
        rail = response.context["rail"]
        self.assertIsNotNone(rail)
        current = [module for module in rail.modules if module.is_current]
        self.assertEqual([module.module.pk for module in current], [self.module.pk])

    def test_repeat_anonymous_view_is_served_from_the_page_cache(self) -> None:
        first = self.client.get(self.homework_url())
        self.assertEqual(first.status_code, 200)
        self.assertNotEqual(first.headers.get("X-Page-Cache"), "HIT")

        with primary_routing() as primary, CaptureQueriesContext(connection) as captured:
            second = self.client.get(self.homework_url())

        self.assertEqual(second.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(primary, [])
        self.assertEqual(_app_queries(captured), [])
        self.assertEqual(second.content, first.content)

    def test_worker_cold_anonymous_miss_batches_homework_and_chrome_in_one_default_round_trip(
        self,
    ) -> None:
        from django.core.cache import caches

        Project.objects.create(
            course=self.cohort_2026,
            slug="unplaced-capstone",
            title="Capstone",
            submission_due_date=timezone.now() + timedelta(days=14),
            peer_review_due_date=timezone.now() + timedelta(days=21),
            state=ProjectState.COLLECTING_SUBMISSIONS.value,
        )
        self._anonymous_render()
        _drop_process_caches()
        _drop_local_ttl_caches()

        default_backend = caches["default"]
        anon_backend = caches["anonymous_pages"]
        default_calls: list[list[str]] = []
        original_get_many = default_backend.get_many

        def spy_get_many(keys: Any, *args: Any, **kwargs: Any) -> Any:
            default_calls.append(list(keys))
            return original_get_many(keys, *args, **kwargs)

        with (
            mock.patch.object(default_backend, "get_many", spy_get_many),
            mock.patch.object(anon_backend, "get_many") as anon_get_many,
            mock.patch.object(anon_backend, "get") as anon_get,
            primary_routing() as primary,
        ):
            _, queries = self._anonymous_render()

        self.assertEqual(queries, [])
        self.assertEqual(primary, [])
        self.assertEqual(len(default_calls), 1, default_calls)
        batched = default_calls[0]
        self.assertTrue(any("homework_page_objects" in key for key in batched), batched)
        self.assertTrue(any("site-announcement" in key for key in batched), batched)
        self.assertTrue(any("site-primary-navigation" in key for key in batched), batched)
        anon_get_many.assert_not_called()
        anon_get.assert_not_called()

    def test_worker_cold_signed_in_render_batches_homework_learner_state_and_chrome(
        self,
    ) -> None:
        from django.core.cache import caches

        from courses.models import DeliveryMode

        Cohort.objects.create(
            course=self.course,
            slug="llm-zoomcamp-self-paced-extra",
            title="LLM Zoomcamp Self-Paced",
            identifier="self-paced-2029",
            year=2029,
            curriculum_format="shared",
            delivery_mode=DeliveryMode.SELF_PACED,
        )
        Project.objects.create(
            course=self.cohort_2026,
            slug="unplaced-capstone",
            title="Capstone",
            submission_due_date=timezone.now() + timedelta(days=14),
            peer_review_due_date=timezone.now() + timedelta(days=21),
            state=ProjectState.COLLECTING_SUBMISSIONS.value,
        )
        Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        self.client.force_login(self.learner)
        self.client.get(self.homework_url())
        _drop_process_caches()
        _drop_local_ttl_caches()

        default_backend = caches["default"]
        anon_backend = caches["anonymous_pages"]
        default_calls: list[list[str]] = []
        original_get_many = default_backend.get_many

        def spy_get_many(keys: Any, *args: Any, **kwargs: Any) -> Any:
            default_calls.append(list(keys))
            return original_get_many(keys, *args, **kwargs)

        with (
            mock.patch.object(default_backend, "get_many", spy_get_many),
            mock.patch.object(anon_backend, "get_many") as anon_get_many,
            mock.patch.object(anon_backend, "get") as anon_get,
            primary_routing() as primary,
            CaptureQueriesContext(connection) as captured,
        ):
            response = self.client.get(self.homework_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(primary, [])
        queries = [
            sql
            for sql in _app_queries(captured)
            if 'FROM "accounts_user"' not in sql and 'FROM "django_session"' not in sql
        ]
        self.assertEqual(queries, [])
        self.assertEqual(len(default_calls), 1, default_calls)
        batched = default_calls[0]
        self.assertTrue(any("homework_page_objects" in key for key in batched), batched)
        self.assertTrue(any("learner-state:" in key for key in batched), batched)
        self.assertTrue(any("site-announcement" in key for key in batched), batched)
        self.assertTrue(any("site-primary-navigation" in key for key in batched), batched)
        anon_get_many.assert_not_called()
        anon_get.assert_not_called()

    def test_post_submit_cold_cohort_homework_get_stays_within_sql_and_cache_budgets(self) -> None:
        """Post-submit GET with invalidated LearnerState uses 1 viewer query, <=2 cache ops."""
        from courses.services.learner_state import bump_learner_state
        from test_support.cache_calls import count_cache_calls

        enrollment = Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        question = Question.objects.get(homework=self.homework)
        submission = Submission.objects.create(
            homework=self.homework,
            student=self.learner,
            enrollment=enrollment,
        )
        Answer.objects.create(submission=submission, question=question, answer_text="post-submit")
        self.client.force_login(self.learner)
        # Warm viewer-independent HomeworkDetailObjects, then invalidate learner stamps
        # just like a homework POST does before redirecting back to GET.
        self.client.get(self.homework_url())
        bump_learner_state(user_ids=[self.learner.pk])
        _drop_process_caches()
        _drop_local_ttl_caches()

        with (
            primary_routing() as primary,
            CaptureQueriesContext(connection) as captured,
            count_cache_calls() as cache_calls,
        ):
            response = self.client.get(self.homework_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "post-submit")
        self.assertEqual(primary, [])
        all_sql = [
            sql
            for sql in _app_queries(captured)
            if not sql.strip().upper().startswith(("BEGIN", "SAVEPOINT", "RELEASE", "ROLLBACK"))
        ]
        # On PostgreSQL: session + user + 1 viewer-state query (<=4 SQL total, 1 viewer SQL).
        # On SQLite: +1 answers query +1 read_lessons query (<=5 total).
        from django.db import transaction

        viewer_sql = [sql for sql in all_sql if '"courses_submission"' in sql]
        sql_limit = 4 if transaction.get_connection().vendor == "postgresql" else 5
        self.assertLessEqual(len(all_sql), sql_limit, all_sql)
        self.assertEqual(len(viewer_sql), 1, all_sql)
        default_ops = [op for op in cache_calls.calls if op.startswith("default.")]
        self.assertLessEqual(len(default_ops), 2, default_ops)

    def test_cohort_homework_post_stays_within_sql_primary_and_cache_budgets(self) -> None:
        """Classic cohort homework POST uses <=5 SQL (<=2 primary) and <=3 cache ops on PG."""
        from community_base.homework_steps.models import HomeworkDraft
        from community_base.jobs.models import JobIntent

        from courses.views.homework_confirmation import HOMEWORK_CONFIRMATION_HANDLER
        from courses.views.homework_steps import assignment_key
        from test_support.cache_calls import count_cache_calls

        self.learner.email = "hw-reader@example.invalid"
        self.learner.save(update_fields=["email"])
        Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        question = Question.objects.get(homework=self.homework)
        HomeworkDraft.objects.create(
            user=self.learner,
            assignment_key=assignment_key(self.homework),
            answers={"q-1": "old"},
        )
        self.client.force_login(self.learner)
        # Warm viewer-independent HomeworkDetailObjects.
        self.client.get(self.homework_url())
        _drop_local_ttl_caches()

        with (
            mock.patch("courses.services.module_homework._best_effort_submit"),
            CaptureQueriesContext(connection) as captured,
            count_cache_calls() as cache_calls,
        ):
            response = self.client.post(
                self.homework_url(),
                {f"answer_{question.pk}": "submitted-value"},
            )

        self.assertEqual(response.status_code, 302)
        submission = Submission.objects.get(homework=self.homework, student=self.learner)
        answer = Answer.objects.get(submission=submission, question=question)
        self.assertEqual(answer.answer_text, "submitted-value")
        self.assertFalse(HomeworkDraft.objects.filter(user=self.learner).exists())
        self.assertEqual(
            JobIntent.objects.filter(handler=HOMEWORK_CONFIRMATION_HANDLER).count(),
            1,
        )

        all_sql = [
            sql
            for sql in _app_queries(captured)
            if not sql.strip().upper().startswith(("BEGIN", "SAVEPOINT", "RELEASE", "ROLLBACK"))
        ]
        from django.db import transaction

        default_ops = [op for op in cache_calls.calls if op.startswith("default.")]
        if transaction.get_connection().vendor == "postgresql":
            from community_base.jobs.dispatch import hash_key, hash_payload

            from courses.views.homework_confirmation import homework_confirmation_idempotency_key

            intent = JobIntent.objects.get(handler=HOMEWORK_CONFIRMATION_HANDLER)
            self.assertEqual(
                intent.key_hash,
                hash_key(homework_confirmation_idempotency_key(submission)),
            )
            self.assertEqual(intent.payload_hash, hash_payload(intent.payload))
            app_sql = [
                sql
                for sql in all_sql
                if 'FROM "accounts_user"' not in sql and 'FROM "django_session"' not in sql
            ]
            self.assertLessEqual(len(all_sql), 5, all_sql)
            self.assertLessEqual(len(app_sql), 2, app_sql)
            self.assertLessEqual(len(default_ops), 3, default_ops)

    def test_cohort_homework_post_coalesces_redis_invalidation_to_one_eval(self) -> None:
        """With FailOpenRedisCache.set_many_pickled, warm cohort POST uses 1 Redis EVAL write."""
        import pickle

        from django.core.cache import caches
        from django.db import transaction

        from courses.services.member_home_cache import member_home_key
        from test_support.cache_calls import count_cache_calls

        if transaction.get_connection().vendor != "postgresql":
            self.skipTest("PostgreSQL coalesced cohort POST path")

        self.learner.email = "hw-redis-eval@example.invalid"
        self.learner.save(update_fields=["email"])
        Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        question = Question.objects.get(homework=self.homework)
        self.client.force_login(self.learner)
        # Warm viewer-independent objects AND POST 5s local read tier.
        from courses.views.homework_context import homework_detail_objects

        homework_detail_objects(
            self.course.slug,
            self.homework.slug,
            self.cohort_2026.identifier,
            include_chrome=False,
        )
        backend = caches["default"]
        backend.set(member_home_key(self.learner.pk), {"user": self.learner.pk, "context": {}}, 300)
        pickled_batches: list[dict[str, tuple[bytes, int]]] = []

        def spy_set_many_pickled(items: dict[str, tuple[bytes, int]]) -> None:
            pickled_batches.append(dict(items))

        with (
            mock.patch("courses.services.module_homework._best_effort_submit"),
            count_cache_calls() as cache_calls,
            mock.patch.object(backend, "set_many_pickled", spy_set_many_pickled, create=True),
        ):
            response = self.client.post(
                self.homework_url(),
                {f"answer_{question.pk}": "redis-eval-answer"},
            )

        self.assertEqual(response.status_code, 302)
        # Warm local read tier + 1 set_many_pickled EVAL = 0 fallback default.* calls, 1 EVAL batch!
        default_ops = [op for op in cache_calls.calls if op.startswith("default.")]
        self.assertEqual(default_ops, [])
        self.assertEqual(len(pickled_batches), 1, pickled_batches)
        batch = pickled_batches[0]
        self.assertIn(member_home_key(self.learner.pk), batch)
        self.assertIsNone(pickle.loads(batch[member_home_key(self.learner.pk)][0]))

    def test_fully_cold_cohort_homework_post_meets_sql_primary_and_cache_budgets(self) -> None:
        """Fully cold (L1+L2 cleared) classic cohort POST runs <=5 SQL / 1 dbp / <=2c on PG."""
        from community_base.homework_steps.models import HomeworkDraft
        from django.core.cache import caches
        from django.db import transaction

        from core import db_router
        from core.ttl_cache import clear_all_ttl_caches
        from course_management.observability.events import event_schema_version
        from courses.views.homework_steps import assignment_key
        from courses.views.url_utils import absolute_public_base_url
        from test_support.cache_calls import count_cache_calls

        if transaction.get_connection().vendor != "postgresql":
            self.skipTest("PostgreSQL coalesced cohort POST path")

        self.learner.email = "hw-cold-post@example.invalid"
        self.learner.save(update_fields=["email"])
        Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        question = Question.objects.get(homework=self.homework)
        HomeworkDraft.objects.create(
            user=self.learner,
            assignment_key=assignment_key(self.homework),
            answers={f"q-{question.pk}": "draft-val"},
        )
        self.client.force_login(self.learner)

        _drop_process_caches()
        _drop_local_ttl_caches()
        clear_all_ttl_caches()
        caches["default"].clear()
        caches["anonymous_pages"].clear()
        absolute_public_base_url("/")
        event_schema_version()

        with (
            mock.patch("courses.services.module_homework._best_effort_submit"),
            CaptureQueriesContext(connection) as captured,
            count_cache_calls() as cache_calls,
        ):
            response = self.client.post(
                self.homework_url(),
                {f"answer_{question.pk}": "cold-submitted-value"},
            )

        self.assertEqual(response.status_code, 302)
        submission = Submission.objects.get(homework=self.homework, student=self.learner)
        self.assertEqual(
            Answer.objects.get(submission=submission, question=question).answer_text,
            "cold-submitted-value",
        )
        self.assertFalse(HomeworkDraft.objects.filter(user=self.learner).exists())

        all_sql = [
            sql
            for sql in _app_queries(captured)
            if not sql.strip().upper().startswith(("BEGIN", "SAVEPOINT", "RELEASE", "ROLLBACK"))
        ]
        write_sql = [
            sql for sql in all_sql if db_router._is_write_sql(sql) and "django_session" not in sql
        ]
        default_ops = [op for op in cache_calls.calls if op.startswith("default.")]
        anon_ops = [op for op in cache_calls.calls if op.startswith("anonymous_pages.")]
        self.assertEqual(anon_ops, [])
        self.assertLessEqual(len(all_sql), 5, all_sql)
        self.assertEqual(len(write_sql), 1, write_sql)
        self.assertLessEqual(len(default_ops), 2, default_ops)
