import re

from django.urls import reverse

from courses.models import PeerReview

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

    def test_group_rows_span_exactly_the_table_columns(self):
        # "100%" is not a percentage: it parses as 100 columns, and under
        # ``table-layout: fixed`` each spare column took a share of the width
        # left for the Project column, which collapsed to a few pixels for
        # every signed-in learner on a desktop (found in the d3ddf544 review).
        response = self.get_project_list_response(login=True)

        self.assertContains(response, 'class="gallery-group-row"', status_code=200)
        self.assertContains(response, 'colspan="4"')
        self.assertNotContains(response, 'colspan="100%"')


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

    def test_anonymous_completed_list_batches_rubric_and_choices(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from core.ttl_cache import clear_all_ttl_caches
        from courses.models import ProjectState
        from courses.views import site_project_gallery as gallery

        self.project.state = ProjectState.COMPLETED.value
        self.project.save(update_fields=["state"])
        self.submission.project_score = 10
        self.submission.save(update_fields=["project_score"])

        # Include the announcement and navigation reads on a cold worker.
        clear_all_ttl_caches()
        with CaptureQueriesContext(connection) as cold:
            response = self.client.get(self.project_list_url())
        self.assert_project_list_response(response)
        self.assertLessEqual(len(cold), 5, cold.captured_queries)

        # With site chrome warm, a cold assignment takes three reads.
        for url in (
            self.project_list_url(),
            reverse("project_list", args=[self.course.slug, self.project.slug]),
        ):
            gallery._PROJECT_LIST_PUBLIC_CACHE.clear()
            gallery.PROJECT_LIST_ROWS_CACHE.clear()
            with CaptureQueriesContext(connection) as captured:
                response = self.client.get(url)
            self.assert_project_list_response(response)
            sql = [q["sql"] for q in captured]
            self.assertLessEqual(len(sql), 3, sql)
            self.assertTrue(
                any('AS "choice_rows"' in q and 'AS "assigned_options"' in q for q in sql)
            )
            self.assertFalse(any('AS "viewer_votes"' in q for q in sql))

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
        # The whole attributes, not substrings: both routes end as the literal
        # paths do, and a path ending in "/" still contains its route -- as a
        # 404 (intake d3ddf544).
        self.assertContains(response, f'href="{leaderboard_url}"')
        eval_add_url = reverse(
            "cohort_projects_eval_add",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
                "project_slug": self.project.slug,
                "submission_id": self.other_submission.id,
            },
        )
        self.assertContains(response, f'action="{eval_add_url}"')
        self.assertNotContains(response, f'action="{eval_add_url}/"')

    def test_rendered_review_form_action_adds_the_evaluation(self):
        # The learner's path: the "Review" form posts where the page says.
        self.submission.delete()
        response = self.get_project_list_response(login=True)

        action = re.search(r'action="([^"]*/eval/add/\d+)"', response.content.decode())

        self.assertIsNotNone(action)
        landed = self.client.post(action.group(1), follow=True)

        self.assertEqual(landed.redirect_chain[0][1], 302)
        self.assertEqual(landed.status_code, 200)
        self.assertTrue(
            PeerReview.objects.filter(
                submission_under_evaluation=self.other_submission, optional=True
            ).exists()
        )

    def test_vote_and_volunteer_rows_stay_distinct_in_one_viewer_read(self):
        from courses.models import ProjectVote
        from courses.views.project_submission_viewer import project_viewer_state

        ProjectVote.objects.create(voter=self.user, submission=self.other_submission)
        self.submission.volunteer_review_only = True
        self.submission.save(update_fields=["volunteer_review_only"])
        # One viewer query even with votes, voluntary submissions and assignments.
        with self.assertNumQueries(1):
            viewer = project_viewer_state(self.project, self.course, self.user)
        self.assertEqual(viewer.submission_count, 1)
        self.assertEqual(viewer.voted_submission_ids, {self.other_submission.pk})
        self.assertEqual(viewer.project_vote_counts, {self.project.pk: 1})
        self.assertFalse(viewer.has_submission)
        self.assertTrue(viewer.has_assigned_reviews)
        self.assertEqual(viewer.review_ids[self.other_submission.pk], self.peer_review)

    def test_viewer_does_not_inherit_someone_elses_assignment_or_vote(self):
        from courses.models import ProjectVote
        from courses.views.project_submission_viewer import project_viewer_state

        ProjectVote.objects.create(voter=self.user, submission=self.other_submission)
        with self.assertNumQueries(1):
            viewer = project_viewer_state(self.project, self.course, self.other_user)
        self.assertEqual(viewer.submission_count, 2)
        self.assertEqual(viewer.voted_submission_ids, set())
        self.assertEqual(viewer.own_submissions, {self.other_submission.pk})
        self.assertEqual(viewer.review_ids, {})
        self.assertFalse(viewer.has_assigned_reviews)

    def test_public_name_fallback_stays_private_until_opted_in(self):
        from courses.views.project_submission_listing import project_submission_row_tuples

        self.user.first_name = "VisibleOnlyByConsent"
        self.user.save(update_fields=["first_name"])
        self.enrollment.display_public_profile = False
        self.enrollment.save(update_fields=["display_public_profile"])
        with self.assertNumQueries(1):
            rows = project_submission_row_tuples(self.project)
        self.assertNotIn("VisibleOnlyByConsent", str(rows))
        self.enrollment.display_public_profile = True
        self.enrollment.save(update_fields=["display_public_profile"])
        with self.assertNumQueries(1):
            rows = project_submission_row_tuples(self.project)
        self.assertIn("VisibleOnlyByConsent", str(rows))

    def test_signed_cold_list_loads_visible_scope_and_facets_with_viewer(self):
        import pickle

        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from courses.models import ProjectState, ProjectVote
        from courses.views import site_project_gallery as gallery

        self.client.force_login(self.user)
        url = self.project_list_url()
        # Warm the global site chrome, then drop every list-specific value.
        self.client.get(url)
        for state in (ProjectState.PEER_REVIEWING, ProjectState.COMPLETED):
            self.project.state = state.value
            self.project.save(update_fields=["state"])
            self.submission.project_score = 10
            self.submission.save(update_fields=["project_score"])
            gallery._PROJECT_LIST_PUBLIC_CACHE.clear()
            with CaptureQueriesContext(connection) as captured:
                response = self.client.get(url)
            self.assert_project_list_response(response)
            sql = [q["sql"] for q in captured.captured_queries]
            self.assertLessEqual(len(sql), 5, sql)
            self.assertTrue(any('AS "choice_rows"' in q and 'AS "viewer_votes"' in q for q in sql))

        key = gallery._scope_meta_key(
            self.course.course.slug, self.course.identifier, self.project.slug
        )
        public = gallery._PROJECT_LIST_PUBLIC_CACHE.get_or_compute(
            key, lambda: self.fail("missing shared project scope")
        )
        # Pickling traverses the loaded family, cohort and criteria relations too.
        payload = pickle.dumps(public)
        for private in (b"viewer_id", b"viewer_reviews", b"viewer_votes", b"viewer_submissions"):
            self.assertNotIn(private, payload)

        ProjectVote.objects.create(voter=self.user, submission=self.other_submission)
        self.assertIn(
            self.other_submission.pk, self.client.get(url).context["voted_submission_ids"]
        )
        self.client.force_login(self.other_user)
        self.assertFalse(self.client.get(url).context["voted_submission_ids"])
        self.course.visible = False
        self.course.save(update_fields=["visible"])
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_signed_short_list_alias_preserves_scope_and_visibility(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self.client.force_login(self.user)
        self.client.get(self.project_list_url())
        url = reverse("project_list", args=[self.course.slug, self.project.slug])
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(url)
        self.assert_project_list_response(response)
        self.assertEqual(response.context["project"], self.project)
        self.assertLessEqual(len(captured), 5, captured.captured_queries)
        self.course.course.visible = False
        self.course.course.save(update_fields=["visible"])
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get(self.project_list_url()).status_code, 404)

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
        self.assertEqual(vote_reads[0].count('FROM "courses_projectvote"'), 1, sql)
        self.assertLessEqual(len(captured), 5, sql)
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
