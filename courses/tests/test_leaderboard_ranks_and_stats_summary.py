"""Leaderboard positions, empty states and statistics summaries (UX audit 2026-12-09).

- the homework statistics summary counts the same submissions its question
  breakdown reads, even when a stored summary row was written before they
  arrived (ML Zoomcamp 2026 hw01 said "0 submissions" over "969 / 969");
- a leaderboard before the first score shows an empty state, never "None";
- equal scores share a position (1, 2, 2, 4) and hidden records leave no gap;
- the dashboard's empty state links to the cohort page, and a self-paced
  cohort says what it is;
- a student's record hides a zero FAQ bonus and labels pasted links readably.
"""

import re
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags

from courses.leaderboard import update_leaderboard
from courses.leaderboard_ranking import competition_ranks, rank_among
from courses.models import (
    Answer,
    AnswerTypes,
    Cohort,
    Enrollment,
    Homework,
    HomeworkState,
    HomeworkStatistics,
    Question,
    QuestionTypes,
    Submission,
)
from courses.models.cohort import DeliveryMode
from courses.templatetags.custom_filters import link_label, thousands
from courses.tests.course_leaderboard_base import CourseLeaderboardViewTestBase

User = get_user_model()


def _text(response):
    return " ".join(strip_tags(response.content.decode()).split())


class CompetitionRankTests(TestCase):
    def test_ties_share_a_position_and_the_next_score_skips(self):
        self.assertEqual(competition_ranks([10, 9, 9, 7]), [1, 2, 2, 4])
        self.assertEqual(competition_ranks([66, 66, 62]), [1, 1, 3])

    def test_no_positions_before_any_score(self):
        self.assertEqual(competition_ranks([0, 0, None]), [None, None, None])
        self.assertIsNone(rank_among(5, [0, 0]))

    def test_rank_among_uses_the_same_rule(self):
        self.assertEqual(rank_among(9, [10, 9, 9, 7]), 2)
        self.assertEqual(rank_among(8, [10, 9, 9, 7]), 4)


class LeaderboardFixture(TestCase):
    def setUp(self):
        cache.clear()
        self.course = Cohort.objects.create(slug="rank-course", title="Rank Course 2026")
        self.homework = Homework.objects.create(
            course=self.course,
            slug="hw1",
            title="Homework 1",
            due_date=timezone.now() - timedelta(days=1),
            state=HomeworkState.SCORED.value,
        )

    def enroll(self, name, score=None, *, visible=True):
        user = User.objects.create_user(username=name, email=f"{name}@example.com")
        enrollment = Enrollment.objects.create(
            student=user,
            course=self.course,
            display_name=name,
            display_on_leaderboard=visible,
        )
        if score is not None:
            Submission.objects.create(
                homework=self.homework,
                student=user,
                enrollment=enrollment,
                total_score=score,
            )
        return enrollment

    def leaderboard(self):
        url = reverse(
            "cohort_leaderboard",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
            },
        )
        return self.client.get(url)

    def ranks_on_page(self, response):
        content = response.content.decode()
        return re.findall(r'<span class="sr-only">Position</span>\s*(\S+)\s*</p>', content)


class LeaderboardRankTests(LeaderboardFixture):
    def test_ties_share_a_position_and_hidden_records_leave_no_gap(self):
        self.enroll("first", 85)
        self.enroll("tie-a", 66)
        self.enroll("tie-b", 66)
        hidden = self.enroll("hidden", 64, visible=False)
        self.enroll("next", 62)
        update_leaderboard(self.course)

        response = self.leaderboard()

        self.assertEqual(self.ranks_on_page(response), ["1", "2", "2", "4"])
        self.assertNotContains(response, "None")
        positions = dict(
            Enrollment.objects.filter(course=self.course).values_list(
                "display_name", "position_on_leaderboard"
            )
        )
        self.assertEqual(
            positions,
            {"first": 1, "tie-a": 2, "tie-b": 2, "next": 4, "hidden": 4},
        )
        hidden.refresh_from_db()
        self.assertEqual(hidden.position_on_leaderboard, 4)

    def test_late_enrollment_gets_a_position_not_none(self):
        self.enroll("scored", 10)
        update_leaderboard(self.course)
        self.enroll("late")

        response = self.leaderboard()

        self.assertEqual(self.ranks_on_page(response), ["1", "2"])
        self.assertNotContains(response, "None")

    def test_your_record_position_matches_the_row(self):
        self.enroll("first", 85)
        self.enroll("tie-a", 66)
        me = self.enroll("me", 66)
        update_leaderboard(self.course)
        self.client.force_login(me.student)

        response = self.leaderboard()

        self.assertContains(response, "Position: 2")


class LeaderboardEmptyStateTests(LeaderboardFixture):
    def test_preregistered_cohort_shows_the_empty_state(self):
        for index in range(3):
            self.enroll(f"pre-{index}")
        me = self.enroll("me")
        self.client.force_login(me.student)

        response = self.leaderboard()

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "The leaderboard starts after the first homework is scored.")
        self.assertEqual(self.ranks_on_page(response), [])
        self.assertNotIn("None", _text(response))
        self.assertNotContains(response, "Position:")

    def test_preregistered_cohort_after_a_ranking_run_still_empty(self):
        for index in range(3):
            self.enroll(f"pre-{index}")
        update_leaderboard(self.course)

        response = self.leaderboard()

        self.assertContains(response, "The leaderboard starts after the first homework is scored.")
        self.assertNotIn("None", _text(response))


class HomeworkStatisticsSummaryTests(TestCase):
    def setUp(self):
        self.course = Cohort.objects.create(slug="stats-course", title="Stats Course 2026")
        self.homework = Homework.objects.create(
            course=self.course,
            slug="hw01",
            title="Homework 1",
            due_date=timezone.now() - timedelta(days=1),
            state=HomeworkState.SCORED.value,
        )
        self.question = Question.objects.create(
            homework=self.homework,
            text="Pick one",
            question_type=QuestionTypes.MULTIPLE_CHOICE.value,
            answer_type=AnswerTypes.ANY.value,
            possible_answers="A\nB",
            correct_answer="1",
            scores_for_correct_answer=1,
        )

    def submit(self, index, score):
        user = User.objects.create_user(username=f"s{index}", email=f"s{index}@example.com")
        enrollment = Enrollment.objects.create(student=user, course=self.course)
        submission = Submission.objects.create(
            homework=self.homework,
            student=user,
            enrollment=enrollment,
            questions_score=score,
            total_score=score,
        )
        Answer.objects.create(
            submission=submission,
            question=self.question,
            answer_text="1",
            is_correct=True,
        )

    def test_stale_summary_row_is_recomputed_from_the_breakdowns_submissions(self):
        # The summary row was written while the homework had no submissions
        # (the state prod hw01 was in); the submissions arrived afterwards.
        HomeworkStatistics.objects.create(homework=self.homework, total_submissions=0)
        for index in range(4):
            self.submit(index, 1)

        url = reverse(
            "cohort_homework_statistics",
            args=[self.course.course.slug, self.course.identifier, self.homework.slug],
        )
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        stats = response.context["stats"]
        question_stats = response.context["question_stats"]
        self.assertEqual(stats.total_submissions, 4)
        self.assertEqual(question_stats[0].total, stats.total_submissions)
        self.assertEqual(stats.median_total_score, 1)
        text = _text(response)
        self.assertIn("4 submissions", text)
        self.assertIn("4 / 4 correct", text)
        self.assertNotIn("Distribution of scores and reported study time", text)


class DashboardEmptyStateLinkTests(TestCase):
    def dashboard(self, course):
        url = reverse(
            "cohort_dashboard",
            kwargs={
                "course_slug": course.course.slug,
                "cohort_identifier": course.identifier,
            },
        )
        return self.client.get(url)

    def test_empty_state_links_to_the_cohort_page(self):
        course = Cohort.objects.create(slug="upcoming-course", title="Upcoming Course 2027")

        response = self.dashboard(course)

        content = response.content.decode()
        self.assertNotIn('href=""', content)
        cohort_url = reverse("cohort", args=[course.course.slug, course.identifier])
        self.assertIn(
            f'<a class="band-link" href="{cohort_url}">Go to the cohort page →</a>',
            content,
        )

    def test_self_paced_dashboard_says_it_is_self_paced(self):
        course = Cohort.objects.create(
            slug="self-paced-course",
            title="Self Course (self-paced)",
            delivery_mode=DeliveryMode.SELF_PACED.value,
        )

        response = self.dashboard(course)

        text = _text(response)
        self.assertNotIn('href=""', response.content.decode())
        self.assertIn("self-paced", text)
        self.assertNotIn("in progress", text)
        self.assertNotIn("people registered", text)
        self.assertIn("Go to the course page →", text)


class CountFormattingTests(TestCase):
    def test_people_counts_use_thousands_separators(self):
        self.assertEqual(thousands(19668), "19,668")


class LinkLabelTests(TestCase):
    def test_label_is_host_and_path(self):
        self.assertEqual(
            link_label("https://www.linkedin.com/posts/jane_mlzoomcamp-7123/"),
            "linkedin.com/posts/jane_mlzoomcamp-7123",
        )

    def test_long_label_is_shortened(self):
        label = link_label("https://example.com/" + "a" * 200)
        self.assertLessEqual(len(label), 48)
        self.assertTrue(label.endswith("…"))


class ScoreBreakdownReadabilityTests(CourseLeaderboardViewTestBase):
    def test_zero_faq_bonus_is_hidden_and_links_read_as_host_and_path(self):
        self.submission1.questions_score = 7
        self.submission1.faq_score = 0
        self.submission1.learning_in_public_score = 1
        self.submission1.total_score = 8
        self.submission1.learning_in_public_links = [
            "https://www.linkedin.com/posts/learner_mlzoomcamp-activity-1/",
        ]
        self.submission1.save()

        response = self.client.get(self.leaderboard_score_breakdown_url())

        text = _text(response)
        self.assertIn("Score: 8 = 7 (questions) + 1 (learning in public)", text)
        self.assertNotIn("+ 0 (FAQ)", text)
        self.assertContains(
            response,
            ">linkedin.com/posts/learner_mlzoomcamp-activity-1</a>",
        )


class StaleLeaderboardCacheTests(LeaderboardFixture):
    def test_rows_cached_with_the_old_numbering_are_rebuilt(self):
        first = self.enroll("first", 85)
        tie_a = self.enroll("tie-a", 66)
        tie_b = self.enroll("tie-b", 66)
        update_leaderboard(self.course)
        # The shape the previous build cached: one position per row, ties
        # numbered apart.
        stale = [
            {
                "id": e.id,
                "display_name": e.display_name,
                "total_score": score,
                "position_on_leaderboard": position,
                "passed_projects": [],
            }
            for e, score, position in ((first, 85, 1), (tie_a, 66, 2), (tie_b, 66, 3))
        ]
        cache.set(f"leaderboard:{self.course.id}", stale, 3600)

        response = self.leaderboard()

        self.assertEqual(self.ranks_on_page(response), ["1", "2", "2"])
