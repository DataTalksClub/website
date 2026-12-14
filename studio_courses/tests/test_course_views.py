import time
from datetime import timedelta
from unittest.mock import patch

from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.studio_test_support import (
    authenticated_studio_client,
    grant_studio_role,
    make_studio_user,
)
from courses.models import (
    Cohort,
    CourseRegistration,
    Enrollment,
    Homework,
    HomeworkState,
    Project,
    ProjectState,
    RegistrationCampaign,
    User,
)
from courses.models.announcements import Announcement
from studio_courses.views.course_admin import (
    _announcement_relay_statuses,
    course_admin_context,
    course_registration_metrics,
    course_support_metrics,
)

credentials = dict(
    username="test@test.com",
    email="test@test.com",
    password="12345",
)

admin_credentials = dict(
    username="admin@test.com",
    password="admin123",
)


class CourseStudioCoursesViewTests(TestCase):
    def setUp(self):
        self.client = Client()
        User.objects.create_user(**credentials)
        admin_user = User.objects.create_user(
            username="admin@test.com",
            email="admin@test.com",
            password="admin123",
            is_staff=True,
        )
        grant_studio_role(admin_user, "course_operator")
        self.course = Cohort.objects.create(
            slug="test-course",
            title="Test Course",
            description="Test Course Description",
        )

    def create_course(self, slug, title, *, finished=False):
        return Cohort.objects.create(
            slug=slug,
            title=title,
            description=f"{title} Description",
            finished=finished,
        )

    def assert_course_list_order(self, response, active_course, finished_course):
        courses = list(response.context["courses"])
        self.assertEqual(courses[:2], [active_course, self.course])
        self.assertEqual(courses[-1], finished_course)

    def assert_course_list_links(self, response):
        studio_courses_course_url = reverse(
            "studio_courses_course",
            kwargs={"course_slug": self.course.slug},
        )
        public_course_url = reverse(
            "cohort",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
            },
        )
        django_admin_url = f"/admin/courses/course/{self.course.id}/change/"

        self.assertContains(response, studio_courses_course_url)
        self.assertContains(response, public_course_url)
        self.assertContains(response, django_admin_url)

    def create_course_work_items(self):
        Homework.objects.create(
            course=self.course,
            slug="test-homework",
            title="Test Homework",
            due_date=timezone.now() + timedelta(days=7),
            state=HomeworkState.OPEN.value,
        )
        Project.objects.create(
            course=self.course,
            slug="test-project",
            title="Test Project",
            submission_due_date=timezone.now() + timedelta(days=7),
            peer_review_due_date=timezone.now() + timedelta(days=14),
            state=ProjectState.COLLECTING_SUBMISSIONS.value,
        )

    def test_course_list_unauthenticated_redirects(self):
        """Test that unauthenticated users are redirected from course list"""
        url = reverse("studio_courses_course_list")

        response = self.client.get(url)

        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response.url)

    def test_course_list_non_staff_denied(self):
        """Test that non-staff users cannot access course list"""
        url = reverse("studio_courses_course_list")

        self.client.login(**credentials)
        response = self.client.get(url)

        self.assertEqual(response.status_code, 403)

    def test_course_list_staff_allowed(self):
        """Test that staff users can access course list"""
        finished_course = self.create_course(
            slug="finished-course",
            title="Finished Course",
            finished=True,
        )
        active_course = self.create_course(
            slug="active-course",
            title="Active Course",
        )
        url = reverse("studio_courses_course_list")

        self.client.login(**admin_credentials)
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Courses")
        self.assertContains(response, 'aria-label="Breadcrumb"')
        self.assertContains(response, reverse("studio:home"))
        self.assert_course_list_order(response, active_course, finished_course)
        self.assert_course_list_links(response)
        self.assertNotContains(response, "> Manage <")
        self.assertNotContains(response, "> View <")

    def test_course_admin_staff_allowed(self):
        """Test that staff users can access course admin page"""
        self.create_course_work_items()
        url = reverse(
            "studio_courses_course",
            kwargs={"course_slug": self.course.slug},
        )
        public_course_url = reverse(
            "cohort",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
            },
        )
        django_admin_url = f"/admin/courses/course/{self.course.id}/change/"

        self.client.login(**admin_credentials)
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.course.title)
        self.assertContains(response, "Courses")
        self.assertContains(response, 'aria-label="Breadcrumb"')
        self.assertNotContains(response, "Course Admin")
        self.assertContains(response, public_course_url)
        self.assertContains(response, django_admin_url)
        self.assertContains(response, 'title="View public course page"')
        self.assertContains(response, 'title="Edit in Django Admin"')
        # The per-row disclosure of the actions on a homework or a project is
        # still there; design system (issue #179) renamed it to the Studio admin
        # menu the whole surface shares.
        self.assertContains(response, "admin-menu-toggle")
        self.assertNotContains(response, "Needs attention")
        self.assertNotContains(response, "Course Page")
        self.assertNotContains(response, "Dashboard")


def _relay_payload(key):
    return {
        "external_key": key,
        "status": "sent",
        "recipient_count": 10,
        "sent_count": 10,
        "delivered_count": 9,
        "pending_count": 0,
        "skipped_count": 0,
    }


class CourseAdminSpeedTests(TestCase):
    """Route-local speed regressions for GET /studio/courses/<slug>/ (t4442u).

    Preserves role checks and response shape while the per-request cost falls:
    batched registration breakdowns (4 total, not 4 per campaign), a single
    enrollment aggregate, and concurrent bounded Relay status reads.
    """

    def setUp(self):
        self.operator = make_studio_user(username="course-admin-op", roles=("course_operator",))
        self.client = authenticated_studio_client(self.operator)
        self.course = Cohort.objects.create(
            slug="admin-speed-course",
            title="Admin Speed Course",
            description="d",
        )
        self.url = reverse("studio_courses_course", kwargs={"course_slug": self.course.slug})

    def test_authorized_get_renders_course_admin(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.course.title)
        self.assertIn("private", response.headers["Cache-Control"])
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_post_renders_same_admin_surface(self):
        response = self.client.post(self.url, {"probe": "body"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.course.title)

    def test_head_matches_get_status(self):
        self.assertEqual(self.client.head(self.url).status_code, 200)

    def test_wrong_role_get_is_short_denied(self):
        learner = make_studio_user(username="course-admin-denied", roles=("content_operator",))
        denied = authenticated_studio_client(learner)
        with CaptureQueriesContext(connection) as ctx:
            response = denied.get(self.url)
        self.assertEqual(response.status_code, 403)
        # Denied must stay short: auth only, never the admin context queries.
        self.assertLessEqual(len(ctx), 6)

    def test_anonymous_get_redirects_to_login(self):
        self.client.logout()
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response.headers["Location"])

    def test_missing_course_is_404(self):
        missing = reverse("studio_courses_course", kwargs={"course_slug": "missing-course"})
        self.assertEqual(self.client.get(missing).status_code, 404)

    def test_support_metrics_match_direct_counts(self):
        users = []
        for i in range(6):
            users.append(
                User.objects.create_user(
                    username=f"sup-{i}", email=f"sup-{i}@example.com", password="x"
                )
            )
        Enrollment.objects.create(
            course=self.course,
            student=users[0],
            display_name="a",
            total_score=0,
            disable_learning_in_public=True,
            display_on_leaderboard=False,
        )
        for user in users[1:]:
            Enrollment.objects.create(
                course=self.course,
                student=user,
                display_name=user.username,
                total_score=10,
            )
        metrics = course_support_metrics(self.course)
        self.assertEqual(metrics["disabled_lip"], 1)
        self.assertEqual(metrics["zero_score"], 1)
        self.assertEqual(metrics["hidden_leaderboard"], 1)
        self.assertEqual(metrics["open_complaints"], 0)
        self.assertEqual(metrics["total_enrollments"], 6)
        context = course_admin_context(self.course)
        self.assertEqual(context["total_enrollments"], 6)
        self.assertEqual(
            context["support_metrics"],
            {k: v for k, v in metrics.items() if k != "total_enrollments"},
        )

    def test_registration_metrics_match_per_campaign_helper(self):
        from studio_courses.views.campaign_metrics import (
            registration_campaign_metrics as legacy,
        )

        campaigns = []
        for i in range(2):
            camp = RegistrationCampaign.objects.create(
                slug=f"speed-camp-{i}",
                title=f"Speed Camp {i}",
                current_course=self.course,
            )
            campaigns.append(camp)
            for j in range(3):
                CourseRegistration.objects.create(
                    campaign=camp,
                    email=f"s{i}{j}@example.com",
                    name=f"n {i} {j}",
                    country="US" if j % 2 == 0 else "CA",
                    region="R",
                    role="student",
                )
        batched = course_registration_metrics(self.course)
        self.assertEqual(len(batched["registration_metrics"]), 2)
        self.assertEqual(batched["primary_campaign"], campaigns[0])
        for item in batched["registration_metrics"]:
            expected = legacy(item["campaign"])
            self.assertEqual(item["total"], expected["total"])
            self.assertEqual(item["by_role"], expected["by_role"])
            self.assertEqual(item["by_country"], expected["by_country"])
            self.assertEqual(item["by_region"], expected["by_region"])

    def test_registration_queries_stay_constant_as_campaigns_grow(self):
        for i in range(6):
            RegistrationCampaign.objects.create(
                slug=f"budget-camp-{i}",
                title=f"Budget Camp {i}",
                current_course=self.course,
            )
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        campaign_queries = [
            q
            for q in ctx
            if "courses_courseregistration" in q["sql"].lower()
            or "courses_registrationcampaign" in q["sql"].lower()
        ]
        # 1 campaign list + totals + role + country + region = 5.
        self.assertLessEqual(len(campaign_queries), 5)
        enrollment_queries = [q for q in ctx if "courses_enrollment" in q["sql"].lower()]
        # Single enrollment aggregate (+ complaints join counts separately).
        self.assertLessEqual(len(enrollment_queries), 2)

    def test_relay_statuses_run_concurrently_and_keep_order(self):
        announcements = [
            Announcement.objects.create(
                cohort=self.course,
                channel="email",
                status="sent",
                target_id="t",
                body="b",
                subject=f"s {i}",
            )
            for i in range(5)
        ]

        def _slow(key, session=None):
            time.sleep(0.2)
            return _relay_payload(key)

        started = time.monotonic()
        with patch(
            "course_management.relay_campaigns.get_campaign_status",
            side_effect=_slow,
        ):
            statuses = _announcement_relay_statuses(announcements)
        wall = time.monotonic() - started
        # Sequential would cost 5 * 0.2s = 1.0s; concurrent stays far below.
        self.assertLess(wall, 0.8)
        self.assertEqual(len(statuses), 5)
        self.assertEqual(
            [s["external_key"] for s in statuses],
            [f"announcement-{a.pk}" for a in announcements],
        )

    def test_relay_nones_are_skipped_and_errors_tolerated(self):
        announcements = [
            Announcement.objects.create(
                cohort=self.course,
                channel="email",
                status="sent",
                target_id="t",
                body="b",
                subject=f"skip {i}",
            )
            for i in range(3)
        ]

        def _flaky(key, session=None):
            if str(announcements[1].pk) in key:
                return None
            if str(announcements[2].pk) in key:
                raise RuntimeError("relay down")
            return _relay_payload(key)

        with patch(
            "course_management.relay_campaigns.get_campaign_status",
            side_effect=_flaky,
        ):
            statuses = _announcement_relay_statuses(announcements)
        self.assertEqual(len(statuses), 1)
        self.assertEqual(statuses[0]["external_key"], f"announcement-{announcements[0].pk}")

    def test_slow_relay_does_not_block_course_admin(self):
        for i in range(3):
            Announcement.objects.create(
                cohort=self.course,
                channel="email",
                status="sent",
                target_id="t",
                body="b",
                subject=f"slow {i}",
            )

        def _hung(key, session=None):
            time.sleep(5)
            return _relay_payload(key)

        started = time.monotonic()
        with patch(
            "course_management.relay_campaigns.get_campaign_status",
            side_effect=_hung,
        ):
            response = self.client.get(self.url)
        wall = time.monotonic() - started
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.course.title)
        # Bounded 1.5s Relay budget plus render; never the 15s sequential tail.
        self.assertLess(wall, 4.0)


class CourseListSpeedTests(TestCase):
    """Route-local speed regressions for GET /studio/courses (t4442u).

    The list rendered ``SELECT *`` plus one family query per cohort for a
    template that reads seven columns. The view now joins the family and
    fetches only those columns, so cohort-table traffic stays at one query
    no matter how many cohorts exist. Role checks and the rendered rows
    are unchanged.
    """

    def setUp(self):
        self.operator = make_studio_user(username="course-list-op", roles=("course_operator",))
        self.client = authenticated_studio_client(self.operator)
        self.course = Cohort.objects.create(
            slug="list-speed-course",
            title="List Speed Course",
            description="d",
        )
        self.url = reverse("studio_courses_course_list")

    def test_authorized_get_renders_course_list(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Courses")
        self.assertContains(response, self.course.title)
        self.assertContains(response, self.course.slug)
        self.assertIn("private", response.headers["Cache-Control"])
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_post_renders_same_list_surface(self):
        response = self.client.post(self.url, {"probe": "body"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.course.title)

    def test_head_matches_get_status(self):
        self.assertEqual(self.client.head(self.url).status_code, 200)

    def test_wrong_role_get_is_short_denied(self):
        learner = make_studio_user(username="course-list-denied", roles=("content_operator",))
        denied = authenticated_studio_client(learner)
        with CaptureQueriesContext(connection) as ctx:
            response = denied.get(self.url)
        self.assertEqual(response.status_code, 403)
        # Denied must stay short: auth only, never the list queries.
        self.assertLessEqual(len(ctx), 6)

    def test_anonymous_get_redirects_to_login(self):
        self.client.logout()
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response.headers["Location"])

    def test_cohort_queries_stay_constant_as_cohorts_grow(self):
        for i in range(15):
            Cohort.objects.create(
                slug=f"list-budget-{i}",
                title=f"List Budget {i}",
                description="d",
            )
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        cohort_queries = [q for q in ctx if "courses_course" in q["sql"].lower()]
        # One JOIN (cohorts + family) instead of 1 + N family lookups.
        self.assertLessEqual(len(cohort_queries), 1)

    def test_rows_match_unnarrowed_baseline(self):
        for i in range(3):
            Cohort.objects.create(
                slug=f"list-row-{i}",
                title=f"List Row {i}",
                description="large body",
                finished=(i == 0),
            )
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        rendered = list(response.context["courses"])
        expected = list(Cohort.objects.all().order_by("finished", "-id"))
        self.assertEqual([c.pk for c in rendered], [c.pk for c in expected])
        for row in rendered:
            full = next(c for c in expected if c.pk == row.pk)
            self.assertEqual(
                (row.slug, row.title, row.identifier, row.visible, row.finished),
                (full.slug, full.title, full.identifier, full.visible, full.finished),
            )
            self.assertEqual(row.course.slug, full.course.slug)
            self.assertContains(response, row.title)
