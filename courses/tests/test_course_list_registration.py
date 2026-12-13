from __future__ import annotations

import pickle
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import caches
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from content.tests.test_public_page_query_budgets import _drop_process_caches
from core.page_cache import (
    CONTENT_FAMILY,
    EVENTS_FAMILY,
    KNOWLEDGE_BASE_FAMILY,
    PAGE_CACHE_TABLE,
    invalidate_anonymous_page_cache,
    reset_page_cache_state,
)
from core.shared_public_cache import _manifest_key
from courses.models import (
    Cohort,
    Course,
    Enrollment,
    Homework,
    HomeworkState,
    Project,
    ProjectSubmission,
    Question,
    Submission,
)
from courses.models.cohort import CourseRegistration, RegistrationCampaign
from courses.registration_confirmation import _confirmed
from courses.services.invite_links import invite_code_for
from courses.services.learner_state import _entry_key as _learner_entry_key
from courses.services.learner_state import get_learner_state
from courses.tests.course_list_base import CourseListViewTestBase
from courses.views import course_list as course_list_view
from courses.views.course_list_user_state import _viewer_entry_key
from test_support.cache_calls import count_cache_calls


class CourseListRegistrationTest(CourseListViewTestBase):
    """The catalogue registers on this site, or does not offer registration at all.

    The previous assertion pinned ``Cohort.registration_url`` -- the course management
    platform's own campaign page -- into the catalogue card.  A card that links there
    sends a reader off the site that is replacing it, and it did so whenever a start date
    was in the future regardless of whether this site could take the registration.
    """

    def _open_course(self):
        self.course.start_date = timezone.localdate() + timezone.timedelta(days=7)
        self.course.end_date = timezone.localdate() + timezone.timedelta(days=77)
        self.course.registration_url = "https://courses.datatalks.club/register/test-course/"
        self.course.save()

    def test_course_list_leaves_registration_to_the_course_page(self):
        # Owner (2026-12): the catalogue's hero opened one course's registration
        # form ("what??? ... the courses page is not the DE course page").  The
        # catalogue links each course's own page, which carries its registration.
        self._open_course()
        campaign = RegistrationCampaign.objects.create(
            slug="test-course",
            title="Test Course",
            current_course=self.course,
        )

        response = self.course_list_response()

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, f'href="/courses/register/{campaign.slug}/"')
        self.assertContains(response, f'href="/courses/{self.course.course.slug}"')
        self.assertNotContains(response, self.course.registration_url)

    def test_course_list_never_links_registration_off_this_site(self):
        self._open_course()

        response = self.course_list_response()

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, self.course.registration_url)

    def test_signed_in_list_skips_enrolled_snapshot_but_keeps_unconfirmed_banner(self):
        """Warm /courses serves per-user marks and the unconfirmed banner with 0 SQL.

        ``GET /courses`` marks enrolled/registered cohorts and loads the
        unconfirmed-email banner via the cached viewer / ``learner_state``
        snapshot, so once warmed a signed-in render runs no enrollment or
        registration queries while preserving the unconfirmed banner context.
        """

        user = get_user_model().objects.create_user(
            username="catalog-member", email="catalog-member@example.com", password="x"
        )
        self.client.force_login(user)
        campaign = RegistrationCampaign.objects.create(
            slug="catalog-banner",
            title="Catalog Banner",
            current_course=self.course,
            is_active=True,
        )
        CourseRegistration.objects.create(
            campaign=campaign,
            course=self.course,
            user=user,
            email=user.email,
            email_normalized=user.email.lower(),
            name="Catalog Member",
            country="Germany",
            region="Europe",
            role=CourseRegistration.Role.DATA_ENGINEER,
            email_confirmed=False,
        )

        # Warm the shared catalogue and viewer value first.
        self.course_list_response()

        with CaptureQueriesContext(connection) as queries:
            response = self.course_list_response()

        self.assertEqual(response.status_code, 200)
        self.assertIn("unconfirmed_registrations", response.context)
        self.assertEqual(len(response.context["unconfirmed_registrations"]), 1)
        enrollment_reads = [
            query
            for query in queries
            if 'FROM "courses_enrollment"' in query["sql"] and "student" in query["sql"]
        ]
        self.assertEqual(enrollment_reads, [])
        registration_reads = [
            query for query in queries if 'FROM "courses_courseregistration"' in query["sql"]
        ]
        self.assertEqual(registration_reads, [])

    def test_open_registration_counts_batch_into_one_grouped_query(self):
        """Two open cohorts share one grouped COUNT, not one COUNT each."""

        from courses.views.course_list import batch_registered_learner_counts

        self._open_course()
        other = self.create_archived_course_fixture()
        other.finished = False
        other.start_date = timezone.localdate() + timezone.timedelta(days=7)
        other.end_date = timezone.localdate() + timezone.timedelta(days=77)
        other.save()
        for cohort in (self.course, other):
            campaign = RegistrationCampaign.objects.create(
                slug=f"batch-{cohort.slug}",
                title=f"Batch {cohort.slug}",
                current_course=cohort,
                is_active=True,
            )
            cohort.registration_campaign = campaign
        user = get_user_model().objects.create_user(
            username="batch-counter", email="batch-counter@example.com", password="x"
        )
        campaign = self.course.registration_campaign
        CourseRegistration.objects.create(
            campaign=campaign,
            course=self.course,
            user=user,
            email=user.email,
            email_normalized=user.email.lower(),
            name="Batch Counter",
            country="Germany",
            region="Europe",
            role=CourseRegistration.Role.DATA_ENGINEER,
            email_confirmed=True,
        )

        with CaptureQueriesContext(connection) as queries:
            batch_registered_learner_counts([self.course, other])

        count_queries = [query for query in queries if "COUNT" in query["sql"].upper()]
        self.assertLessEqual(len(count_queries), 1)
        self.assertEqual(self.course.index_registered, 1)
        self.assertEqual(other.index_registered, 0)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class SignedInCourseListRenderBudgetTests(TestCase):
    """Payload, query, cache-call and template-reverse budgets for GET /courses."""

    SHARED_PAYLOAD_MAX_BYTES = 32_768
    WARM_SQL_BUDGET = 2
    WARM_CACHE_BUDGET = 5

    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()
        caches["default"].clear()
        self.addCleanup(reset_page_cache_state)
        self.addCleanup(caches["default"].clear)

        today = timezone.localdate()
        now = timezone.now()
        self.cohorts: list[Cohort] = []
        self.campaigns: list[RegistrationCampaign] = []
        slugs = (
            "de-zoomcamp",
            "ml-zoomcamp",
            "llm-zoomcamp",
            "mlops-zoomcamp",
            "ai-dev-tools-zoomcamp",
        )
        for index, slug in enumerate(slugs):
            family = Course.objects.create(
                slug=slug,
                title=f"Family {slug}",
                outcome=f"Ship production systems in {slug}.",
                starting_point="LONG_STARTING_POINT " * 400,
                prerequisites="LONG_PREREQUISITES " * 400,
                project_summary="LONG_PROJECT_SUMMARY " * 400,
                visible=True,
            )
            past = Cohort.objects.create(
                course=family,
                slug=f"{slug}-2025",
                identifier="2025",
                year=2025,
                title=f"{family.title} 2025",
                finished=True,
                visible=True,
            )
            is_open = index % 2 == 1
            live = Cohort.objects.create(
                course=family,
                slug=f"{slug}-2026",
                identifier="2026",
                year=2026,
                title=f"{family.title} 2026",
                start_date=today + timedelta(days=21 if is_open else -14),
                end_date=today + timedelta(days=90),
                registration_url=f"https://courses.datatalks.club/register/{slug}/"
                if is_open
                else "",
                visible=True,
            )
            for cohort in (past, live):
                Homework.objects.create(
                    course=cohort,
                    slug=f"hw-{cohort.slug}",
                    title=f"Homework {cohort.slug}",
                    description="HUGE_HOMEWORK_DESCRIPTION " * 600,
                    instructions_markdown="HUGE_HOMEWORK_MARKDOWN " * 1200,
                    due_date=now + timedelta(days=10),
                    state=HomeworkState.OPEN.value,
                )
                Project.objects.create(
                    course=cohort,
                    slug=f"proj-{cohort.slug}",
                    title=f"Project {cohort.slug}",
                    description="HUGE_PROJECT_DESCRIPTION " * 1200,
                    submission_due_date=now + timedelta(days=30),
                    peer_review_due_date=now + timedelta(days=37),
                )
            campaign = RegistrationCampaign.objects.create(
                slug=slug,
                title=family.title,
                current_course=live,
                is_active=True,
                marketing_markdown="HUGE_CAMPAIGN_MARKDOWN " * 1200,
                application_notice="HUGE_CAMPAIGN_NOTICE " * 400,
            )
            self.cohorts.append(live)
            self.campaigns.append(campaign)

        users = get_user_model()
        self.user = users.objects.create_user(
            username="speed-catalog-user",
            email="speed-catalog-user@example.invalid",
            password="x",
        )
        self.enrolled_cohort = self.cohorts[0]
        self.registered_cohort = self.cohorts[1]
        self.registered_campaign = self.campaigns[1]
        self.unconfirmed_campaign = self.campaigns[3]
        self.unconfirmed_cohort = self.cohorts[3]

        enrollment = Enrollment.objects.create(student=self.user, course=self.enrolled_cohort)
        CourseRegistration.objects.create(
            campaign=self.registered_campaign,
            course=self.registered_cohort,
            user=self.user,
            email=self.user.email,
            email_normalized=self.user.email.lower(),
            name="Speed Learner",
            email_confirmed=True,
            email_confirmation_confirmed_at=now,
        )
        self.unconfirmed_registration = CourseRegistration.objects.create(
            campaign=self.unconfirmed_campaign,
            course=self.unconfirmed_cohort,
            user=self.user,
            email=self.user.email,
            email_normalized=self.user.email.lower(),
            name="Speed Learner",
            email_confirmed=False,
        )
        invite_code_for(self.user)
        hw = self.enrolled_cohort.homework_set.first()
        assert hw is not None
        Question.objects.create(
            homework=hw,
            text="Q1",
            question_type="MC",
            possible_answers="a\nb",
            correct_answer="1",
            scores_for_correct_answer=1,
        )
        Submission.objects.create(
            homework=hw,
            student=self.user,
            enrollment=enrollment,
            total_score=1,
        )
        proj = self.enrolled_cohort.project_set.first()
        assert proj is not None
        ProjectSubmission.objects.create(
            project=proj,
            student=self.user,
            enrollment=enrollment,
            github_link="https://github.com/example/speed-repo",
            commit_id="a" * 7,
            passed=True,
        )
        self.client.force_login(self.user)
        self.path = reverse("course_list")

    def _app_sql(self, captured: CaptureQueriesContext) -> list[str]:
        return [
            query["sql"]
            for query in captured.captured_queries
            if PAGE_CACHE_TABLE not in query["sql"]
        ]

    def test_shared_payload_stays_compact_despite_large_assignment_and_campaign_blobs(self) -> None:
        ctx, courses = course_list_view.public_course_list_context()
        blob = pickle.dumps((ctx, courses), pickle.HIGHEST_PROTOCOL)

        self.assertLessEqual(len(blob), self.SHARED_PAYLOAD_MAX_BYTES)
        for cohort in courses:
            self.assertFalse(getattr(cohort, "_prefetched_objects_cache", None))
        for marker in (
            b"HUGE_HOMEWORK_MARKDOWN",
            b"HUGE_HOMEWORK_DESCRIPTION",
            b"HUGE_PROJECT_DESCRIPTION",
            b"HUGE_CAMPAIGN_MARKDOWN",
            b"HUGE_CAMPAIGN_NOTICE",
            b"LONG_STARTING_POINT",
            b"LONG_PREREQUISITES",
            b"LONG_PROJECT_SUMMARY",
        ):
            self.assertNotIn(marker, blob)

    @override_settings(SHARED_PUBLIC_FAMILY_AUDIT=True)
    def test_manifest_lists_only_course_list_and_passes_family_audit(self) -> None:
        self.assertEqual(self.client.get(self.path).status_code, 200)

        manifest = caches["anonymous_pages"].get(_manifest_key(self.path))
        self.assertIsInstance(manifest, dict)
        keys = manifest["keys"]
        self.assertEqual(len(keys), 1, keys)
        self.assertIn(":course-list:", keys[0])
        self.assertNotIn("all-active-campaigns", keys[0])

        for family in (EVENTS_FAMILY, CONTENT_FAMILY, KNOWLEDGE_BASE_FAMILY):
            invalidate_anonymous_page_cache(family=family)
        with mock.patch.object(
            course_list_view,
            "public_course_list_context",
            wraps=course_list_view.public_course_list_context,
        ) as builder:
            self.assertEqual(self.client.get(self.path).status_code, 200)
        self.assertEqual(builder.call_count, 0)

    def test_warm_post_expiry_and_cold_viewer_query_budgets(self) -> None:
        # Warm shared entry, viewer entry, and process-local template fragments.
        self.assertEqual(self.client.get(self.path).status_code, 200)
        self.assertEqual(self.client.get(self.path).status_code, 200)

        with CaptureQueriesContext(connection) as warm_q, count_cache_calls() as warm_calls:
            warm_resp = self.client.get(self.path)
        self.assertEqual(warm_resp.status_code, 200)
        warm_sql = self._app_sql(warm_q)
        self.assertLessEqual(len(warm_sql), self.WARM_SQL_BUDGET, warm_sql)
        self.assertLessEqual(warm_calls.total, self.WARM_CACHE_BUDGET, warm_calls)
        self.assertEqual(len(warm_resp.context["unconfirmed_registrations"]), 1)

        # Simulate 60s LearnerState TTL expiry while course-list-viewer stays warm.
        caches["default"].delete(_learner_entry_key(self.user.pk))
        with CaptureQueriesContext(connection) as post_60_q:
            post_60_resp = self.client.get(self.path)
        self.assertEqual(post_60_resp.status_code, 200)
        post_60_sql = self._app_sql(post_60_q)
        self.assertLessEqual(len(post_60_sql), self.WARM_SQL_BUDGET, post_60_sql)

        # Simulate cold user (both LearnerState and course-list-viewer absent):
        # only Enrollment + CourseRegistration may run, never the 8 coursework tables.
        caches["default"].delete(_viewer_entry_key(self.user.pk))
        with CaptureQueriesContext(connection) as cold_user_q:
            cold_user_resp = self.client.get(self.path)
        self.assertEqual(cold_user_resp.status_code, 200)
        cold_user_sql = self._app_sql(cold_user_q)
        for forbidden_table in (
            "courses_submission",
            "courses_answer",
            "courses_projectsubmission",
            "cb_homework_steps_homeworkdraft",
            "courses_unitreadstate",
            "courses_sharedlessonreadstate",
            "courses_invitecode",
        ):
            self.assertFalse(
                any(f'FROM "{forbidden_table}"' in sql for sql in cold_user_sql),
                f"{forbidden_table} queried on cold /courses viewer: {cold_user_sql}",
            )
        self.assertLessEqual(len(cold_user_sql), self.WARM_SQL_BUDGET + 2, cold_user_sql)

        # When LearnerState is warm in Redis and course-list-viewer is absent,
        # /courses reuses LearnerState directly with 0 extra SQL.
        from core.request_cache import bind_request_memo, reset_request_memo

        token = bind_request_memo(read_path=self.path)
        try:
            self.assertIsNotNone(get_learner_state(self.user))
        finally:
            reset_request_memo(token)
        caches["default"].delete(_viewer_entry_key(self.user.pk))

        with CaptureQueriesContext(connection) as reuse_q:
            reuse_resp = self.client.get(self.path)
        self.assertEqual(reuse_resp.status_code, 200)
        reuse_sql = self._app_sql(reuse_q)
        self.assertLessEqual(len(reuse_sql), self.WARM_SQL_BUDGET, reuse_sql)
        self.assertEqual(len(reuse_resp.context["unconfirmed_registrations"]), 1)

    def test_enrollment_and_confirmation_writes_retire_viewer_cache_immediately(self) -> None:
        first = self.client.get(self.path)
        self.assertEqual(first.status_code, 200)
        self.assertIn(b"Confirm your email", first.content)

        target_cohort = self.cohorts[2]
        Enrollment.objects.create(student=self.user, course=target_cohort)

        after_enroll = self.client.get(self.path)
        marked = {
            c.pk: getattr(c, "is_enrolled", False)
            for c in [
                *after_enroll.context["active_courses"],
                *after_enroll.context["open_registration_courses"],
            ]
        }
        self.assertTrue(marked[target_cohort.pk])

        now = timezone.now()
        CourseRegistration.objects.filter(pk=self.unconfirmed_registration.pk).update(
            email_confirmed=True,
            email_confirmation_confirmed_at=now,
        )
        self.unconfirmed_registration.refresh_from_db()
        _confirmed(CourseRegistration, self.unconfirmed_registration, now)

        after_confirm = self.client.get(self.path)
        self.assertEqual(after_confirm.context["unconfirmed_registrations"], [])
        self.assertNotIn(b"Confirm your email", after_confirm.content)

    @override_settings(SHOW_WRAPPED=True)
    def test_template_has_no_url_tags_and_precomputed_links_match_urlconf(self) -> None:
        template_source = (
            Path(__file__).resolve().parents[1] / "templates" / "courses" / "course_list.html"
        ).read_text(encoding="utf-8")
        self.assertNotIn("{% url", template_source)

        first = self.client.get(self.path)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.context["slack_url"], reverse("slack"))
        self.assertEqual(
            first.context["wrapped_url"],
            reverse("wrapped", args=[first.context["wrapped_year"]]),
        )
        for mascot in first.context["hero_collage"]:
            self.assertEqual(
                mascot["family_url"],
                reverse("course_family", args=[mascot["family_slug"]]),
            )
        for entry in first.context["catalog_cards"]:
            self.assertEqual(
                entry.family_url,
                reverse("course_family", args=[entry.family.slug]),
            )

        with mock.patch.object(
            course_list_view,
            "illustration_pair",
            wraps=course_list_view.illustration_pair,
        ) as pair_spy:
            repeat = self.client.get(self.path)
        self.assertEqual(repeat.status_code, 200)
        self.assertEqual(pair_spy.call_count, 0)
