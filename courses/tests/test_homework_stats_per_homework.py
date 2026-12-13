"""Homework statistics: aggregated in SQL, fresh per homework (intake 8885c3d4).

Production, 10 Dec 2026: an anonymous stats page miss took 77 ms of CPU at
the median (968 ms when the host was slow), because ``homework_question_stats``
loaded every ``Answer`` of the homework as a model instance; and 3 of about 50
views were page-cache hits, because one site-wide generation -- replaced by
any homework, question or statistics write, the 10-minute backfill's own
included -- and the ``courses`` page family (every learner submission) both
dropped every stats page.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from django.db import connection
from django.db.models.signals import post_init
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from content.tests.test_public_page_query_budgets import _drop_process_caches
from core.page_cache import reset_page_cache_state
from core.ttl_cache import clear_all_ttl_caches
from courses.assignment_statistics import backfill_homework_statistics
from courses.homework_question_stats import homework_question_stats
from courses.models import Answer, Enrollment, Homework, HomeworkState, Question, Submission, User
from courses.models.homework import HomeworkStatistics
from courses.tests.homework_view_base import HomeworkDetailViewTestBase
from courses.tests.test_homework_project_page_reads import _app_queries, primary_routing
from courses.versioned_cache import HOMEWORK_STATS_PAGE_CACHE
from courses.views.homework_answer_formatting import extract_selected_option_indexes

LEARNERS = 240
FREE_FORM_VALUES = ("42", " 42 ", "forty-two", "", "7", "42.0")


def _row_by_row_reference(homework: Homework) -> list[tuple[Any, ...]]:
    """The numbers the page showed before: every Answer counted in Python."""

    result = []
    for question in Question.objects.filter(homework=homework).order_by("id"):
        answers = list(Answer.objects.filter(question=question).order_by("id"))
        total = len(answers)
        correct = sum(1 for answer in answers if answer.is_correct)
        if question.has_choice_answers():
            counter: Counter = Counter()
            for answer in answers:
                for index in extract_selected_option_indexes(answer.answer_text):
                    counter[index] += 1
            options = [
                (
                    index,
                    counter.get(index, 0),
                    round(counter.get(index, 0) / total * 100, 1) if total else 0.0,
                )
                for index in range(1, len(question.get_possible_answers()) + 1)
            ]
            values = None
        else:
            options = None
            texts: Counter = Counter()
            for answer in answers:
                text = (answer.answer_text or "").strip()
                if text:
                    texts[text] += 1
            values = texts.most_common()
        pct = round(correct / total * 100, 1) if total else None
        result.append((question.pk, total, correct, pct, options, values))
    return result


def _shown(homework: Homework) -> list[tuple[Any, ...]]:
    return [
        (
            stat.question_id,
            stat.total,
            stat.correct,
            stat.pct_correct,
            [(option.index, option.count, option.pct) for option in stat.choice_options]
            if stat.choice_options is not None
            else None,
            stat.free_form_values,
        )
        for stat in homework_question_stats(homework)
    ]


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class HomeworkStatsPerHomeworkTests(HomeworkDetailViewTestBase):
    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()
        self.addCleanup(reset_page_cache_state)
        clear_all_ttl_caches()
        self.homework.state = HomeworkState.SCORED.value
        self.homework.save()
        self.other = Homework.objects.create(
            course=self.course,
            title="Other Homework",
            description="Another one",
            due_date=self.homework.due_date,
            state=HomeworkState.SCORED.value,
            slug="other-homework",
        )
        self.other_question = Question.objects.create(
            homework=self.other, text="Other question?", question_type="FF", answer_type="ANY"
        )
        answers = []
        for index in range(LEARNERS):
            learner = User.objects.create_user(username=f"stats-learner-{index}", password="x")
            enrollment = Enrollment.objects.create(student=learner, course=self.course)
            submission = Submission.objects.create(
                homework=self.homework, student=learner, enrollment=enrollment
            )
            choice = str(1 + index % 3)
            answers.append(
                Answer(
                    submission=submission,
                    question=self.question1,
                    answer_text=choice,
                    is_correct=choice == "1",
                )
            )
            value = FREE_FORM_VALUES[index % len(FREE_FORM_VALUES)]
            answers.append(
                Answer(
                    submission=submission,
                    question=self.question2,
                    answer_text=value,
                    is_correct=value.strip() == "42",
                )
            )
            picked = ("1,2", "2,4", "1,2,4", "3")[index % 4]
            answers.append(
                Answer(
                    submission=submission,
                    question=self.question3,
                    answer_text=picked,
                    is_correct=picked == "1,2,4",
                )
            )
            other_submission = Submission.objects.create(
                homework=self.other, student=learner, enrollment=enrollment
            )
            answers.append(
                Answer(submission=other_submission, question=self.other_question, answer_text="x")
            )
        Answer.objects.bulk_create(answers)
        backfill_homework_statistics()

    def stats_url(self, homework: Homework | None = None) -> str:
        homework = homework or self.homework
        return reverse(
            "cohort_homework_statistics",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
                "homework_slug": homework.slug,
            },
        )

    def test_sql_aggregation_shows_the_same_numbers_as_counting_every_row(self) -> None:
        self.assertEqual(_shown(self.homework), _row_by_row_reference(self.homework))
        free_form = next(
            stat
            for stat in homework_question_stats(self.homework)
            if stat.question_id == self.question2.pk
        )
        assert free_form.free_form_values is not None
        self.assertEqual(free_form.free_form_values[0], ("42", 80))

    def test_a_miss_runs_at_most_four_statements_and_loads_no_answer_row(self) -> None:
        # A page-cache miss with shared catalogue and site chrome already warm.
        # The budgets below measure the synchronous render path (intake
        # 60469e10 serves the stale copy to visitors while the worker
        # re-renders), so the post-bump read bypasses the stale serve.
        from core.page_cache import force_sync_render

        self.client.get(self.stats_url())
        HOMEWORK_STATS_PAGE_CACHE.bump(self.homework.pk)
        loaded: list[Any] = []

        def count(sender: Any, instance: Any, **kwargs: Any) -> None:
            loaded.append(instance)

        post_init.connect(count, sender=Answer, weak=False)
        self.addCleanup(post_init.disconnect, count, sender=Answer)
        with (
            primary_routing() as primary,
            CaptureQueriesContext(connection) as captured,
            force_sync_render(),
        ):
            response = self.client.get(self.stats_url())

        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response.headers.get("X-Page-Cache"), "HIT")
        queries = _app_queries(captured)
        self.assertLessEqual(len(queries), 4, "\n".join(sql[:160] for sql in queries))
        self.assertEqual([sql for sql in queries if '"courses_course"' in sql], [])
        self.assertEqual(loaded, [])
        self.assertEqual(primary, [])
        answer_reads = [sql for sql in queries if '"courses_answer"' in sql]
        self.assertEqual(answer_reads, [])
        self.assertEqual(response.context["stats"].total_submissions, LEARNERS)
        self.assertEqual(response.context["question_stats"][0].total, LEARNERS)
        self.assertEqual(response.context["question_stats"][0].correct, 80)

    def test_worker_backfills_preexisting_summary_and_rescoring_replaces_groups(self) -> None:
        from core.page_cache import force_sync_render
        from core.public_page_refresh import refresh_stale_pending
        from courses.assignment_statistics import calculate_homework_statistics

        HomeworkStatistics.objects.filter(homework=self.homework).update(answer_groups=None)
        self.assertEqual(backfill_homework_statistics(), 1)
        self.assertEqual(backfill_homework_statistics(), 0)
        self._store_both()
        Answer.objects.filter(question=self.question1).update(is_correct=True)

        with self.captureOnCommitCallbacks(execute=True):
            calculate_homework_statistics(self.homework, force=True)

        stale = self.client.get(self.stats_url())
        self.assertEqual(stale.headers.get("X-Page-Cache"), "STALE")
        with force_sync_render():
            response = self.client.get(self.stats_url())
        self.assertEqual(response.context["question_stats"][0].correct, LEARNERS)
        self.assertEqual(refresh_stale_pending().refreshed, 1)
        self.assertTrue(self._stored(self.other))

    def _stored(self, homework: Homework) -> bool:
        return self.client.get(self.stats_url(homework)).headers.get("X-Page-Cache") == "HIT"

    def _store_both(self) -> None:
        for homework in (self.homework, self.other):
            self.client.get(self.stats_url(homework))
            self.assertTrue(self._stored(homework))

    def test_writes_to_one_homework_leave_the_other_stats_page_stored(self) -> None:
        from core.public_page_refresh import refresh_stale_pending

        self._store_both()

        with self.captureOnCommitCallbacks(execute=True):
            self.other.title = "Other Homework, renamed"
            self.other.save()
            self.other_question.text = "Other question, reworded?"
            self.other_question.save()
            HomeworkStatistics.objects.get(homework=self.other).save()
            # A learner's write elsewhere in the courses app (the page family).
            Submission.objects.filter(homework=self.other).first().save()  # type: ignore[union-attr]

        self.assertTrue(self._stored(self.homework))
        self.assertFalse(self._stored(self.other))
        # The other page's dependency moved: the next request is served stale
        # while the worker re-renders it (intake 60469e10).
        stale = self.client.get(self.stats_url(self.other))
        self.assertEqual(stale.headers.get("X-Page-Cache"), "STALE")
        self.assertEqual(refresh_stale_pending().refreshed, 1)
        fresh = self.client.get(self.stats_url(self.other))
        self.assertEqual(fresh.headers.get("X-Page-Cache"), "HIT")
        self.assertContains(fresh, "Other question, reworded?")

    def test_the_backfill_storing_another_row_leaves_this_page_stored(self) -> None:
        HomeworkStatistics.objects.filter(homework=self.other).delete()
        self._store_both()

        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(backfill_homework_statistics(), 1)

        self.assertTrue(self._stored(self.homework))
        self.assertFalse(self._stored(self.other))

    def test_a_rescored_statistics_row_refreshes_its_page(self) -> None:
        from core.page_cache import force_sync_render
        from core.public_page_refresh import refresh_stale_pending

        self._store_both()
        stats = HomeworkStatistics.objects.get(homework=self.homework)
        stats.median_total_score = 9.5

        with self.captureOnCommitCallbacks(execute=True):
            stats.save()

        stale = self.client.get(self.stats_url())
        self.assertEqual(stale.headers.get("X-Page-Cache"), "STALE")
        with force_sync_render():
            response = self.client.get(self.stats_url())
        self.assertEqual(response.context["stats"].median_total_score, 9.5)
        self.assertEqual(refresh_stale_pending().refreshed, 1)
        self.assertTrue(self._stored(self.other))

    def test_a_stale_row_serves_the_stored_snapshot_without_recomputing(self) -> None:
        # Submissions arriving after the backfill stored the row must not
        # trigger a full recompute on every page miss: the stored row is
        # already a self-consistent snapshot (its header totals match its
        # answer groups over the same submissions), and the worker refreshes
        # it within minutes anyway. Recomputing aggregates over thousands of
        # submissions on every miss cost ~200 ms of database time in
        # production and threw the result away.
        from core.page_cache import force_sync_render

        stored = HomeworkStatistics.objects.get(homework=self.homework)
        stored_total = stored.total_submissions
        late_learner = User.objects.create_user(username="stats-late-learner", password="x")
        late_enrollment = Enrollment.objects.create(student=late_learner, course=self.course)
        Submission.objects.create(
            homework=self.homework, student=late_learner, enrollment=late_enrollment
        )
        HOMEWORK_STATS_PAGE_CACHE.bump(self.homework.pk)
        with (
            primary_routing() as primary,
            CaptureQueriesContext(connection) as captured,
            force_sync_render(),
        ):
            response = self.client.get(self.stats_url())

        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(response.context["stats"].total_submissions, stored_total)
        queries = _app_queries(captured)
        self.assertEqual([sql for sql in queries if '"courses_answer"' in sql], [])
        self.assertEqual([sql for sql in queries if '"courses_submission"' in sql], [])
        self.assertEqual(primary, [])

    def test_cached_stats_entry_strips_transient_answer_groups_and_batches_default_reads(
        self,
    ) -> None:
        from unittest import mock

        from django.core.cache import caches

        from courses.views.homework_statistics import homework_stats_page_data

        self.assertEqual(self.client.get(self.stats_url()).status_code, 200)
        cached_data = homework_stats_page_data(self.homework)
        self.assertIsNone(cached_data.stats.answer_groups)
        self.assertIsNotNone(cached_data.anon_question_stats)
        self.assertIsNotNone(HomeworkStatistics.objects.get(homework=self.homework).answer_groups)

        # Simulate an anonymous page-cache miss with warm shared default entries
        # and lapsed 5 s local chrome caches (5-second worker TTL, kept 5-min id hint).
        from core import ttl_cache

        for registered in list(ttl_cache._registered_caches):
            if (
                isinstance(
                    registered,
                    (ttl_cache.MonotonicTTLCache, ttl_cache.TieredTTLCache),
                )
                and registered.ttl_seconds <= 60.0
            ):
                registered.clear()

        default_backend = caches["default"]
        original_get_many = default_backend.get_many
        default_calls: list[list[str]] = []

        def spy_get_many(keys: Any, *args: Any, **kwargs: Any) -> Any:
            default_calls.append(list(keys))
            return original_get_many(keys, *args, **kwargs)

        with (
            mock.patch("core.page_cache.lookup_candidates", return_value=None),
            mock.patch.object(default_backend, "get_many", spy_get_many),
            CaptureQueriesContext(connection) as captured,
        ):
            response = self.client.get(self.stats_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(_app_queries(captured), [])
        self.assertEqual(len(default_calls), 1, default_calls)
