from django.urls import reverse

from .project_list_view_base import ProjectListViewTestBase


class ProjectListViewTests(ProjectListViewTestBase):
    def test_list_view_authenticated_no_submission(self):
        self.submission.delete()

        response = self.get_project_list_response(login=True)

        self.assert_project_list_response(response)
        self.assertFalse(response.context["has_submission"])
        self.assert_add_to_evaluation_visible(response)
        self.assertNotContains(response, "Other submissions")

    def test_list_view_authenticated_with_submission(self):
        self.peer_review.delete()

        response = self.get_project_list_response(login=True)

        self.assert_project_list_response(response)
        self.assertTrue(response.context["has_submission"])
        self.assert_add_to_evaluation_visible(response)


class ProjectListLinkViewTests(ProjectListViewTestBase):
    def test_project_list_links_student_to_repository(self):
        response = self.get_project_list_response()

        self.assertEqual(response.status_code, 200)
        leaderboard_url = reverse(
            "cohort_leaderboard_score_breakdown",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
                "enrollment_id": self.enrollment.id,
            },
        )
        self.assertContains(response, leaderboard_url)
        self.assertContains(response, self.submission.github_link)
        self.assertContains(response, 'target="_blank" rel="noopener noreferrer"')
        submissions_url = (
            reverse("all_projects")
            + f"?course={self.course.course.slug}&amp;cohort={self.course.identifier}"
        )
        self.assertContains(response, submissions_url)


class ProjectListSpeedBudgetTests(ProjectListViewTestBase):
    """Query, cache-call and render budgets for the assignment list (speed intake).

    The list renders up to 25 rows a page; every per-row query or reverse
    multiplies by 25.  Vote and review counts ride one correlated subquery
    each (no join fan-out, no GROUP BY), the two vote reads share one query,
    and the per-row author/eval links are literal paths (no reverse each).
    """

    def test_anonymous_list_has_no_row_fanout(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as captured:
            response = self.get_project_list_response()
        self.assert_project_list_response(response)
        sql = [query["sql"] for query in captured.captured_queries]
        # One row query, however many rows the page holds: counts ride
        # correlated per-row subqueries (``GROUP BY U0...`` inside), so the
        # outer assignment query never groups its rows.
        row_reads = [s for s in sql if 'AS "vote_count"' in s]
        self.assertEqual(len(row_reads), 1, sql)
        self.assertFalse(any('GROUP BY "courses_projectsubmission"' in s for s in sql), sql)
        self.assertLessEqual(len(captured), 12, sql)

    def test_list_author_link_matches_reverse_without_reversing(self):
        self.submission.delete()
        response = self.get_project_list_response(login=True)
        self.assert_project_list_response(response)
        leaderboard_url = reverse(
            "cohort_leaderboard_score_breakdown",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
                "enrollment_id": self.other_enrollment.id,
            },
        )
        self.assertContains(response, leaderboard_url)
        eval_add_url = reverse(
            "cohort_projects_eval_add",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
                "project_slug": self.project.slug,
                "submission_id": self.other_submission.id,
            },
        )
        self.assertContains(response, eval_add_url)

    def test_authenticated_list_reads_votes_once(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from test_support.cache_calls import count_cache_calls

        self.get_project_list_response(login=True)
        with CaptureQueriesContext(connection) as captured, count_cache_calls() as calls:
            response = self.client.get(self.project_list_url())
        self.assert_project_list_response(response)
        sql = [query["sql"] for query in captured.captured_queries]
        vote_reads = [s for s in sql if '"courses_projectvote" INNER JOIN' in s]
        # Voted ids and per-project counts derive from the same pairs.
        self.assertEqual(len(vote_reads), 1, sql)
        self.assertLessEqual(len(captured), 20, sql)
        self.assertLessEqual(calls.total, 8, calls)

    def test_authenticated_list_skips_peer_reviews_without_submission_and_limits_page_sql(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self.submission.delete()
        self.get_project_list_response(login=True)

        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.project_list_url())

        self.assert_project_list_response(response)
        sql = [query["sql"] for query in captured.captured_queries]
        # No own submission -> no top-level PeerReview viewer lookup query.
        peer_review_reads = [s for s in sql if s.startswith('SELECT "courses_peerreview"')]
        self.assertEqual(len(peer_review_reads), 0, sql)
        # Paginated in SQL with LIMIT 25.
        row_reads = [s for s in sql if 'AS "vote_count"' in s]
        self.assertEqual(len(row_reads), 1, sql)
        self.assertIn("LIMIT 25", row_reads[0], row_reads[0])
