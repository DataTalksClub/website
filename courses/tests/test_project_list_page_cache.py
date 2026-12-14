"""An assignment's anonymous project list joins the page cache (intake 8885c3d4).

Production, 10 Dec 2026: ``…/project/<slug>/list`` was never page-cached (53
of 58 requests anonymous, mostly crawlers; 269 requests on 58 pages a day),
and a miss took 92 ms of CPU: every submission of the assignment loaded with
two ``COUNT(DISTINCT)`` joins, all of them decorated, then 25 kept.  Votes,
submissions and reviews are private writes that bump no page family, so the
rows and the stored page are kept on the project's own version
(``courses.versioned_cache``), which those writes replace on commit: a new
submission, vote or review is served stale on the very next anonymous request
(intake 60469e10) and is on the fresh page the worker re-renders right after.
"""

from __future__ import annotations

from typing import Any
from unittest import mock

from django.core.cache import caches
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from core import page_cache, shared_public_cache
from core.page_cache import PAGE_CACHE_TABLE, force_sync_render, reset_page_cache_state
from core.public_page_refresh import refresh_stale_pending
from core.ttl_cache import SharedTTLCache, clear_all_ttl_caches
from courses.models import PeerReview, Project, ProjectSubmission, User
from courses.models.project import PeerReviewState, ProjectVote
from courses.views import site_project_gallery
from courses.views.project_submission_listing import PROJECT_SUBMISSIONS_PAGE_SIZE

from .project_list_view_base import ProjectListViewTestBase, credentials

EXTRA_SUBMISSIONS = 40


def _app_queries(captured: CaptureQueriesContext) -> list[str]:
    return [query["sql"] for query in captured if PAGE_CACHE_TABLE not in query["sql"]]


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class ProjectListPageCacheTests(ProjectListViewTestBase):
    def setUp(self) -> None:
        super().setUp()
        reset_page_cache_state()
        self.addCleanup(reset_page_cache_state)
        clear_all_ttl_caches()
        for index in range(EXTRA_SUBMISSIONS):
            user = User.objects.create_user(username=f"list-student-{index}", password="x")
            self.create_project_submission(
                user,
                self.create_enrollment(user, f"List Student {index}"),
                f"https://github.com/list-student-{index}/project",
            )

    def _get(self, query: str = "") -> Any:
        return self.client.get(self.project_list_url() + query)

    def _hit(self, response: Any) -> bool:
        return response.headers.get("X-Page-Cache") == "HIT"

    #: The fixture's own two submissions are the oldest: the last page.
    LAST = "?page=2"

    def _row(self, response: Any, submission: ProjectSubmission) -> Any:
        return next(row for row in response.context["submissions"] if row.pk == submission.pk)

    def _committed(self, write: Any) -> Any:
        with self.captureOnCommitCallbacks(execute=True):
            return write()

    def test_a_repeat_anonymous_request_is_a_stored_page(self) -> None:
        first = self._get()
        self.assertFalse(self._hit(first))

        with CaptureQueriesContext(connection) as captured:
            second = self._get()

        self.assertTrue(self._hit(second))
        self.assertEqual(_app_queries(captured), [])
        self.assertEqual(second.content, first.content)
        self.assertNotIn(b"csrfmiddlewaretoken", second.content)
        self.assertNotIn(b'<form method="post" class="project-vote-form"', second.content)
        # Later pages are stored too; an out-of-range page never is.
        with CaptureQueriesContext(connection) as page2_queries:
            page2 = self._get("?page=2")
        self.assertEqual(page2.status_code, 200)
        # Warm page-2 miss reuses cached scope, facets, max score and row tuples:
        # only repo enrichment for the 25 rows on the page hits the database.
        app_sql = [sql for sql in _app_queries(page2_queries) if "SAVEPOINT" not in sql]
        self.assertLessEqual(len(app_sql), 1, app_sql)
        self.assertTrue(self._hit(self._get("?page=2")))
        self._get("?page=99")
        self.assertFalse(self._hit(self._get("?page=99")))

    def test_a_miss_decorates_only_the_rows_of_the_requested_page(self) -> None:
        decorated: list[int] = []
        real = site_project_gallery.decorate_gallery_rows

        def spy(rows: Any, *args: Any, **kwargs: Any) -> Any:
            decorated.append(len(rows))
            return real(rows, *args, **kwargs)

        with mock.patch.object(site_project_gallery, "decorate_gallery_rows", spy):
            first = self._get()
            second = self._get("?page=2")

        total = EXTRA_SUBMISSIONS + 2
        self.assertEqual(
            decorated, [PROJECT_SUBMISSIONS_PAGE_SIZE, total - PROJECT_SUBMISSIONS_PAGE_SIZE]
        )
        self.assertEqual(first.context["submissions_page"].paginator.count, total)
        self.assertEqual(len(second.context["submissions"]), total - PROJECT_SUBMISSIONS_PAGE_SIZE)

    def test_a_new_submission_is_on_the_next_anonymous_request(self) -> None:
        self._get()
        self.assertTrue(self._hit(self._get()))
        newcomer = User.objects.create_user(username="newcomer", password="x")

        self._committed(
            lambda: self.create_project_submission(
                newcomer,
                self.create_enrollment(newcomer, "Newcomer"),
                "https://github.com/newcomer/fresh-project",
            )
        )

        after = self._get()
        self.assertEqual(after.headers.get("X-Page-Cache"), "STALE")
        # The worker's re-render is the same synchronous render: it carries
        # the new data while the queued entry is still mismatched.
        with force_sync_render():
            rendered = self._get()
        self.assertEqual(
            rendered.context["submissions_page"].paginator.count, EXTRA_SUBMISSIONS + 3
        )
        self.assertEqual(refresh_stale_pending().refreshed, 1)
        self.assertTrue(self._hit(self._get()))

    def test_a_vote_is_on_the_next_anonymous_request(self) -> None:
        self.assertEqual(self._row(self._get(self.LAST), self.other_submission).vote_count, 0)
        self.assertTrue(self._hit(self._get(self.LAST)))

        self._committed(
            lambda: ProjectVote.objects.create(submission=self.other_submission, voter=self.user)
        )

        after = self._get(self.LAST)
        self.assertEqual(after.headers.get("X-Page-Cache"), "STALE")
        with force_sync_render():
            rendered = self._get(self.LAST)
        self.assertEqual(self._row(rendered, self.other_submission).vote_count, 1)
        self.assertEqual(refresh_stale_pending().refreshed, 1)
        self.assertTrue(self._hit(self._get(self.LAST)))

    def test_a_submitted_review_is_on_the_next_anonymous_request(self) -> None:
        self.assertEqual(self._row(self._get(self.LAST), self.other_submission).review_count, 0)
        self.assertTrue(self._hit(self._get(self.LAST)))

        def submit_review() -> None:
            PeerReview.objects.filter(pk=self.peer_review.pk).first().save()  # type: ignore[union-attr]
            review = PeerReview.objects.get(pk=self.peer_review.pk)
            review.state = PeerReviewState.SUBMITTED.value
            review.save()

        self._committed(submit_review)

        after = self._get(self.LAST)
        self.assertEqual(after.headers.get("X-Page-Cache"), "STALE")
        with force_sync_render():
            rendered = self._get(self.LAST)
        self.assertEqual(self._row(rendered, self.other_submission).review_count, 1)
        self.assertEqual(refresh_stale_pending().refreshed, 1)
        self.assertTrue(self._hit(self._get(self.LAST)))

    def test_another_projects_vote_leaves_this_list_stored(self) -> None:
        other_project = Project.objects.create(
            course=self.course,
            slug="other-project",
            title="Other Project",
            submission_due_date=self.project.submission_due_date,
            peer_review_due_date=self.project.peer_review_due_date,
            state=self.project.state,
        )
        self._get()
        self.assertTrue(self._hit(self._get()))
        elsewhere = ProjectSubmission.objects.create(
            project=other_project,
            student=self.other_user,
            enrollment=self.other_enrollment,
            github_link="https://github.com/other_student/other",
            commit_id="1234567",
        )

        self._committed(lambda: ProjectVote.objects.create(submission=elsewhere, voter=self.user))

        self.assertTrue(self._hit(self._get()))

    def test_signed_in_own_and_voted_flags_are_unchanged(self) -> None:
        self._get()
        self._get(self.LAST)
        ProjectVote.objects.create(submission=self.other_submission, voter=self.user)
        self.client.login(**credentials)

        pages = [self._get(), self._get(self.LAST)]

        self.assertFalse(any(self._hit(page) for page in pages))
        rows = {row.pk: row for page in pages for row in page.context["submissions"]}
        self.assertIn(self.other_submission.pk, pages[0].context["voted_submission_ids"])
        self.assertTrue(rows[self.submission.pk].own)
        self.assertFalse(rows[self.other_submission.pk].own)
        self.assertEqual(rows[self.other_submission.pk].vote_count, 1)
        self.assertContains(pages[0], "csrfmiddlewaretoken")
        self.assertTrue(any(b'aria-label="Remove vote"' in page.content for page in pages))

    def test_warm_miss_and_hit_stay_within_cache_and_sql_budgets(self) -> None:
        class _CountingBackend:
            def __init__(self, real: Any) -> None:
                self.real = real
                self.ops: list[tuple[str, int]] = []

            def __getattr__(self, name: str) -> Any:
                return getattr(self.real, name)

            def get(self, key: Any, *args: Any, **kwargs: Any) -> Any:
                self.ops.append(("get", 1))
                return self.real.get(key, *args, **kwargs)

            def set(self, key: Any, value: Any, *args: Any, **kwargs: Any) -> Any:
                self.ops.append(("set", 1))
                return self.real.set(key, value, *args, **kwargs)

            def get_many(self, keys: Any, *args: Any, **kwargs: Any) -> Any:
                key_list = list(keys)
                self.ops.append(("get_many", len(key_list)))
                return self.real.get_many(key_list, *args, **kwargs)

            def set_many(self, data: Any, *args: Any, **kwargs: Any) -> Any:
                self.ops.append(("set_many", len(data)))
                return self.real.set_many(data, *args, **kwargs)

        for label, url in (
            ("cohort_project_list", self.project_list_url()),
            (
                "project_list",
                reverse(
                    "project_list",
                    kwargs={"course_slug": self.course.slug, "project_slug": self.project.slug},
                ),
            ),
        ):
            with self.subTest(route=label):
                # Warm the shared scope, facets, max-score, and row tuples on page 1.
                self.assertEqual(self.client.get(url).status_code, 200)
                # Warm ?page=2 miss: 1 page-cache get_many + 1 shared get_many + 1 page-cache set.
                anon_backend = _CountingBackend(page_cache._backend())
                default_backend = _CountingBackend(caches["default"])
                with (
                    mock.patch.object(page_cache, "_backend", lambda b=anon_backend: b),
                    mock.patch.object(shared_public_cache, "_backend", lambda b=anon_backend: b),
                    mock.patch.object(
                        SharedTTLCache, "_backend", staticmethod(lambda b=default_backend: b)
                    ),
                    CaptureQueriesContext(connection) as miss_queries,
                ):
                    miss = self.client.get(url + "?page=2")
                self.assertEqual(miss.status_code, 200)
                total_miss_ops = len(anon_backend.ops) + len(default_backend.ops)
                self.assertLessEqual(
                    total_miss_ops,
                    3,
                    f"anon={anon_backend.ops} default={default_backend.ops}",
                )
                miss_sql = [sql for sql in _app_queries(miss_queries) if "SAVEPOINT" not in sql]
                self.assertLessEqual(len(miss_sql), 1, miss_sql)

                # Warm ?page=2 hit: 1 page-cache get_many, 0 app SQL queries.
                anon_hit = _CountingBackend(page_cache._backend())
                default_hit = _CountingBackend(caches["default"])
                with (
                    mock.patch.object(page_cache, "_backend", lambda b=anon_hit: b),
                    mock.patch.object(shared_public_cache, "_backend", lambda b=anon_hit: b),
                    mock.patch.object(
                        SharedTTLCache, "_backend", staticmethod(lambda b=default_hit: b)
                    ),
                    CaptureQueriesContext(connection) as hit_queries,
                ):
                    hit = self.client.get(url + "?page=2")
                self.assertTrue(self._hit(hit))
                self.assertEqual(hit.content, miss.content)
                self.assertEqual(len(anon_hit.ops) + len(default_hit.ops), 1)
                self.assertEqual(_app_queries(hit_queries), [])

    def test_project_save_refreshes_cached_scope_and_title(self) -> None:
        self._get()
        self.assertTrue(self._hit(self._get()))

        def rename_project() -> None:
            self.project.title = "Renamed Project Title"
            self.project.save(update_fields=["title"])

        self._committed(rename_project)

        after = self._get()
        self.assertEqual(after.headers.get("X-Page-Cache"), "STALE")
        self.assertEqual(refresh_stale_pending().refreshed, 1)
        refreshed = self._get()
        self.assertTrue(self._hit(refreshed))
        self.assertContains(refreshed, "Renamed Project Title")
