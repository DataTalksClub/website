import pickle
from unittest import mock, skipUnless

from community_base.jobs.models import JobIntent
from community_base.mail.models import EmailDelivery
from django.conf import settings
from django.core.cache import caches
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.session_store import combined_cycle_write
from core.db_router import READ_YOUR_OWN_WRITES_COOKIE
from core.models import MailTemplatePublication
from core.request_phases import DBP_N_KEY
from core.runtime_config import reset_runtime_settings_cache
from courses.models import Cohort, Enrollment, Project, ProjectSubmission, User
from courses.models.cohort import CourseRegistration, RegistrationCampaign
from courses.models.learner_profile import LearnerProfile
from courses.services.learner_state import _user_stamp_key
from courses.services.member_home_cache import member_home_key
from courses.tests.project_submission_view_base import ProjectSubmissionViewTestBase
from courses.versioned_cache import PROJECT_LIST_ROWS_CACHE

PROJECT_CONFIRMATION = "project-submission-confirmation"
ENROLLMENT_CONFIRMATION = "enrollment-confirmation"


class ProjectSubmissionConfirmationTestCase(ProjectSubmissionViewTestBase):
    @override_settings(PUBLIC_BASE_URL="")
    def test_project_submission_sends_confirmation_email(self):
        response = self.post_project(self.project_confirmation_data(), execute_callbacks=True)
        self.assert_project_confirmation_email(response)

    def test_project_submission_sends_without_a_stored_preference(self):
        response = self.post_project(self.project_submission_data(), execute_callbacks=True)

        self.assertEqual(response.status_code, 302)
        delivery = EmailDelivery.objects.get(purpose=PROJECT_CONFIRMATION)
        self.assertEqual(delivery.recipient_email, "test@test.com")
        self.assertEqual(delivery.category, "submission-results")

    @override_settings(RELAY_TRANSACTIONAL_DRY_RUN=True)
    def test_dry_run_records_a_suppressed_confirmation_without_a_job(self):
        response = self.post_project(self.project_submission_data(), execute_callbacks=True)

        self.assertEqual(response.status_code, 302)
        delivery = EmailDelivery.objects.get(purpose=PROJECT_CONFIRMATION)
        self.assertEqual(delivery.state, EmailDelivery.State.SUPPRESSED)
        self.assertEqual(delivery.reason_code, "transactional_dry_run")
        self.assertIsNone(delivery.job_id)

    def test_registration_gate_requires_an_approved_matching_email(self):
        self.course.requires_registration_approval = True
        self.course.save(update_fields=["requires_registration_approval"])
        campaign = RegistrationCampaign.objects.create(
            slug="project-approval", title="Project enrollment", current_course=self.course
        )
        registration = CourseRegistration.objects.create(
            campaign=campaign,
            course=self.course,
            email=self.user.email.upper(),
            status=CourseRegistration.Status.PENDING,
        )

        rejected = self.post_project(self.project_submission_data())

        self.assertEqual(rejected.status_code, 403)
        self.assertEqual(self.project_submission_count(), 0)
        registration.status = CourseRegistration.Status.APPROVED
        registration.save(update_fields=["status"])

        accepted = self.post_project(self.project_submission_data())

        self.assertEqual(accepted.status_code, 302)
        self.assertEqual(self.project_submission_count(), 1)


@skipUnless(combined_cycle_write("default"), "Statement and WAL budgets require PostgreSQL.")
@override_settings(RELAY_TRANSACTIONAL_DRY_RUN=False)
class ProjectSubmissionPostBudgetTests(TransactionTestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="project-learner", email="learner@example.com"
        )
        self.course = Cohort.objects.create(slug="budget-course", title="Budget course")
        self.project = Project.objects.create(
            course=self.course,
            slug="budget-project",
            title="Budget project",
            submission_due_date=timezone.now(),
            peer_review_due_date=timezone.now(),
        )
        self.path = reverse(
            "cohort_project",
            args=(self.course.course.slug, self.course.identifier, self.project.slug),
        )
        self.client.force_login(self.user)
        self.data = {
            "github_link": "https://github.com/example/project",
            "commit_id": "abc1234",
            "certificate_name": "Learner Example",
            "certificate_name_confirmed": "on",
        }

    def post_with_pin(self, **fields):
        # The POST itself must stay on the primary. A replica entry activates
        # the production router and real PostgreSQL WAL cookie in the client.
        with (
            mock.patch.dict(settings.DATABASES, {"replica": settings.DATABASES["default"]}),
            mock.patch("community_base.jobs.dispatch._best_effort_submit", return_value=True),
        ):
            return self.client.post(self.path, {**self.data, **fields})

    def test_first_submit_coalesces_writes_and_invalidates_after_commit(self):
        MailTemplatePublication.objects.create(key=PROJECT_CONFIRMATION, version=3)
        cache = caches["default"]
        user_id, project_id = self.user.pk, self.project.pk
        project_key = PROJECT_LIST_ROWS_CACHE._version_key(project_id)
        for key in (_user_stamp_key(user_id), project_key, member_home_key(user_id)):
            cache.set(key, "old")

        def batch_write(items):
            for key, (value, lifetime) in items.items():
                cache.set(key, pickle.loads(value), lifetime)

        reset_runtime_settings_cache()
        with (
            mock.patch.object(
                cache, "set_many_pickled", create=True, side_effect=batch_write
            ) as batch,
            mock.patch.object(cache, "delete", wraps=cache.delete) as delete,
        ):
            response = self.post_with_pin()

        self.assertEqual(response.status_code, 302)
        self.assertLessEqual(int(response.wsgi_request.META[DBP_N_KEY]), 10)
        self.assertRegex(
            response.cookies[READ_YOUR_OWN_WRITES_COOKIE].value, r"^[0-9A-F]+-[0-9A-F]+$"
        )
        batch.assert_called_once()
        delete.assert_called_once_with(member_home_key(user_id))
        self.assertNotEqual(cache.get(_user_stamp_key(user_id)), "old")
        self.assertNotEqual(cache.get(project_key), "old")
        self.assertIsNone(cache.get(member_home_key(user_id)))

        enrollment = Enrollment.objects.get(student=self.user, course=self.course)
        submission = ProjectSubmission.objects.get(student=self.user, project=self.project)
        self.assertEqual(submission.enrollment_id, enrollment.pk)
        self.assertEqual(
            LearnerProfile.objects.get(user=self.user).certificate_name, "Learner Example"
        )
        self.assertEqual(EmailDelivery.objects.count(), 2)
        for purpose in (ENROLLMENT_CONFIRMATION, PROJECT_CONFIRMATION):
            delivery = EmailDelivery.objects.get(purpose=purpose)
            self.assertEqual(delivery.state, EmailDelivery.State.PENDING)
            self.assertEqual(delivery.job.handler, "cb_mail.deliver")
            self.assertEqual(delivery.job.payload, {"delivery_id": str(delivery.pk)})
        delivery = EmailDelivery.objects.get(purpose=PROJECT_CONFIRMATION)
        self.assertEqual(delivery.template_version, 3)
        self.assertEqual(delivery.context_data["submission_id"], submission.pk)

    def test_update_keeps_project_score_and_queues_the_new_snapshot(self):
        self.assertEqual(self.post_with_pin().status_code, 302)
        existing = ProjectSubmission.objects.get(student=self.user, project=self.project)
        ProjectSubmission.objects.filter(pk=existing.pk).update(project_score=42)

        reset_runtime_settings_cache()
        response = self.post_with_pin(commit_id="def5678")

        self.assertEqual(response.status_code, 302)
        self.assertLessEqual(int(response.wsgi_request.META[DBP_N_KEY]), 10)
        updated = ProjectSubmission.objects.get(student=self.user, project=self.project)
        self.assertEqual(updated.pk, existing.pk)
        self.assertEqual(updated.project_score, 42)
        self.assertEqual(updated.commit_id, "def5678")
        self.assertEqual(EmailDelivery.objects.filter(purpose=ENROLLMENT_CONFIRMATION).count(), 1)
        contexts = EmailDelivery.objects.filter(purpose=PROJECT_CONFIRMATION).values_list(
            "context_data", flat=True
        )
        self.assertEqual(
            {context["submission_fields"][1]["value"] for context in contexts},
            {"abc1234", "def5678"},
        )

    def test_rejected_post_leaves_no_rows_or_pin(self):
        response = self.post_with_pin(commit_id="not-a-commit")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(READ_YOUR_OWN_WRITES_COOKIE, response.cookies)
        self.assertFalse(Enrollment.objects.filter(student=self.user).exists())
        self.assertFalse(ProjectSubmission.objects.filter(student=self.user).exists())
        self.assertFalse(LearnerProfile.objects.filter(user=self.user).exists())
        self.assertFalse(EmailDelivery.objects.exists())

    def test_mail_write_failure_rolls_back_project_enrollment_and_profile(self):
        with mock.patch(
            "courses.views.project_submission_edit.queue_project_submission_mail",
            side_effect=RuntimeError("test mail failure"),
        ):
            with self.assertRaisesMessage(RuntimeError, "test mail failure"):
                self.post_with_pin()

        self.assertFalse(Enrollment.objects.filter(student=self.user).exists())
        self.assertFalse(ProjectSubmission.objects.filter(student=self.user).exists())
        self.assertFalse(LearnerProfile.objects.filter(user=self.user).exists())
        self.assertFalse(JobIntent.objects.filter(handler="cb_mail.deliver").exists())
