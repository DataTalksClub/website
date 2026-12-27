from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest.mock import patch

from community_base.coursework.deadlines import DeadlineAction, DeadlineStage, close_due_deadlines
from community_base.jobs.models import JobIntent
from community_base.jobs.registry import JobContext
from django.conf import settings
from django.test import TestCase

from accounts.models import User
from core.models import AuditEvent
from courses.coursework_opening_jobs import open_scheduled_coursework
from courses.models.certificate import (
    AutomatedCertificateIssue,
    CertificateSigner,
    CertificateTemplate,
)
from courses.models.cohort import Cohort, Course, DeliveryMode, Enrollment
from courses.models.homework import Homework, HomeworkState
from courses.models.project import (
    PeerReview,
    PeerReviewState,
    Project,
    ProjectState,
    ProjectSubmission,
)
from courses.project_assignment import PEER_REVIEW_WINDOW
from courses.scoring_jobs import score_homework_job
from courses.services.certificate_queue import ISSUE_HANDLER, issue_chunk
from courses.services.deadline_automation import DeadlineBackend
from courses.services.deadline_availability import (
    homework_accepting_submissions,
    project_accepting_reviews,
    project_accepting_submissions,
)

NOW = datetime(2026, 12, 12, 12, tzinfo=UTC)
ACTIVATED = NOW - timedelta(days=2)
GRACE_CUTOFF = NOW - timedelta(hours=12)


class DeadlineAutomationTests(TestCase):
    def setUp(self) -> None:
        config = {
            **settings.COMMUNITY_BASE,
            "COURSEWORK_DEADLINE_START_AT": ACTIVATED.isoformat(),
            "JOBS_BACKEND": "sync",
            "JOBS_PARALLEL_HANDLERS": (
                "coursework.deadline_action",
                "courses.certificates-issue",
            ),
        }
        self.enterContext(self.settings(COMMUNITY_BASE=config))
        self.enterContext(patch("django.utils.timezone.now", return_value=NOW))
        self.course = Course.objects.create(slug="deadline-course", title="Deadline course")
        self.cohort = Cohort.objects.create(
            course=self.course,
            slug="deadline-course-2026",
            title="Deadline course",
            year=2026,
        )

    def homework(self, slug: str, deadline: datetime, *, cohort: Cohort | None = None) -> Homework:
        return Homework.objects.create(
            course=cohort or self.cohort, slug=slug, title=slug, due_date=deadline
        )

    def project(
        self, slug: str, submit_due: datetime, review_due: datetime, **kwargs: Any
    ) -> Project:
        return Project.objects.create(
            course=self.cohort,
            slug=slug,
            title=slug,
            submission_due_date=submit_due,
            peer_review_due_date=review_due,
            **kwargs,
        )

    def test_scheduled_opening_is_live_only_bounded_and_idempotent(self) -> None:
        self.cohort.start_date = NOW.date() - timedelta(days=1)
        self.cohort.save(update_fields=["start_date"])
        soon = NOW + timedelta(days=1)
        later = soon + timedelta(days=7)
        homework = Homework.objects.create(
            course=self.cohort,
            slug="scheduled",
            title="Scheduled",
            due_date=soon,
            opens_at=NOW,
            state=HomeworkState.CLOSED.value,
        )
        project = self.project(
            "scheduled", soon, later, opens_at=NOW, state=ProjectState.CLOSED.value
        )
        for slug, due, opens_at in (
            ("manual", soon, None),
            ("future", soon, NOW + timedelta(seconds=1)),
            ("expired", NOW, NOW - timedelta(seconds=1)),
        ):
            Homework.objects.create(
                course=self.cohort,
                slug=slug,
                title=slug,
                due_date=due,
                opens_at=opens_at,
                state=HomeworkState.CLOSED.value,
            )
        archived = Cohort.objects.create(
            course=self.course,
            slug="archived",
            title="Archived",
            year=2025,
            start_date=self.cohort.start_date,
            finished=True,
        )
        Homework.objects.create(
            course=archived,
            slug="scheduled",
            title="Archived homework",
            due_date=soon,
            opens_at=NOW,
            state=HomeworkState.CLOSED.value,
        )

        with patch("courses.coursework_opening_jobs.get_automation_policy") as policy:
            policy.return_value.enabled = False
            self.assertEqual(open_scheduled_coursework(cast(JobContext, None), {}), 0)
            policy.return_value.enabled = True
            self.assertEqual(open_scheduled_coursework(cast(JobContext, None), {}), 2)
            self.assertEqual(open_scheduled_coursework(cast(JobContext, None), {}), 0)

        homework.refresh_from_db()
        project.refresh_from_db()
        self.assertTrue(homework_accepting_submissions(homework))
        self.assertTrue(project_accepting_submissions(project))
        self.assertIsNone(homework.opens_at)
        self.assertIsNone(project.opens_at)
        self.assertEqual(Homework.objects.filter(state=HomeworkState.CLOSED.value).count(), 4)
        self.assertEqual(
            AuditEvent.objects.filter(action__endswith=".opened_on_schedule").count(), 2
        )
        self.assertFalse(JobIntent.objects.exists())

    def test_sweep_uses_elapsed_grace_and_skips_historical_and_self_paced_work(self) -> None:
        past = self.homework("past", ACTIVATED - timedelta(seconds=1))
        grace = self.homework("grace", GRACE_CUTOFF + timedelta(seconds=1))
        due = self.homework("due", GRACE_CUTOFF)
        practice_course = Course.objects.create(slug="practice-course", title="Practice course")
        practice = Cohort.objects.create(
            course=practice_course,
            slug="deadline-course-self-paced",
            title="Practice",
            year=2026,
            identifier="self-paced",
            delivery_mode=DeliveryMode.SELF_PACED,
        )
        self_paced = self.homework("practice", GRACE_CUTOFF, cohort=practice)

        self.assertTrue(homework_accepting_submissions(grace))
        self.assertFalse(homework_accepting_submissions(due))
        self.assertEqual(close_due_deadlines()[DeadlineStage.HOMEWORK], 1)
        self.assertEqual(close_due_deadlines()[DeadlineStage.HOMEWORK], 0)
        due.refresh_from_db()
        self.assertEqual(due.state, HomeworkState.SCORED.value)
        for item in (past, grace, self_paced):
            item.refresh_from_db()
            self.assertEqual(item.state, HomeworkState.OPEN.value)
        self.assertEqual(
            JobIntent.objects.filter(
                handler="coursework.deadline_action",
                payload={"action": "homework_results", "target_id": due.pk},
            ).count(),
            1,
        )

    def test_staff_homework_score_and_rescore_share_the_scheduled_followup(self) -> None:
        homework = self.homework("manual", GRACE_CUTOFF)
        score_homework_job(None, {"homework_id": homework.pk})
        score_homework_job(None, {"homework_id": homework.pk, "force": True})
        self.assertEqual(close_due_deadlines()[DeadlineStage.HOMEWORK], 0)
        self.assertEqual(
            JobIntent.objects.filter(
                handler="coursework.deadline_action",
                payload={"action": "homework_results", "target_id": homework.pk},
            ).count(),
            1,
        )

    def test_empty_project_closes_both_phases_at_their_respective_deadlines(self) -> None:
        project = self.project("empty", GRACE_CUTOFF, GRACE_CUTOFF + timedelta(seconds=1))
        self.assertFalse(project_accepting_submissions(project))
        closed = close_due_deadlines()
        self.assertEqual(closed[DeadlineStage.PROJECT_SUBMISSION], 1)
        self.assertEqual(closed[DeadlineStage.PROJECT_REVIEW], 0)
        project.refresh_from_db()
        self.assertEqual(project.state, ProjectState.PEER_REVIEWING.value)
        self.assertTrue(project_accepting_reviews(project))
        with patch("django.utils.timezone.now", return_value=NOW + timedelta(seconds=1)):
            self.assertFalse(project_accepting_reviews(project))
            self.assertEqual(close_due_deadlines()[DeadlineStage.PROJECT_REVIEW], 1)
        project.refresh_from_db()
        self.assertEqual(project.state, ProjectState.COMPLETED.value)
        self.assertCountEqual(
            JobIntent.objects.filter(handler="coursework.deadline_action").values_list(
                "payload__action", flat=True
            ),
            ["peer_assignments", "project_results", "issue_certificates"],
        )

    def test_certificate_notice_targets_only_automatically_issued_enrollment(self) -> None:
        template = CertificateTemplate.objects.create(
            course=self.course,
            banner_template="dtc-cohort-certificate",
            banner_size="test-template",
            s3_bucket="test-template",
        )
        CertificateSigner.objects.create(
            cohort=self.cohort,
            instructor_name="Ada Teacher",
            instructor_title="Instructor",
            signature_image="data:image/png;base64,iVBORw0KGgo=",
        )
        project = self.project(
            "finished",
            GRACE_CUTOFF - timedelta(days=1),
            GRACE_CUTOFF,
            state=ProjectState.COMPLETED.value,
        )
        students = [
            User.objects.create_user(username=f"user-{idx}", email=f"person-{idx}@example.test")
            for idx in range(2)
        ]
        existing, new = (
            Enrollment.objects.create(
                student=student, course=self.cohort, certificate_name="Ada Learner"
            )
            for student in students
        )
        existing.certificate_url = "https://example.test/legacy.pdf"
        existing.save(update_fields=["certificate_url"])
        for enrollment in (existing, new):
            ProjectSubmission.objects.create(
                project=project, student=enrollment.student, enrollment=enrollment, passed=True
            )
        backend = DeadlineBackend()
        with (
            patch("courses.services.certificates.render", return_value=b"synthetic pdf"),
            patch("courses.services.certificate_queue._s3_client") as s3,
        ):
            # The queue sends its own notices, so the action never asks for the notice job.
            self.assertFalse(backend.run_action(DeadlineAction.ISSUE_CERTIFICATES, project.pk))
            self.assertFalse(backend.run_action(DeadlineAction.ISSUE_CERTIFICATES, project.pk))
            self.assertEqual(JobIntent.objects.filter(handler=ISSUE_HANDLER).count(), 1)
            issue_chunk(project)
            issue_chunk(project)
        self.assertEqual(s3.return_value.put_object.call_count, 2)
        issue = AutomatedCertificateIssue.objects.get(project=project)
        self.assertEqual(issue.enrollment_id, new.pk)
        self.assertTrue(issue.certificate_url.startswith(template.url_base))
        existing.refresh_from_db()
        self.assertEqual(existing.certificate_url, "https://example.test/legacy.pdf")
        with patch("courses.services.deadline_notices.submit_batch") as send:
            backend.run_action(DeadlineAction.CERTIFICATE_NOTICES, project.pk)
        send.assert_called_once()
        (batch,) = send.call_args.args
        self.assertEqual(batch.idempotency_key, f"deadline-certificates:{project.pk}")
        self.assertEqual(len(batch.members), 1)
        self.assertEqual(batch.members[0].delivery.recipient_email, new.student.email)
        # The email opens the certificate's public page (PDF plus share panel).
        from courses.certificate_pages import certificate_page_url

        self.assertEqual(
            batch.members[0].context["certificate_url"],
            certificate_page_url(issue.certificate_url),
        )

    def test_submissions_assign_at_grace_cutoff_and_dated_reviews_score_after_their_grace(
        self,
    ) -> None:
        self.cohort.project_passing_score = 1
        self.cohort.save(update_fields=["project_passing_score"])
        review_due = NOW + timedelta(days=4)
        project = self.project(
            "graded",
            GRACE_CUTOFF,
            review_due,
            number_of_peers_to_evaluate=1,
            evaluation_criteria=[
                {
                    "id": "test",
                    "title": "Project works",
                    "type": "scale",
                    "options": [{"text": "No", "points": 0}, {"text": "Yes", "points": 2}],
                }
            ],
        )
        for index in range(2):
            user = User.objects.create_user(
                username=f"user-{index}", email=f"p{index}@example.test"
            )
            enrollment = Enrollment.objects.create(student=user, course=self.cohort)
            ProjectSubmission.objects.create(project=project, student=user, enrollment=enrollment)
        self.assertEqual(close_due_deadlines()[DeadlineStage.PROJECT_SUBMISSION], 1)
        project.refresh_from_db()
        self.assertEqual(project.peer_review_due_date, review_due)
        reviews = PeerReview.objects.filter(submission_under_evaluation__project=project)
        self.assertEqual(reviews.count(), 2)
        reviews.update(state=PeerReviewState.SUBMITTED.value, criteria_scores={"test": 1})
        with patch("django.utils.timezone.now", return_value=review_due + timedelta(hours=12)):
            self.assertEqual(close_due_deadlines()[DeadlineStage.PROJECT_REVIEW], 1)
        project.refresh_from_db()
        self.assertTrue(project.results_final)
        self.assertEqual(project.projectsubmission_set.filter(passed=True).count(), 2)

    def test_worker_outage_past_both_cutoffs_gives_new_reviews_a_full_window(self) -> None:
        project = self.project(
            "delayed",
            GRACE_CUTOFF - timedelta(hours=2),
            GRACE_CUTOFF - timedelta(hours=1),
            number_of_peers_to_evaluate=1,
            evaluation_criteria=[
                {
                    "id": "test",
                    "title": "Project works",
                    "type": "scale",
                    "options": [{"text": "No", "points": 0}, {"text": "Yes", "points": 2}],
                }
            ],
        )
        for index in range(2):
            user = User.objects.create_user(
                username=f"user-{index}", email=f"p{index}@example.test"
            )
            enrollment = Enrollment.objects.create(student=user, course=self.cohort)
            ProjectSubmission.objects.create(project=project, student=user, enrollment=enrollment)
        result = close_due_deadlines()
        self.assertEqual(result[DeadlineStage.PROJECT_SUBMISSION], 1)
        self.assertEqual(result[DeadlineStage.PROJECT_REVIEW], 0)
        project.refresh_from_db()
        self.assertEqual(project.state, ProjectState.PEER_REVIEWING.value)
        self.assertEqual(project.peer_review_due_date, NOW + PEER_REVIEW_WINDOW)
        published_due = GRACE_CUTOFF - timedelta(hours=1)
        self.assertEqual(project.review_deadline_rescheduled_from, published_due)
