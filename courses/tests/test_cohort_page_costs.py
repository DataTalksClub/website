"""Cohort pages cost a bounded number of reads (intake 2a615bbd).

* the cohort dashboard's shared value: 24 h for a finished cohort, 1 h
  otherwise, refreshed by the cohort's leaderboard version, and a cold build
  of at most 9 statements;
* a signed-in module homework page: at most 13 statements whatever the
  learner's state (no submission, a draft, submitted);
* an anonymous cohort homework page: served from the page cache on repeat,
  dropped when the homework changes; the legacy edition-slug URL moves to the
  canonical one with a 301;
* a cold anonymous cohort page: at most 10 cache calls.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache, caches
from django.db import connection
from django.db.models import Model
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

import courses.tests.test_module_homework as module_homework_tests
from core.page_cache import (
    COURSES_FAMILY,
    PAGE_CACHE_TABLE,
    invalidate_anonymous_page_cache,
    reset_page_cache_state,
)
from courses.models import Cohort, Course, Enrollment, Homework, Question, Submission
from courses.models.homework import Answer, HomeworkState
from courses.models.project import Project, ProjectSubmission
from courses.views import dashboard as dashboard_module
from courses.views.course_leaderboard_data import invalidate_leaderboard_cache
from courses.views.dashboard_context import dashboard_context
from courses.views.dashboard_engagement import dashboard_engagement_trend
from courses.views.dashboard_timing import dashboard_submission_timing
from test_support.cache_calls import count_cache_calls
from test_support.course_catalog import make_cohort

User = get_user_model()


def _sql(captured: CaptureQueriesContext) -> list[str]:
    return [query["sql"] for query in captured.captured_queries]


def _app_queries(captured: CaptureQueriesContext) -> list[str]:
    """Statements of the page itself, not the page-cache table."""

    return [sql for sql in _sql(captured) if PAGE_CACHE_TABLE not in sql]


class CohortWorld(TestCase):
    """A cohort with learners, scored homework, answers and a project."""

    def setUp(self) -> None:
        super().setUp()
        reset_page_cache_state()
        self.addCleanup(reset_page_cache_state)
        cache.clear()
        self.family = Course.objects.create(slug="cost-camp", title="Cost Camp")
        self.cohort = make_cohort(self.family, 2026, start_date=date(2026, 1, 12))
        Cohort.objects.filter(pk=self.cohort.pk).update(end_date=date(2026, 5, 1))
        self.cohort.refresh_from_db()
        base = timezone.make_aware(datetime(2026, 2, 2, 12, 0))
        self.homeworks: list[Homework] = []
        self.questions: list[Question] = []
        for index in range(3):
            homework = Homework.objects.create(
                course=self.cohort,
                slug=f"hw{index + 1}",
                title=f"Homework {index + 1}",
                due_date=base + timedelta(days=7 * index),
                state=HomeworkState.SCORED.value,
            )
            question = Question.objects.create(
                homework=homework,
                text=f"Pick one {index}",
                question_type="MC",
                possible_answers="a\nb\nc",
                correct_answer="2",
                scores_for_correct_answer=1,
            )
            self.homeworks.append(homework)
            self.questions.append(question)
        project = Project.objects.create(
            course=self.cohort,
            slug="project",
            title="Project",
            submission_due_date=base + timedelta(days=30),
            peer_review_due_date=base + timedelta(days=40),
        )
        self.enrollments = []
        for index in range(6):
            user = User.objects.create_user(
                username=f"cost-learner-{index}", email=f"cost-learner-{index}@example.invalid"
            )
            enrollment = Enrollment.objects.create(
                student=user,
                course=self.cohort,
                total_score=10 * index,
                certificate_url="https://example.invalid/c.pdf" if index % 2 else "",
            )
            self.enrollments.append(enrollment)
            for hw_index, homework in enumerate(self.homeworks[: 1 + index % 3]):
                submission = Submission.objects.create(
                    homework=homework,
                    student=user,
                    enrollment=enrollment,
                    time_spent_lectures=1.0 + index,
                    time_spent_homework=2.0 + hw_index,
                    questions_score=index % 2,
                    total_score=index,
                )
                Submission.objects.filter(pk=submission.pk).update(
                    submitted_at=homework.due_date - timedelta(days=index, hours=hw_index)
                )
                Answer.objects.create(
                    submission=submission,
                    question=self.questions[hw_index],
                    answer_text="2" if index % 2 else "1",
                    is_correct=bool(index % 2),
                )
            if index % 2:
                ProjectSubmission.objects.create(
                    project=project,
                    student=user,
                    enrollment=enrollment,
                    github_link=f"https://github.com/example/p{index}",
                    commit_id="a" * 7,
                    time_spent=3.0,
                    total_score=index,
                    passed=index > 2,
                )


class DashboardCostTests(CohortWorld):
    def dashboard_url(self) -> str:
        return reverse(
            "cohort_dashboard",
            kwargs={"course_slug": self.family.slug, "cohort_identifier": self.cohort.identifier},
        )

    def test_cold_build_runs_at_most_nine_statements(self) -> None:
        with CaptureQueriesContext(connection) as captured:
            dashboard_context(self.cohort)
        self.assertLessEqual(len(captured), 9, _sql(captured))

    def test_folded_scans_match_the_per_panel_queries(self) -> None:
        context = dashboard_context(self.cohort)
        self.assertEqual(context["submission_timing"], dashboard_submission_timing(self.cohort))
        trend, dropped = dashboard_engagement_trend(self.cohort)
        self.assertEqual(context["engagement_trend"], trend)
        self.assertEqual(context["engagement_dropped_count"], dropped)
        self.assertEqual(context["total_enrollments"], 6)
        self.assertEqual(context["enrolled_count"], 6)
        self.assertEqual(context["graduates_count"], 3)
        self.assertEqual(context["avg_total_score"], 25.0)
        self.assertEqual(context["total_score_median"], 25.0)

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_shared_value_lifetime_follows_the_cohort_state(self) -> None:
        backend = caches["anonymous_pages"]
        with mock.patch.object(backend, "set", wraps=backend.set) as stored:
            self.client.get(self.dashboard_url())
            Cohort.objects.filter(pk=self.cohort.pk).update(finished=True)
            self.client.get(self.dashboard_url())
        dashboard_ttls = [
            call.args[2]
            for call in stored.call_args_list
            if call.args[0].startswith("cohort-dashboard:")
        ]
        self.assertEqual(dashboard_ttls, [3600, 24 * 3600])

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_site_wide_page_cache_bumps_keep_the_shared_value(self) -> None:
        """On 10 Dec the global and courses generations moved every few minutes."""

        with mock.patch.object(
            dashboard_module, "dashboard_context", wraps=dashboard_context
        ) as builder:
            self.client.get(self.dashboard_url())
            invalidate_anonymous_page_cache(reason="test")
            invalidate_anonymous_page_cache(reason="test", family=COURSES_FAMILY)
            self.client.get(self.dashboard_url())
        self.assertEqual(builder.call_count, 1)

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_a_migration_outside_courses_keeps_the_shared_value(self) -> None:
        """The context pickles courses models only; another app's migration keeps it."""

        context = dashboard_context(self.cohort)
        labels = set()

        def collect(value: Any) -> None:
            if isinstance(value, Model):
                labels.add(value._meta.app_label)
            elif isinstance(value, dict):
                for item in value.values():
                    collect(item)
            elif isinstance(value, (list, tuple, set)):
                for item in value:
                    collect(item)

        collect(context)
        self.assertEqual(labels, {"courses"})
        before = dashboard_module.dashboard_cache_key(self.cohort, 1)
        with mock.patch(
            "core.shared_public_cache.migration_fingerprint", return_value="another-app"
        ):
            self.assertEqual(dashboard_module.dashboard_cache_key(self.cohort, 1), before)

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_cache_outage_still_renders_the_dashboard(self) -> None:
        backend = caches["anonymous_pages"]
        with mock.patch.object(backend, "get", side_effect=ConnectionError("down")):
            response = self.client.get(self.dashboard_url())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["total_enrollments"], 6)

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_release_warm_stores_the_value_the_page_reads(self) -> None:
        self.assertEqual(
            dashboard_module.warm_cohort_dashboards(),
            {"built": 1, "already": 0, "failed": 0, "stopped_early": 0},
        )
        with mock.patch.object(
            dashboard_module, "dashboard_context", wraps=dashboard_context
        ) as builder:
            response = self.client.get(self.dashboard_url())
        self.assertEqual(builder.call_count, 0)
        self.assertEqual(response.context["total_enrollments"], 6)
        self.assertEqual(dashboard_module.warm_cohort_dashboards()["already"], 1)

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_release_warm_survives_a_cache_outage(self) -> None:
        backend = caches["anonymous_pages"]
        with mock.patch.object(backend, "get", side_effect=ConnectionError("down")):
            counts = dashboard_module.warm_cohort_dashboards()
        self.assertEqual(counts["failed"], 1)

    def test_release_warm_is_off_without_the_page_cache(self) -> None:
        self.assertEqual(dashboard_module.warm_cohort_dashboards()["built"], 0)

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_new_scores_refresh_the_shared_value(self) -> None:
        with mock.patch.object(
            dashboard_module, "dashboard_context", wraps=dashboard_context
        ) as builder:
            self.client.get(self.dashboard_url())
            self.client.get(self.dashboard_url())
            self.assertEqual(builder.call_count, 1)
            invalidate_leaderboard_cache(self.cohort.pk)
            self.client.get(self.dashboard_url())
            self.assertEqual(builder.call_count, 2)

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_warm_dashboard_reads_at_most_two_statements(self) -> None:
        self.client.get(self.dashboard_url())
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.dashboard_url())
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(_app_queries(captured)), 2, _sql(captured))


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class ModuleHomeworkCostTests(module_homework_tests.EmbeddedHomeworkTestCase):
    """A signed-in module homework page costs at most 13 statements (from 19).

    Shared public values are on, as in production (the public question list
    is one of them).
    """

    def setUp(self) -> None:
        super().setUp()
        # A running cohort: the page shows the learner's status only while one runs.
        self.cohort_2026.start_date = timezone.localdate() - timedelta(days=14)
        self.cohort_2026.save()
        self.enrollment = Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        self.client.force_login(self.learner)

    def _measured_get(self) -> tuple[Any, list[str]]:
        self.client.get(self.homework_page())  # warms process caches
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.homework_page())
        self.assertEqual(response.status_code, 200)
        return response, _sql(captured)

    def _assert_homework_page_state(self, response: Any, *, expected_mode: str) -> None:
        self.assertIsNone(response.context["rail_homework_state"])
        self.assertEqual(response.context["embedded_mode"], expected_mode)

    def test_no_submission(self) -> None:
        response, queries = self._measured_get()
        self.assertLessEqual(len(queries), 13, queries)
        self._assert_homework_page_state(response, expected_mode="live")
        self.assertContains(response, "Save &amp; continue")

    def test_draft(self) -> None:
        draft = self.client.get(self.homework_page()).context["embedded_draft"]
        saved = self.client.post(
            self.save_url(self.key(self.free_form)),
            {"draft_token": str(draft.token), "revision": draft.revision, "answer": "forty-two"},
        )
        self.assertEqual(saved.status_code, 200)
        response, queries = self._measured_get()
        self.assertLessEqual(len(queries), 13, queries)
        self._assert_homework_page_state(response, expected_mode="live")
        self.assertEqual(
            response.context["embedded_draft"].answers[self.key(self.free_form)], "forty-two"
        )

    def test_submitted(self) -> None:
        submission = Submission.objects.create(
            homework=self.homework, student=self.learner, enrollment=self.enrollment
        )
        Answer.objects.create(submission=submission, question=self.free_form, answer_text="mine")
        Answer.objects.create(submission=submission, question=self.choice, answer_text="2")
        self.homework.state = HomeworkState.SCORED.value
        self.homework.save()
        response, queries = self._measured_get()
        self.assertLessEqual(len(queries), 13, queries)
        self._assert_homework_page_state(response, expected_mode="submitted")
        self.assertContains(response, module_homework_tests.FREE_FORM_KEY)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class PracticeModuleHomeworkCostTests(module_homework_tests.EmbeddedHomeworkTestCase):
    """A self-paced learner's practice page also costs at most 13 statements.

    Production's signed-in module homework is mostly practice (17 statements
    before: the family, the cohort and the reader's enrollments were read
    twice).
    """

    def setUp(self) -> None:
        super().setUp()
        Enrollment.objects.create(student=self.learner, course=self.cohort_self_paced)
        self.client.force_login(self.learner)

    def test_practice(self) -> None:
        self.client.get(self.homework_page())  # seeds the draft, warms process caches
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.homework_page())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["embedded_mode"], "practice")
        self.assertLessEqual(len(_app_queries(captured)), 13, _sql(captured))
        self.assertContains(response, "Practice mode.")
        self.assertEqual(response.context["homework_github_url"], homework_github_url_fresh(self))


def homework_github_url_fresh(case: PracticeModuleHomeworkCostTests) -> str:
    from courses.services.module_homework import homework_github_url

    return homework_github_url(Homework.objects.get(pk=case.homework.pk))


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class CohortHomeworkPageCacheTests(CohortWorld):
    def setUp(self) -> None:
        super().setUp()
        self.open_homework = Homework.objects.create(
            course=self.cohort,
            slug="open-hw",
            title="Open homework",
            due_date=timezone.now() + timedelta(days=3),
            state=HomeworkState.OPEN.value,
        )
        Question.objects.create(
            homework=self.open_homework,
            text="What is the answer?",
            question_type="FF",
            answer_type="EXS",
            correct_answer="SECRET-ANSWER-4410",
        )

    def homework_url(self, homework: Homework | None = None) -> str:
        homework = homework or self.open_homework
        return reverse(
            "cohort_homework",
            kwargs={
                "course_slug": self.family.slug,
                "cohort_identifier": self.cohort.identifier,
                "homework_slug": homework.slug,
            },
        )

    def test_repeat_anonymous_request_is_a_page_cache_hit(self) -> None:
        first = self.client.get(self.homework_url())
        self.assertEqual(first.status_code, 200)
        self.assertNotIn(b"csrfmiddlewaretoken", first.content)
        self.assertNotIn(b"SECRET-ANSWER-4410", first.content)
        with CaptureQueriesContext(connection) as captured:
            second = self.client.get(self.homework_url())
        self.assertEqual(second.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(second.content, first.content)
        self.assertEqual(_app_queries(captured), [])

    def test_homework_change_drops_the_stored_page(self) -> None:
        self.client.get(self.homework_url())
        with self.captureOnCommitCallbacks(execute=True):
            self.open_homework.title = "Renamed homework"
            self.open_homework.save()
        fresh = self.client.get(self.homework_url())
        self.assertNotEqual(fresh.headers.get("X-Page-Cache"), "HIT")
        self.assertContains(fresh, "Renamed homework")

    def test_signed_in_reader_never_gets_the_stored_page(self) -> None:
        self.client.get(self.homework_url())
        self.client.force_login(self.enrollments[1].student)
        response = self.client.get(self.homework_url())
        self.assertNotEqual(response.headers.get("X-Page-Cache"), "HIT")

    def test_stored_page_lives_no_longer_than_the_deadline(self) -> None:
        from core import page_cache

        Homework.objects.filter(pk=self.open_homework.pk).update(
            due_date=timezone.now() + timedelta(minutes=10)
        )
        with mock.patch.object(page_cache, "store_response") as store:
            self.client.get(self.homework_url())
        ttl = store.call_args.kwargs["ttl"]
        self.assertLessEqual(ttl, 600)
        self.assertGreater(ttl, 480)
        with mock.patch.object(page_cache, "store_response") as store:
            self.client.get(self.homework_url(self.homeworks[0]))
        self.assertEqual(store.call_args.kwargs["ttl"], page_cache.PAGE_CACHE_TTL_SECONDS)

    def test_legacy_edition_slug_url_moves_permanently_to_the_canonical_one(self) -> None:
        legacy = reverse(
            "homework",
            kwargs={"course_slug": self.cohort.slug, "homework_slug": self.open_homework.slug},
        )
        self.assertNotEqual(legacy, self.homework_url())
        response = self.client.get(f"{legacy}?utm_source=mail")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], f"{self.homework_url()}?utm_source=mail")
        step = reverse(
            "homework_step",
            kwargs={
                "course_slug": self.cohort.slug,
                "homework_slug": self.open_homework.slug,
                "homework_step": "intro",
            },
        )
        self.assertEqual(self.client.get(step)["Location"], self.homework_url())
        missing = reverse(
            "homework", kwargs={"course_slug": self.cohort.slug, "homework_slug": "nope"}
        )
        self.assertEqual(self.client.get(missing).status_code, 404)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class CohortPageCacheCallTests(CohortWorld):
    def cohort_url(self) -> str:
        return reverse(
            "cohort",
            kwargs={"course_slug": self.family.slug, "cohort_identifier": self.cohort.identifier},
        )

    def test_cold_anonymous_cohort_page_makes_at_most_ten_cache_calls(self) -> None:
        # Cold for this cohort: nothing of its page or its values is stored.
        # Site-wide state (generation tokens, the active campaigns) exists, as
        # in production, once another cohort's page has been served.
        other = make_cohort(self.family, 2025, start_date=date(2025, 1, 13))
        caches["anonymous_pages"].clear()
        cache.clear()
        reset_page_cache_state()
        warm = self.client.get(
            reverse(
                "cohort",
                kwargs={"course_slug": self.family.slug, "cohort_identifier": other.identifier},
            )
        )
        self.assertEqual(warm.status_code, 200)
        with count_cache_calls() as calls:
            response = self.client.get(self.cohort_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Homework 1")
        self.assertLessEqual(calls.total, 10, calls)

    def test_unknown_cohort_segment_is_still_a_404(self) -> None:
        missing = reverse(
            "cohort", kwargs={"course_slug": self.family.slug, "cohort_identifier": "1999"}
        )
        self.assertEqual(self.client.get(missing).status_code, 404)

    def test_past_cohort_page_is_count_free_and_kept_for_a_day(self) -> None:
        """A finished cohort's counts are frozen history (intake 769f237b).

        The cohort ended 2026-05-01, so registration counts can no longer
        move: a count write must not re-render the page and the entry lives
        for a day, like a past event.
        """

        import time as time_module
        from unittest import mock

        from core import page_cache
        from core.page_cache import COUNT_FREE_RESPONSE_ATTR

        first = self.client.get(self.cohort_url())
        self.assertEqual(first.status_code, 200)
        self.assertTrue(getattr(first, COUNT_FREE_RESPONSE_ATTR, False))
        with mock.patch.object(
            page_cache, "store_response", wraps=page_cache.store_response
        ) as store:
            reset_page_cache_state()
            self.client.get(self.cohort_url())
        self.assertEqual(store.call_args.kwargs["ttl"], page_cache.RELEASE_STABLE_PAGE_TTL_SECONDS)
        now = time_module.time()
        with mock.patch("core.page_cache.time.time", return_value=now):
            self.client.get(self.cohort_url())
        with mock.patch("core.page_cache.time.time", return_value=now + 400):
            page_cache.mark_public_counts_changed()
            response = self.client.get(self.cohort_url())
        self.assertEqual(response.headers.get("X-Page-Cache"), "HIT")


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class SignedInCohortPageCostTests(CohortWorld):
    """A signed-in learner's cohort page reads the learner's rows from the shared value.

    The cohort's public half is shared-cached; the learner's half is one
    shared per-learner value (``courses.services.learner_state``), built once
    and read with no per-learner statement on a warm render.  The invite link
    is only read while "Your first steps" shows, the registration count only
    beside the registration button (a learner who is already in pays for
    neither), and the peer-review counts only for cohorts with a project in
    peer review -- the invitee count moves on other learners' writes, so it
    stays a live aggregate while the setup shows.
    """

    #: Warm render budget, app statements only (the two page-cache table reads
    #: are production Redis round trips, not statements there).
    COHORT_BUDGET = 5

    def setUp(self) -> None:
        super().setUp()
        from courses.models import CourseRegistration, RegistrationCampaign
        from courses.services.invite_links import invite_code_for

        self.campaign = RegistrationCampaign.objects.create(
            slug="cost-camp",
            title="Cost Camp",
            current_course=self.cohort,
            is_active=True,
        )
        self.learner = self.enrollments[0].student
        CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.cohort,
            user=self.learner,
            email=self.learner.email,
            email_normalized=self.learner.email.lower(),
            name="Cost Learner",
            country="Germany",
            role=CourseRegistration.Role.DATA_ENGINEER,
            email_confirmed=True,
            email_confirmation_confirmed_at=timezone.now(),
        )
        invite_code_for(self.learner)
        self.client.force_login(self.learner)

    def cohort_url(self) -> str:
        return reverse(
            "cohort",
            kwargs={"course_slug": self.family.slug, "cohort_identifier": self.cohort.identifier},
        )

    def test_done_state_cohort_page_reads_viewer_rows_once(self) -> None:
        self.assertEqual(self.client.get(self.cohort_url()).status_code, 200)
        self.assertEqual(self.client.get(self.cohort_url()).status_code, 200)
        with (
            CaptureQueriesContext(connection) as captured,
            count_cache_calls() as calls,
        ):
            response = self.client.get(self.cohort_url())
        self.assertEqual(response.status_code, 200)
        sql = _sql(captured)
        viewer_reads = [
            s
            for s in sql
            if 'FROM "courses_courseregistration"' in s
            and 'ORDER BY "courses_courseregistration"."updated_at"' in s
        ]
        enrollment_reads = [s for s in sql if 'FROM "courses_enrollment"' in s]
        code_reads = [s for s in sql if 'FROM "courses_invitecode"' in s]
        count_reads = [
            s for s in sql if 'FROM "courses_courseregistration"' in s and "COUNT(DISTINCT" in s
        ]
        # The learner's own rows come from the shared value: no per-learner
        # table is read on a warm render.  The invite count and the review
        # counts move on other learners' writes, so they stay live queries.
        self.assertEqual(viewer_reads, [], sql)
        self.assertEqual(enrollment_reads, [], sql)
        self.assertEqual(code_reads, [], sql)
        self.assertLessEqual(len(count_reads), 1, sql)
        # No standalone family load: the snapshots already join the family.
        self.assertFalse([s for s in sql if 'FROM "courses_course_family"' in s], sql)
        # A signed-in cohort GET never writes: any data-changing statement
        # would route the rest of the render to the primary and pin the
        # learner's next requests there (``core.db_router``).
        from core.db_router import _is_write_sql

        self.assertEqual([s for s in sql if _is_write_sql(s)], [], sql)
        self.assertLessEqual(len(_app_queries(captured)), self.COHORT_BUDGET, sql)
        self.assertLessEqual(calls.total, 6, calls)

    def test_enrolled_learner_reads_no_registration_count(self) -> None:
        """The count is social proof beside the Register button, never beside a learner's way in."""

        self.assertEqual(self.client.get(self.cohort_url()).status_code, 200)
        response = self.client.get(self.cohort_url())
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["signup_count"])
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.cohort_url())
        sql = _sql(captured)
        plain_counts = [
            s
            for s in sql
            if "COUNT" in s and 'FROM "courses_courseregistration"' in s and "referred_by" not in s
        ]
        self.assertEqual(plain_counts, [], sql)

    def test_dismissed_setup_skips_the_invite_reads(self) -> None:
        """No setup list, no invite link: the code and its count stay unread."""

        self.learner.home_dismissals = {"course_setup_dismissed": True}
        self.learner.save(update_fields=["home_dismissals"])
        self.assertEqual(self.client.get(self.cohort_url()).status_code, 200)
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.cohort_url())
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["invite_link"])
        self.assertIsNone(response.context["cohort_setup"])
        sql = _sql(captured)
        self.assertEqual([s for s in sql if 'FROM "courses_invitecode"' in s], [], sql)
        self.assertEqual([s for s in sql if "COUNT(DISTINCT" in s and "referred_by" in s], [], sql)

    def test_finished_setup_skips_the_invite_reads(self) -> None:
        """Every step done hides the list, and the invite link with it."""

        self.learner.home_dismissals = {
            "getting_started_skip_slack": True,
            "course_setup_youtube_done": True,
            "course_setup_share_done": True,
        }
        self.learner.save(update_fields=["home_dismissals"])
        self.assertEqual(self.client.get(self.cohort_url()).status_code, 200)
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.cohort_url())
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["invite_link"])
        self.assertIsNone(response.context["cohort_setup"])
        sql = _sql(captured)
        self.assertEqual([s for s in sql if 'FROM "courses_invitecode"' in s], [], sql)

    def test_project_submissions_skip_the_reviewers_join_outside_peer_review(self) -> None:
        """The reviewers aggregate only decides the peer-review badge."""

        self.assertEqual(self.client.get(self.cohort_url()).status_code, 200)
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.cohort_url())
        self.assertEqual(response.status_code, 200)
        sql = _sql(captured)
        submission_reads = [s for s in sql if 'FROM "courses_projectsubmission"' in s]
        # The learner's submissions come from the shared value (no statement),
        # and with no project in peer review no reviewers join runs either.
        self.assertEqual(submission_reads, [], sql)
        # Badges still resolve without the annotation.
        projects = response.context["projects"]
        self.assertTrue(projects)
        for project in projects:
            self.assertTrue(project.badge_state_name)

    def test_peer_review_project_still_counts_reviews(self) -> None:
        """A project in peer review keeps the reviewers join and its badge."""

        from courses.models.project import ProjectState

        project = Project.objects.create(
            course=self.cohort,
            slug="pr-project",
            title="PR Project",
            submission_due_date=timezone.now() - timedelta(days=1),
            peer_review_due_date=timezone.now() + timedelta(days=7),
            state=ProjectState.PEER_REVIEWING.value,
        )
        ProjectSubmission.objects.create(
            project=project,
            student=self.learner,
            enrollment=self.enrollments[0],
            github_link="https://github.com/example/pr",
            commit_id="b" * 7,
        )
        self.assertEqual(self.client.get(self.cohort_url()).status_code, 200)
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.cohort_url())
        self.assertEqual(response.status_code, 200)
        sql = _sql(captured)
        submission_reads = [s for s in sql if 'FROM "courses_projectsubmission"' in s]
        self.assertEqual(len(submission_reads), 1, sql)
        self.assertIn("peerreview", submission_reads[0])
        row = next(p for p in response.context["projects"] if p.pk == project.pk)
        self.assertEqual(row.badge_state_name, "Review")

    def test_workspace_and_edition_links_come_precomputed(self) -> None:
        """The tabs and the editions row render plain strings, not a {% url %} tag each."""

        response = self.client.get(self.cohort_url())
        self.assertEqual(response.status_code, 200)
        for key in (
            "cohort_leaderboard_url",
            "cohort_referrals_url",
            "cohort_dashboard_url",
            "cohort_enrollment_url",
            "cohort_calendar_url",
            "project_submissions_url",
        ):
            self.assertTrue(response.context[key].startswith("/"), key)
        family_slug = self.family.slug
        identifier = self.cohort.identifier
        self.assertEqual(
            response.context["cohort_leaderboard_url"],
            f"/courses/{family_slug}/{identifier}/leaderboard",
        )
        self.assertEqual(
            response.context["cohort_calendar_url"],
            f"/courses/{family_slug}/{identifier}/calendar.ics",
        )
        for edition in response.context["course_editions"]:
            self.assertEqual(
                edition.cohort_page_url,
                f"/courses/{family_slug}/{edition.identifier}",
            )
        self.assertContains(
            response,
            f'href="/courses/{family_slug}/{identifier}/leaderboard"',
        )

    def test_shared_flow_reuses_public_urls_and_keeps_each_learners_homework(self) -> None:
        from courses.models.cohort import CurriculumFormat
        from courses.models.shared_curriculum import (
            CohortSharedModule,
            SharedCurriculum,
            SharedModule,
        )

        self.cohort.curriculum_format = CurriculumFormat.SHARED
        self.cohort.save(update_fields=["curriculum_format"])
        curriculum = SharedCurriculum.objects.create(course=self.family)
        module = SharedModule.objects.create(
            curriculum=curriculum, slug="sample-module", title="Sample module", position=1
        )
        CohortSharedModule.objects.create(
            cohort=self.cohort,
            shared_module=module,
            terminal_homework=self.homeworks[0],
            position=1,
        )

        first = self.client.get(self.cohort_url())
        self.assertEqual(first.status_code, 200)
        first_flow = first.context["curriculum_flow"][0]
        self.assertEqual(first_flow.homework.score, 0)

        self.client.force_login(self.enrollments[1].student)
        with mock.patch("courses.views.course_page_context.build_curriculum_flow") as build_flow:
            second = self.client.get(self.cohort_url())

        build_flow.assert_not_called()
        self.assertEqual(second.status_code, 200)
        second_flow = second.context["curriculum_flow"][0]
        self.assertEqual(second_flow.url, first_flow.url)
        self.assertIs(second_flow.homework, second.context["homeworks"][0])
        self.assertEqual(second_flow.homework.score, 1)
