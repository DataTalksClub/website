"""The cohort leaderboard's cache-miss build (intake 1c968197).

A miss used to load whole ``Enrollment`` rows joined to their accounts and
whole ``ProjectSubmission`` rows joined to their projects for every learner of
a cohort (thousands on a Zoomcamp), which made the route's origin p95 about a
second.  The build now reads only the columns the leaderboard draws, in a
fixed number of queries, and its rows must be exactly the ones the old build
produced.
"""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from courses.models import (
    Cohort,
    Enrollment,
    Project,
    ProjectState,
    ProjectSubmission,
)
from courses.views.course_enrollment import _save_enrollment_form
from courses.views.course_leaderboard_data import (
    LEADERBOARD_CACHE_TTL_SECONDS,
    build_leaderboard_data,
)
from courses.views.forms import EnrollmentForm

User = get_user_model()


class LeaderboardBuildTests(TestCase):
    def setUp(self):
        cache.clear()
        self.course = Cohort.objects.create(slug="lb-build", title="LB Build")
        self.project_1 = self.create_project("p1", "Project One", days=1)
        self.project_2 = self.create_project("p2", "Project Two", days=2)
        self.open_project = self.create_project(
            "p3", "Still Open", days=3, state=ProjectState.COLLECTING_SUBMISSIONS.value
        )

    def create_project(self, slug, title, *, days, state=ProjectState.COMPLETED.value):
        return Project.objects.create(
            course=self.course,
            slug=slug,
            title=title,
            state=state,
            submission_due_date=timezone.now() + timedelta(days=days),
            peer_review_due_date=timezone.now() + timedelta(days=days + 7),
        )

    def enroll(self, name, *, position=None, score=0, visible=True):
        user = User.objects.create_user(username=name, email=f"{name}@example.com")
        return Enrollment.objects.create(
            student=user,
            course=self.course,
            display_name=name,
            position_on_leaderboard=position,
            total_score=score,
            display_on_leaderboard=visible,
        )

    def submit(self, enrollment, project, *, passed=True, volunteer_review_only=False):
        return ProjectSubmission.objects.create(
            project=project,
            student=enrollment.student,
            enrollment=enrollment,
            github_link=f"https://github.com/example/{enrollment.display_name}-{project.slug}",
            commit_id="0" * 40,
            passed=passed,
            volunteer_review_only=volunteer_review_only,
        )

    def test_rows_order_and_passed_projects(self):
        unranked = self.enroll("unranked")
        second = self.enroll("second", position=2, score=10)
        first = self.enroll("first", position=1, score=20)
        self.enroll("hidden", position=3, visible=False)

        self.submit(first, self.project_2)
        self.submit(first, self.project_1)
        self.submit(first, self.open_project)
        self.submit(second, self.project_1, passed=False)
        self.submit(second, self.project_2, volunteer_review_only=True)

        rows = build_leaderboard_data(self.course, "lb-test")

        self.assertEqual([row["id"] for row in rows], [first.id, second.id, unranked.id])
        self.assertEqual(
            rows[0],
            {
                "id": first.id,
                "display_name": "first",
                "total_score": 20,
                "position_on_leaderboard": 1,
                "passed_projects": [
                    {"title": "Project One", "slug": "p1", "position": 1, "star_class": ""},
                    {
                        "title": "Project Two",
                        "slug": "p2",
                        "position": 2,
                        "star_class": "leaderboard-passed-2",
                    },
                ],
            },
        )
        self.assertEqual(rows[1]["passed_projects"], [])
        # Numbered over the visible rows: the hidden record leaves no gap.
        self.assertEqual(rows[2]["position_on_leaderboard"], 3)
        self.assertEqual(cache.get("lb-test"), rows)

    def test_fixed_query_count_and_no_account_join(self):
        for index in range(30):
            enrollment = self.enroll(f"learner-{index}", position=index + 1)
            self.submit(enrollment, self.project_1)

        with CaptureQueriesContext(connection) as queries:
            rows = build_leaderboard_data(self.course, "lb-test")

        self.assertEqual(len(rows), 30)
        # Project positions, passed submissions, learner rows.
        self.assertEqual(len(queries), 3)
        user_table = User._meta.db_table
        for query in queries:
            self.assertNotIn(f'"{user_table}"', query["sql"])

    def test_cache_ttl_is_a_backstop_not_the_freshness_bound(self):
        self.assertGreaterEqual(LEADERBOARD_CACHE_TTL_SECONDS, 6 * 60 * 60)


class EnrollmentFormLeaderboardInvalidationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user(username="learner", email="learner@example.com")
        self.course = Cohort.objects.create(slug="lb-form", title="LB Form")
        self.enrollment = Enrollment.objects.create(
            student=self.user,
            course=self.course,
            display_name="Old Name",
            display_on_leaderboard=True,
        )
        cache.set(f"leaderboard:{self.course.id}", ["stale"], 3600)

    def save(self, data):
        form = EnrollmentForm(data=data, instance=self.enrollment, user=self.user)
        self.assertTrue(form.is_valid(), form.errors)
        _save_enrollment_form(form, self.course, self.enrollment)

    def test_display_name_change_invalidates_cached_rows(self):
        self.save({"display_name": "New Name", "display_on_leaderboard": "on"})

        self.assertIsNone(cache.get(f"leaderboard:{self.course.id}"))

    def test_public_profile_change_invalidates_cached_rows(self):
        self.save(
            {
                "display_name": "Old Name",
                "display_on_leaderboard": "on",
                "display_public_profile": "on",
            }
        )

        self.assertIsNone(cache.get(f"leaderboard:{self.course.id}"))

    def test_unrelated_change_keeps_cached_rows(self):
        self.save(
            {
                "display_name": "Old Name",
                "display_on_leaderboard": "on",
                "certificate_name": "Cert Name While Anonymous",
            }
        )

        self.assertEqual(cache.get(f"leaderboard:{self.course.id}"), ["stale"])
