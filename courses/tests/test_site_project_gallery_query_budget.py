"""Query budget and query shape of the site-wide project gallery.

The gallery lists thousands of submissions, 25 per page.  It used to count
votes and peer reviews with ``Count()`` over joins, which grouped the whole
gallery (every row, every selected column) before a page could be cut and
made the paginator's ``COUNT(*)`` group the same fan-out -- about two seconds
per request on production.  These tests pin the cheaper shape: a fixed number
of queries whatever the page, filter or sort, no join to the vote or review
tables, a plain count, and page rows that keep the full gallery order.
"""

from datetime import timedelta

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from courses.models import Cohort, Course, Enrollment, Project, ProjectSubmission, User
from courses.models.project import PeerReview, PeerReviewState, ProjectVote
from courses.models.project_repo_enrichment import ProjectRepoEnrichment
from courses.views.project_gallery_groups import paginate_submissions, site_project_submissions

#: Every gallery request -- any page, filter or sort -- stays within this many
#: queries.  It is the page chrome plus: facets, ordered page ids, page rows,
#: enrichment, and at most two scope lookups and one extra facet read for a
#: course+cohort selection.  Growing it needs a reason, not a bump.
GALLERY_QUERY_BUDGET = 12

PER_FAMILY_COHORT_SUBMISSIONS = 15


class GalleryDatasetTestBase(TestCase):
    """Four cohorts of passed submissions with reviews, votes and enrichment."""

    submissions: list[ProjectSubmission]

    @classmethod
    def setUpTestData(cls):
        due = timezone.now() + timedelta(days=7)
        cls.submissions = []
        start = timezone.now() - timedelta(days=400)
        for family_slug in ("de-zoomcamp", "ml-zoomcamp"):
            family = Course.objects.create(slug=family_slug, title=family_slug.title())
            for year in (2024, 2025):
                cohort = Cohort.objects.create(
                    course=family,
                    slug=f"{family_slug}-{year}",
                    identifier=str(year),
                    year=year,
                    title=f"{family.title} {year}",
                    description="",
                )
                project = Project.objects.create(
                    course=cohort,
                    slug="capstone",
                    title="Capstone",
                    submission_due_date=due,
                    peer_review_due_date=due,
                )
                for index in range(PER_FAMILY_COHORT_SUBMISSIONS):
                    cls.submissions.append(
                        cls._submission(
                            project,
                            cohort,
                            f"https://github.com/{family_slug}-{year}/repo-{index}",
                            submitted_at=start + timedelta(hours=len(cls.submissions)),
                        )
                    )
        # Reviews and votes fan out over the rows: some submitted, some still
        # assigned; a few repositories carry enrichment, one of them gone.
        for position, submission in enumerate(cls.submissions):
            reviewer = cls.submissions[(position + 1) % len(cls.submissions)]
            for state in (PeerReviewState.SUBMITTED, PeerReviewState.TO_REVIEW):
                PeerReview.objects.create(
                    submission_under_evaluation=submission,
                    reviewer=reviewer,
                    note_to_peer="",
                    state=state.value,
                )
            for voter_index in range(position % 3):
                ProjectVote.objects.create(
                    submission=submission,
                    voter=cls.submissions[
                        (position + voter_index + 2) % len(cls.submissions)
                    ].student,
                )
        for position, submission in enumerate(cls.submissions[:6]):
            repo = submission.github_link.removeprefix("https://github.com/")
            ProjectRepoEnrichment.objects.create(
                repo=repo,
                repo_lower=repo.lower(),
                is_unavailable=position == 0,
                card_summary="A pipeline",
                confidence="high",
            )

    @classmethod
    def _submission(cls, project, cohort, github_link, **fields):
        count = ProjectSubmission.objects.count()
        user = User.objects.create_user(
            username=f"budget-learner-{count}",
            email=f"budget-learner-{count}@example.com",
            password="x",
        )
        enrollment = Enrollment.objects.create(student=user, course=cohort)
        return ProjectSubmission.objects.create(
            project=project,
            student=user,
            enrollment=enrollment,
            github_link=github_link,
            passed=True,
            **fields,
        )


class GalleryQueryBudgetTests(GalleryDatasetTestBase):
    def _queries(self, query):
        # The course is the path; the rest stays a query.
        query = dict(query)
        course = query.pop("course", None)
        if "cohort" in query:
            query["year"] = query.pop("cohort")
        if "project" in query:
            query["assignment"] = query.pop("project")
        if course:
            url = reverse("family_projects", args=[course])
        else:
            url = reverse("all_projects")
        self.client.get(url, query)  # warm per-process caches (settings, navigation)
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(url, query)
        self.assertEqual(response.status_code, 200)
        return response, [entry["sql"] for entry in captured.captured_queries]

    def test_every_page_filter_and_sort_stays_within_one_fixed_budget(self):
        scenarios = [
            {},
            {"page": "2"},
            {"page": "3"},
            {"course": "de-zoomcamp"},
            {"course": "de-zoomcamp", "page": "2"},
            {"course": "de-zoomcamp", "cohort": "2025"},
            {"course": "de-zoomcamp", "cohort": "2025", "project": "capstone"},
            {"sort": "votes"},
            {"sort": "votes", "page": "3"},
            {"sort": "recent", "page": "2"},
            {"course": "ml-zoomcamp", "sort": "recent"},
            {"hide_unavailable": "on"},
        ]
        counts = {}
        for query in scenarios:
            with self.subTest(query=query):
                _response, queries = self._queries(query)
                counts[tuple(sorted(query.items()))] = len(queries)
                self.assertLessEqual(len(queries), GALLERY_QUERY_BUDGET, queries)
        # Paging through the same selection never costs more queries.
        self.assertEqual(counts[()], counts[(("page", "2"),)])
        self.assertEqual(counts[()], counts[(("page", "3"),)])
        self.assertEqual(counts[(("sort", "votes"),)], counts[(("page", "3"), ("sort", "votes"))])

    def test_query_count_does_not_grow_with_the_number_of_submissions(self):
        _response, before = self._queries({"page": "2"})
        project = Project.objects.get(course__course__slug="de-zoomcamp", course__year=2025)
        for index in range(30):
            self._submission(project, project.course, f"https://github.com/more/repo-{index}")
        _response, after = self._queries({"page": "2"})
        self.assertEqual(len(after), len(before))

    def test_no_query_joins_votes_or_reviews_and_the_count_is_not_grouped(self):
        for query in ({}, {"sort": "votes"}, {"course": "de-zoomcamp", "cohort": "2024"}):
            with self.subTest(query=query):
                _response, queries = self._queries(query)
                gallery_queries = [sql for sql in queries if "courses_projectsubmission" in sql]
                self.assertTrue(gallery_queries)
                for sql in gallery_queries:
                    self.assertNotIn('JOIN "courses_projectvote"', sql)
                    self.assertNotIn('JOIN "courses_peerreview"', sql)
                    self.assertNotIn("GROUP BY", sql)
                # The total is the length of the ordered pk list (intake d981bebb).
                counts = [sql for sql in gallery_queries if "COUNT(*)" in sql]
                self.assertEqual(counts, [], gallery_queries)

    def test_page_rows_keep_the_full_gallery_order_and_counts(self):
        everything = list(
            site_project_submissions().filter(passed=True).order_by("-vote_count", "-pk")
        )
        response, _queries = self._queries({"sort": "votes", "page": "2"})
        page_rows = list(response.context["submissions"])
        expected = sorted(
            everything,
            key=lambda submission: (
                -submission.vote_count,
                -submission.submitted_at.timestamp(),
                -submission.pk,
            ),
        )[25:50]
        self.assertEqual([row.pk for row in page_rows], [row.pk for row in expected])
        for row in page_rows:
            self.assertEqual(row.vote_count, ProjectVote.objects.filter(submission=row).count())
            # Only submitted reviews count; the assigned one does not.
            self.assertEqual(row.review_count, 1)
        self.assertEqual(response.context["gallery_total"], len(everything))

    def test_paginate_submissions_returns_ordered_hydrated_rows(self):
        ordered = site_project_submissions().filter(passed=True)
        expected_ids = list(ordered.values_list("pk", flat=True))
        page = paginate_submissions(ordered, "2", 25)
        self.assertEqual([row.pk for row in page.object_list], expected_ids[25:50])
        self.assertEqual(page.paginator.count, len(expected_ids))
        with self.assertNumQueries(0):
            # select_related columns and annotations arrive with the rows.
            for row in page.object_list:
                _ = (row.project.course.course.slug, row.enrollment.display_name)
                _ = (row.vote_count, row.review_count, row.display_score)
        # An out-of-range page falls back to the last one, like Paginator.get_page.
        last = paginate_submissions(ordered, "999", 25)
        self.assertEqual([row.pk for row in last.object_list], expected_ids[50:])
