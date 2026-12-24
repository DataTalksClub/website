"""Tests for per-course Studio operator scopes."""

from __future__ import annotations

import uuid
from datetime import timedelta
from importlib import import_module
from io import StringIO
from types import SimpleNamespace

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.course_operator_scope import (
    can_operate_cohort,
    can_operate_course,
    can_operate_course_slug,
    is_global_course_operator,
)
from accounts.navigation import can_access_course_studio, can_access_studio
from accounts.studio_test_support import authenticated_studio_client, make_studio_user
from courses.models import (
    Announcement,
    Cohort,
    Course,
    CourseOperatorScope,
    Homework,
    HomeworkState,
    Project,
    ProjectState,
    RegistrationCampaign,
)
from courses.services.operator_scopes import (
    grant_course_operator_scope,
    revoke_course_operator_scope,
)
from courses.services.registration_campaigns import stop_registration
from management_auth.device_login import is_device_login_admin
from studio.auth import package_studio_authorizer


class CourseOperatorScopeFixture(TestCase):
    def setUp(self) -> None:
        self.sma_course = Course.objects.create(
            slug="sma-zoomcamp",
            title="Stock Markets Analytics Zoomcamp",
        )
        self.de_course = Course.objects.create(
            slug="de-zoomcamp",
            title="Data Engineering Zoomcamp",
        )
        self.sma_cohort = Cohort.objects.create(
            course=self.sma_course,
            slug="sma-zoomcamp-2026",
            identifier="2026",
            title="Stock Markets Analytics Zoomcamp 2026",
            description="SMA 2026",
            year=2026,
            visible=True,
        )
        self.de_cohort = Cohort.objects.create(
            course=self.de_course,
            slug="de-zoomcamp-2026",
            identifier="2026",
            title="Data Engineering Zoomcamp 2026",
            description="DE 2026",
            year=2026,
            visible=True,
        )
        now = timezone.now()
        self.sma_hw = Homework.objects.create(
            course=self.sma_cohort,
            slug="hw1",
            title="SMA HW 1",
            due_date=now + timedelta(days=7),
            state=HomeworkState.CLOSED.value,
        )
        self.de_hw = Homework.objects.create(
            course=self.de_cohort,
            slug="hw1",
            title="DE HW 1",
            due_date=now + timedelta(days=7),
            state=HomeworkState.CLOSED.value,
        )
        self.sma_project = Project.objects.create(
            course=self.sma_cohort,
            slug="project-1",
            title="SMA Project",
            submission_due_date=now + timedelta(days=14),
            peer_review_due_date=now + timedelta(days=21),
            state=ProjectState.COLLECTING_SUBMISSIONS.value,
        )
        self.de_project = Project.objects.create(
            course=self.de_cohort,
            slug="project-1",
            title="DE Project",
            submission_due_date=now + timedelta(days=14),
            peer_review_due_date=now + timedelta(days=21),
            state=ProjectState.COLLECTING_SUBMISSIONS.value,
        )
        self.sma_campaign = RegistrationCampaign.objects.create(
            slug="sma-zoomcamp",
            title="SMA Zoomcamp",
            current_course=self.sma_cohort,
        )
        self.de_campaign = RegistrationCampaign.objects.create(
            slug="de-zoomcamp",
            title="DE Zoomcamp",
            current_course=self.de_cohort,
        )
        self.sma_announcement = Announcement.objects.create(
            cohort=self.sma_cohort,
            channel="email",
            subject="SMA Draft",
            body="SMA body",
        )
        self.de_announcement = Announcement.objects.create(
            cohort=self.de_cohort,
            channel="email",
            subject="DE Draft",
            body="DE body",
        )

        # Scoped-only operator (no global groups).
        user_model = get_user_model()
        self.scoped_user = user_model.objects.create_user(
            username="ivan-scoped",
            email="ivan-scoped@example.com",
            is_active=True,
            is_staff=False,
        )
        grant_course_operator_scope(self.scoped_user, self.sma_course)
        self.scoped_user.refresh_from_db()

        # Global course_operator.
        self.global_operator = make_studio_user(
            username="global-course-op",
            roles=("course_operator",),
        )

        # No-grant staff user (even is_staff=True with no group and no scope).
        self.no_grant_user = user_model.objects.create_user(
            username="no-grant-staff",
            email="no-grant@example.com",
            is_active=True,
            is_staff=True,
        )


class CourseOperatorScopeTestCase(CourseOperatorScopeFixture):
    def test_grant_and_management_command(self) -> None:
        self.assertTrue(self.scoped_user.is_staff)
        self.assertEqual(list(self.scoped_user.groups.values_list("name", flat=True)), [])
        self.assertTrue(
            CourseOperatorScope.objects.filter(
                user=self.scoped_user, course=self.sma_course
            ).exists()
        )

        out = StringIO()
        call_command(
            "course_operator_scope",
            "list",
            "--user-id",
            str(self.scoped_user.pk),
            stdout=out,
        )
        self.assertIn(f"user:{self.scoped_user.pk} -> sma-zoomcamp", out.getvalue())

        out_revoke = StringIO()
        call_command(
            "course_operator_scope",
            "revoke",
            "--user-id",
            str(self.scoped_user.pk),
            "--course",
            "sma-zoomcamp",
            stdout=out_revoke,
        )
        self.assertIn("Revoked", out_revoke.getvalue())
        self.assertFalse(can_operate_course(self.scoped_user, self.sma_course))

        out_grant = StringIO()
        call_command(
            "course_operator_scope",
            "grant",
            "--user-id",
            str(self.scoped_user.pk),
            "--course",
            "sma-zoomcamp",
            stdout=out_grant,
        )
        self.assertIn("Granted", out_grant.getvalue())
        self.assertTrue(can_operate_course(self.scoped_user, self.sma_course))
        self.assertTrue(revoke_course_operator_scope(self.scoped_user, self.sma_course))
        self.assertFalse(revoke_course_operator_scope(self.scoped_user, self.sma_course))

    def test_authorization_predicates(self) -> None:
        self.assertTrue(can_access_studio(self.scoped_user))
        self.assertTrue(can_access_course_studio(self.scoped_user))
        self.assertFalse(is_global_course_operator(self.scoped_user))
        self.assertTrue(can_operate_course(self.scoped_user, self.sma_course))
        self.assertTrue(can_operate_course_slug(self.scoped_user, "sma-zoomcamp"))
        self.assertTrue(can_operate_cohort(self.scoped_user, self.sma_cohort))
        self.assertFalse(can_operate_course(self.scoped_user, self.de_course))
        self.assertFalse(can_operate_course_slug(self.scoped_user, "de-zoomcamp"))
        self.assertFalse(can_operate_cohort(self.scoped_user, self.de_cohort))
        self.assertFalse(is_device_login_admin(self.scoped_user))

        self.assertTrue(can_access_studio(self.global_operator))
        self.assertTrue(can_access_course_studio(self.global_operator))
        self.assertTrue(is_global_course_operator(self.global_operator))
        self.assertTrue(can_operate_course(self.global_operator, self.sma_course))
        self.assertTrue(can_operate_course(self.global_operator, self.de_course))

        self.assertFalse(can_access_studio(self.no_grant_user))
        self.assertFalse(can_access_course_studio(self.no_grant_user))
        self.assertFalse(can_operate_course(self.no_grant_user, self.sma_course))
        self.assertFalse(can_operate_cohort(self.no_grant_user, self.sma_cohort))

    def test_studio_courses_views_scoped_operator_allowed_own_denied_other(self) -> None:
        client = authenticated_studio_client(self.scoped_user)

        # Studio home renders with Courses & Course launch nav only (not Event identities/Settings).
        home = client.get(reverse("studio:home"))
        self.assertEqual(home.status_code, 200)
        self.assertContains(home, reverse("studio_courses_course_list"))
        self.assertContains(home, reverse("studio:course-launch-read"))
        self.assertNotContains(home, reverse("studio:event-identity-list"))
        self.assertFalse(package_studio_authorizer(home.wsgi_request))

        # Course list shows ONLY sma-zoomcamp, not de-zoomcamp, and hides CloudWatch.
        list_resp = client.get(reverse("studio_courses_course_list"))
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, self.sma_cohort.title)
        self.assertNotContains(list_resp, self.de_cohort.title)
        self.assertNotContains(list_resp, reverse("studio_courses_cloudwatch_dashboard"))

        # Own course workspace & subviews: allowed.
        self.assertEqual(
            client.get(reverse("studio_courses_course", args=[self.sma_cohort.slug])).status_code,
            200,
        )
        self.assertEqual(
            client.get(
                reverse("studio_courses_enrollments", args=[self.sma_cohort.slug])
            ).status_code,
            200,
        )
        self.assertEqual(
            client.get(
                reverse(
                    "studio_courses_homework_submissions",
                    args=[self.sma_cohort.slug, self.sma_hw.slug],
                )
            ).status_code,
            200,
        )
        self.assertEqual(
            client.get(
                reverse(
                    "studio_courses_project_submissions",
                    args=[self.sma_cohort.slug, self.sma_project.slug],
                )
            ).status_code,
            200,
        )
        self.assertEqual(
            client.get(
                reverse("studio_courses_project_criteria", args=[self.sma_cohort.slug])
            ).status_code,
            200,
        )
        self.assertEqual(
            client.get(
                reverse("studio_courses_signup_events", args=[self.sma_cohort.slug])
            ).status_code,
            200,
        )
        self.assertEqual(
            client.get(
                reverse("studio_courses_campaign_edit", args=[self.sma_campaign.slug])
            ).status_code,
            200,
        )
        self.assertEqual(
            client.get(
                reverse("studio_courses_campaign_registrations", args=[self.sma_campaign.slug])
            ).status_code,
            200,
        )
        open_own_hw = client.post(
            reverse(
                "studio_courses_homework_open",
                args=[self.sma_cohort.slug, self.sma_hw.slug],
            )
        )
        self.assertEqual(open_own_hw.status_code, 302)
        self.sma_hw.refresh_from_db()
        self.assertEqual(self.sma_hw.state, HomeworkState.OPEN.value)

        # Other course (de-zoomcamp) direct URLs: ALL 403 Forbidden.
        denied_get_urls = [
            reverse("studio_courses_course", args=[self.de_cohort.slug]),
            reverse("studio_courses_enrollments", args=[self.de_cohort.slug]),
            reverse("studio_courses_leaderboard_complaints", args=[self.de_cohort.slug]),
            reverse(
                "studio_courses_homework_submissions",
                args=[self.de_cohort.slug, self.de_hw.slug],
            ),
            reverse(
                "studio_courses_project_submissions",
                args=[self.de_cohort.slug, self.de_project.slug],
            ),
            reverse("studio_courses_project_criteria", args=[self.de_cohort.slug]),
            reverse("studio_courses_signup_events", args=[self.de_cohort.slug]),
            reverse("studio_courses_campaign_edit", args=[self.de_campaign.slug]),
            reverse("studio_courses_campaign_registrations", args=[self.de_campaign.slug]),
            f"{reverse('studio_courses_campaign_create')}?course={self.de_cohort.slug}",
            reverse("studio_courses_cloudwatch_dashboard"),
            reverse("studio:survey-list"),
            reverse("studio:event-identity-list"),
            reverse("studio:course-self-paced", args=[self.de_course.slug]),
            reverse("studio:course-instructors", args=[self.de_course.slug]),
        ]
        for url in denied_get_urls:
            with self.subTest(url=url):
                self.assertEqual(client.get(url).status_code, 403)

        # Other course POST mutations: ALL 403 Forbidden, state untouched.
        deny_hw_open = client.post(
            reverse(
                "studio_courses_homework_open",
                args=[self.de_cohort.slug, self.de_hw.slug],
            )
        )
        self.assertEqual(deny_hw_open.status_code, 403)
        self.de_hw.refresh_from_db()
        self.assertEqual(self.de_hw.state, HomeworkState.CLOSED.value)

        deny_campaign_create = client.post(
            reverse("studio_courses_campaign_create"),
            {"slug": "hijack", "title": "Hijack", "current_course": str(self.de_cohort.pk)},
        )
        self.assertEqual(deny_campaign_create.status_code, 403)

        # Own course self-paced and instructors Studio endpoints: allowed.
        self.assertEqual(
            client.get(
                reverse("studio:course-self-paced", args=[self.sma_course.slug])
            ).status_code,
            200,
        )
        self.assertEqual(
            client.get(
                reverse("studio:course-instructors", args=[self.sma_course.slug])
            ).status_code,
            200,
        )

    def test_course_launch_read_and_write_scoping(self) -> None:
        client = authenticated_studio_client(self.scoped_user)

        # Launch page renders only SMA course/cohort/announcements, hides global forms.
        resp = client.get(reverse("studio:course-launch-read"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, self.sma_cohort.title)
        self.assertNotContains(resp, self.de_cohort.title)
        self.assertContains(resp, "SMA Draft")
        self.assertNotContains(resp, "DE Draft")
        self.assertNotContains(resp, "Create course with announcement templates")
        self.assertNotContains(resp, "Save template draft")

        # Direct query params targeting other course/cohort/announcement -> 403.
        denied_launch_queries = [
            f"?resource=courses&id={self.de_course.pk}",
            f"?resource=cohorts&id={self.de_cohort.pk}",
            f"?resource=announcements&id={self.de_announcement.pk}",
            f"?resource=announcements&cohort_id={self.de_cohort.pk}",
            f"?resource=assignments&course_id={self.de_course.pk}",
            f"?resource=batch_preview&cohort_id={self.de_cohort.pk}",
        ]
        for query in denied_launch_queries:
            with self.subTest(query=query):
                self.assertEqual(
                    client.get(f"{reverse('studio:course-launch-read')}{query}").status_code,
                    403,
                )

        # Direct query params targeting own course/cohort/announcement -> 200.
        self.assertEqual(
            client.get(
                f"{reverse('studio:course-launch-read')}?resource=courses&id={self.sma_course.pk}"
            ).status_code,
            200,
        )
        self.assertEqual(
            client.get(
                f"{reverse('studio:course-launch-read')}?resource=announcements&id={self.sma_announcement.pk}"
            ).status_code,
            200,
        )

        # Write command on own course -> succeeds (302 redirect back to launch read).
        own_write = client.post(
            reverse("studio:course-launch-write"),
            {
                "idempotency_key": str(uuid.uuid4()),
                "action": "compose_fanout",
                "cohort_id": str(self.sma_cohort.pk),
                "subject": "SMA update",
                "body": "Hello SMA learners",
            },
        )
        self.assertEqual(own_write.status_code, 302)
        self.assertTrue(
            Announcement.objects.filter(cohort=self.sma_cohort, subject="SMA update").exists()
        )

        # Write command on other course -> 403, nothing created.
        other_write = client.post(
            reverse("studio:course-launch-write"),
            {
                "idempotency_key": str(uuid.uuid4()),
                "action": "compose_fanout",
                "cohort_id": str(self.de_cohort.pk),
                "subject": "Unauthorized DE update",
                "body": "Should fail",
            },
        )
        self.assertEqual(other_write.status_code, 403)
        self.assertFalse(
            Announcement.objects.filter(
                cohort=self.de_cohort, subject="Unauthorized DE update"
            ).exists()
        )

        # Announcement edit on other course -> 403.
        other_edit = client.post(
            reverse("studio:course-launch-write"),
            {
                "idempotency_key": str(uuid.uuid4()),
                "action": "announcement_edit",
                "id": str(self.de_announcement.pk),
                "subject": "Tampered",
                "body": "Tampered",
                "expected_revision": "1",
            },
        )
        self.assertEqual(other_edit.status_code, 403)

        # Global-only actions (course_create, template_save) -> 403 for scoped operator.
        global_course_create = client.post(
            reverse("studio:course-launch-write"),
            {
                "idempotency_key": str(uuid.uuid4()),
                "action": "course_create",
                "title": "Rogue Course",
                "slug": "rogue-course",
            },
        )
        self.assertEqual(global_course_create.status_code, 403)

    def test_global_course_operator_unaffected_and_no_grant_denied(self) -> None:
        # Global course_operator keeps access to both courses, launch, cloudwatch, surveys.
        global_client = authenticated_studio_client(self.global_operator)
        list_resp = global_client.get(reverse("studio_courses_course_list"))
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, self.sma_cohort.title)
        self.assertContains(list_resp, self.de_cohort.title)
        self.assertContains(list_resp, reverse("studio_courses_cloudwatch_dashboard"))

        self.assertEqual(
            global_client.get(
                reverse("studio_courses_course", args=[self.sma_cohort.slug])
            ).status_code,
            200,
        )
        self.assertEqual(
            global_client.get(
                reverse("studio_courses_course", args=[self.de_cohort.slug])
            ).status_code,
            200,
        )
        self.assertEqual(
            global_client.get(reverse("studio:course-launch-read")).status_code,
            200,
        )
        self.assertEqual(
            global_client.get(reverse("studio:survey-list")).status_code,
            200,
        )

        # User with no grant (even is_staff=True) is denied everywhere.
        no_grant_client = authenticated_studio_client(self.no_grant_user)
        for url in (
            reverse("studio:home"),
            reverse("studio_courses_course_list"),
            reverse("studio_courses_course", args=[self.sma_cohort.slug]),
            reverse("studio:course-launch-read"),
            reverse("studio:course-self-paced", args=[self.sma_course.slug]),
            reverse("studio:course-instructors", args=[self.sma_course.slug]),
        ):
            with self.subTest(url=url):
                self.assertEqual(no_grant_client.get(url).status_code, 403)


class StoppedCampaignScopeTests(CourseOperatorScopeFixture):
    """A campaign stays with its course's operators in every registration state."""

    def setUp(self) -> None:
        super().setUp()
        self.client = authenticated_studio_client(self.scoped_user)

    def _urls(self, campaign: RegistrationCampaign) -> list[str]:
        return [
            reverse("studio_courses_campaign_edit", args=[campaign.slug]),
            reverse("studio_courses_campaign_registrations", args=[campaign.slug]),
        ]

    def _assert_reachable(self, campaign: RegistrationCampaign, status: int) -> None:
        for url in self._urls(campaign):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, status)

    def _action(self, campaign: RegistrationCampaign, **data):
        return self.client.post(self._urls(campaign)[0], data)

    def test_own_campaign_survives_stop_edit_and_reopen(self) -> None:
        # Neither the slug nor a registration URL names the family.
        campaign = RegistrationCampaign.objects.create(
            slug="stocks-spring", title="Stocks", current_course=self.sma_cohort
        )
        stopped = self._action(campaign, campaign_action="stop_registration")
        self.assertEqual(stopped.status_code, 200)
        campaign.refresh_from_db()
        self.assertIsNone(campaign.current_course)
        self.assertEqual(campaign.owning_course, self.sma_course)
        self._assert_reachable(campaign, 200)

        saved = self._action(campaign, title="Stocks renamed", slug="stocks-renamed")
        self.assertEqual(saved.status_code, 302)
        campaign.refresh_from_db()
        self.assertEqual((campaign.slug, campaign.is_active), ("stocks-renamed", False))
        self._assert_reachable(campaign, 200)

        # Reopening for another course's cohort is still refused.
        refused = self._action(
            campaign, campaign_action="open_new_cohort", cohort=str(self.de_cohort.pk)
        )
        self.assertEqual(refused.status_code, 403)
        opened = self._action(
            campaign, campaign_action="open_new_cohort", cohort=str(self.sma_cohort.pk)
        )
        self.assertEqual(opened.status_code, 200)
        campaign.refresh_from_db()
        self.assertEqual(campaign.current_course, self.sma_cohort)

    def test_other_course_stopped_campaign_stays_denied(self) -> None:
        # A slug that names the operator's own family does not hand it over.
        self.sma_campaign.delete()
        hijack = RegistrationCampaign.objects.create(
            slug=self.sma_course.slug, title="DE", current_course=self.de_cohort
        )
        for campaign in (self.de_campaign, hijack):
            stop_registration(campaign, actor_ref="user:1")
            self._assert_reachable(campaign, 403)
            denied = self._action(
                campaign, campaign_action="open_new_cohort", cohort=str(self.sma_cohort.pk)
            )
            self.assertEqual(denied.status_code, 403)
            campaign.refresh_from_db()
            self.assertIsNone(campaign.current_course)

        global_client = authenticated_studio_client(self.global_operator)
        for url in self._urls(self.de_campaign):
            self.assertEqual(global_client.get(url).status_code, 200)

    def test_campaign_stopped_before_ownership_was_recorded(self) -> None:
        RegistrationCampaign.objects.update(current_course=None, owning_course=None)
        self._assert_reachable(self.sma_campaign, 200)
        self._assert_reachable(self.de_campaign, 403)

        unowned = RegistrationCampaign.objects.create(slug="verification", title="No family")
        self._assert_reachable(unowned, 403)

    def test_campaign_outlives_its_deleted_cohort(self) -> None:
        campaign = RegistrationCampaign.objects.create(
            slug="stocks-old",
            title="Stocks",
            current_course=Cohort.objects.create(
                course=self.sma_course, slug="sma-old", identifier="old", title="Old", year=2020
            ),
        )
        Cohort.objects.filter(slug="sma-old").delete()
        campaign.refresh_from_db()
        self.assertIsNone(campaign.current_course)
        self._assert_reachable(campaign, 200)

    def test_open_campaign_follows_the_cohort_it_now_promotes(self) -> None:
        self.sma_campaign.current_course = self.de_cohort
        self.sma_campaign.save(update_fields=["current_course"])
        self.sma_campaign.refresh_from_db()
        self.assertEqual(self.sma_campaign.owning_course, self.de_course)
        self._assert_reachable(self.sma_campaign, 403)

    def test_backfill_records_only_promoted_families(self) -> None:
        backfill = import_module("courses.migrations.0097_backfill_campaign_owning_course")
        stopped = RegistrationCampaign.objects.create(slug="stopped", title="Stopped")
        RegistrationCampaign.objects.update(owning_course=None)
        backfill.record_owning_course(apps, SimpleNamespace(connection=connection))
        owners = dict(RegistrationCampaign.objects.values_list("slug", "owning_course__slug"))
        self.assertEqual(
            owners,
            {"sma-zoomcamp": "sma-zoomcamp", "de-zoomcamp": "de-zoomcamp", stopped.slug: None},
        )
