from datetime import UTC, datetime, timedelta
from importlib import import_module
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from community_base.coursework.deadline_reminders import (
    REMINDER_HANDLER,
    ReminderCheckpoint,
    queue_due_reminders,
    run_deadline_reminder,
)
from community_base.coursework.deadlines import DeadlineStage
from community_base.jobs.models import JobIntent
from django.apps import apps
from django.conf import settings
from django.db import connection
from django.test import TestCase

from accounts.models import User
from course_management.relay_campaigns import RelayCampaignError
from courses.models.cohort import Cohort, Course, CurriculumSource, DeliveryMode, Enrollment
from courses.models.homework import Homework, Submission
from courses.models.project import (
    PeerReview,
    PeerReviewState,
    Project,
    ProjectState,
    ProjectSubmission,
)
from courses.services.deadline_reminders import ReminderBackend

NOW = datetime(2026, 12, 21, 12, tzinfo=UTC)
RELAY_REQUEST = "course_management.relay_campaigns._relay_request"


def _acknowledge(_method: str, _path: str, *, payload: dict[str, Any], session: Any) -> dict:
    return {
        "idempotency_key": payload["idempotency_key"],
        "template_key": payload["template_key"],
        "transient_recipient_list": {
            "key": payload["list"]["key"],
            "member_count": len(payload["members"]),
        },
    }


class DeadlineReminderAutomationTests(TestCase):
    def setUp(self) -> None:
        self.enterContext(
            self.settings(
                COMMUNITY_BASE={
                    **settings.COMMUNITY_BASE,
                    "COURSEWORK_DEADLINE_START_AT": "2026-12-10T00:00:00Z",
                }
            )
        )
        self.clock = self.enterContext(patch("django.utils.timezone.now", return_value=NOW))
        family = Course.objects.create(slug="deadline-course", title="Deadline course")
        self.cohort = Cohort.objects.create(
            course=family,
            slug="deadline-course-2026",
            title="Deadline course 2026",
            year=2026,
        )

    def enroll(self, name: str, **preferences: Any) -> Enrollment:
        user = User.objects.create(username=name, email=f"{name}@example.test", **preferences)
        return Enrollment.objects.create(course=self.cohort, student=user)

    def project_submission(
        self, project: Project, enrollment: Enrollment, **options: Any
    ) -> ProjectSubmission:
        return ProjectSubmission.objects.create(
            project=project, student=enrollment.student, enrollment=enrollment, **options
        )

    def homework(self) -> Homework:
        return Homework.objects.create(
            course=self.cohort, slug="week-one", title="Week one", due_date=NOW + timedelta(days=1)
        )

    def project(self, **fields: Any) -> Project:
        return Project.objects.create(
            course=self.cohort,
            slug="capstone",
            title="Capstone",
            **{
                "submission_due_date": NOW + timedelta(days=1),
                "peer_review_due_date": NOW + timedelta(days=5),
                **fields,
            },
        )

    def test_reminders_are_idempotent_and_recheck_submissions_and_preferences(self) -> None:
        homework = self.homework()
        project = self.project()
        completed_later = self.enroll("later")
        pending = self.enroll("pending", preferred_timezone="Europe/Berlin", first_name="Ada")
        self.enroll("optout", email_deadline_reminders=False)
        self.enroll("inactive", is_active=False)
        legacy = self.enroll("legacy")
        User.objects.filter(pk=legacy.student_id).update(email="legacy-invalid-address")
        self.project_submission(project, pending, volunteer_review_only=True)
        self.project_submission(project, completed_later)

        queued = queue_due_reminders()
        self.assertEqual(queued[DeadlineStage.HOMEWORK], 1)
        self.assertEqual(queued[DeadlineStage.PROJECT_SUBMISSION], 1)
        self.assertEqual(sum(queue_due_reminders().values()), 0)
        Submission.objects.create(
            homework=homework, enrollment=completed_later, student=completed_later.student
        )

        with patch(RELAY_REQUEST, side_effect=_acknowledge) as relay:
            for intent in JobIntent.objects.filter(handler=REMINDER_HANDLER).order_by("id"):
                run_deadline_reminder(None, intent.payload)

        self.assertEqual(relay.call_count, 2)
        paths = []
        for request in relay.call_args_list:
            self.assertEqual(
                request.args, ("POST", "/api/transient-recipient-lists/transactional-send")
            )
            payload = request.kwargs["payload"]
            self.assertEqual(payload["category_tag"], "deadline-reminders")
            self.assertNotIn("category", payload)
            self.assertEqual(
                [member["email"] for member in payload["members"]], ["pending@example.test"]
            )
            self.assertIn("13:00 Europe/Berlin", payload["members"][0]["metadata"]["deadline"])
            self.assertEqual(payload["members"][0]["metadata"]["user_name"], "Ada")
            self.assertEqual(payload["context"]["site_name"], "DataTalks.Club")
            paths.append(payload["context"]["course_url"])
        self.assertTrue(any("week-one" in path for path in paths))
        self.assertTrue(any("capstone" in path for path in paths))

    def test_peer_reminders_follow_actual_opening_and_only_missing_required_reviews(self) -> None:
        project = self.project(
            state=ProjectState.PEER_REVIEWING.value,
            peer_review_opened_at=NOW - timedelta(days=4),
            peer_review_due_date=NOW + timedelta(days=4),
        )
        pending = self.project_submission(project, self.enroll("pending"))
        finished = self.project_submission(project, self.enroll("finished"))
        optional_only = self.project_submission(project, self.enroll("optional"))
        PeerReview.objects.create(reviewer=pending, submission_under_evaluation=finished)
        PeerReview.objects.create(
            reviewer=finished,
            submission_under_evaluation=pending,
            state=PeerReviewState.SUBMITTED.value,
        )
        PeerReview.objects.create(
            reviewer=finished, submission_under_evaluation=optional_only, optional=True
        )

        self.assertEqual(queue_due_reminders()[DeadlineStage.PROJECT_REVIEW], 1)
        midpoint = JobIntent.objects.get(handler=REMINDER_HANDLER)
        self.assertEqual(midpoint.payload["checkpoint"], ReminderCheckpoint.MIDPOINT)
        self.clock.return_value = NOW + timedelta(days=3)
        self.assertEqual(queue_due_reminders()[DeadlineStage.PROJECT_REVIEW], 1)
        day_before = JobIntent.objects.get(
            handler=REMINDER_HANDLER, payload__checkpoint=ReminderCheckpoint.DAY_BEFORE
        )
        with patch(RELAY_REQUEST, side_effect=_acknowledge) as relay:
            run_deadline_reminder(None, midpoint.payload)
            run_deadline_reminder(None, day_before.payload)
        relay.assert_called_once()
        payload = relay.call_args.kwargs["payload"]
        self.assertEqual(
            [member["email"] for member in payload["members"]], ["pending@example.test"]
        )
        self.assertIn("capstone", payload["context"]["course_url"])
        self.assertIn("Peer review for Capstone", payload["context"]["course_title"])

    def test_no_submission_after_deadline_changes_and_a_missing_ack_raises(self) -> None:
        homework = self.homework()
        self.enroll("pending")
        original_due = homework.due_date
        homework.due_date += timedelta(days=1)
        homework.save(update_fields=["due_date"])
        backend = ReminderBackend()
        with patch(RELAY_REQUEST, return_value={}) as relay:
            backend.send_reminder(
                DeadlineStage.HOMEWORK,
                homework.pk,
                original_due,
                ReminderCheckpoint.DAY_BEFORE,
                "old",
            )
            relay.assert_not_called()
            with self.assertRaises(RelayCampaignError):
                backend.send_reminder(
                    DeadlineStage.HOMEWORK,
                    homework.pk,
                    homework.due_date,
                    ReminderCheckpoint.DAY_BEFORE,
                    "new",
                )

    def test_schedule_excludes_finished_archived_and_self_paced_cohorts(self) -> None:
        family = self.cohort.course
        excluded_cohorts: dict[str, dict[str, Any]] = {
            "finished": {"finished": True},
            "archived": {
                "curriculum_source": CurriculumSource.GITHUB_ARCHIVE,
                "archive_notice_path": "README.md",
                "archive_url": "https://github.com/example/archive/blob/old/README.md",
                "archive_commit_sha": "a" * 40,
            },
            "self-paced": {"delivery_mode": DeliveryMode.SELF_PACED},
        }
        for year, (identifier, fields) in enumerate(excluded_cohorts.items(), start=2027):
            cohort = Cohort.objects.create(
                course=family,
                slug=f"deadline-{identifier}",
                identifier=identifier,
                year=year,
                **fields,
            )
            Homework.objects.create(
                course=cohort, slug="unmanaged", title="Unmanaged", due_date=NOW + timedelta(days=1)
            )
        self.assertEqual(sum(queue_due_reminders().values()), 0)

    def test_existing_automatic_assignment_can_recover_its_opening_time(self) -> None:
        project = self.project(state=ProjectState.PEER_REVIEWING.value)
        JobIntent.objects.create(
            handler="coursework.deadline_action",
            key_hash="assignment",
            payload={"action": "peer_assignments", "target_id": project.pk},
            payload_hash="assignment",
            available_at=NOW,
        )
        migration = import_module("courses.migrations.0078_project_peer_review_opened_at")
        migration.restore_opening_times(apps, SimpleNamespace(connection=connection))
        project.refresh_from_db()
        self.assertEqual(project.peer_review_opened_at, NOW)
