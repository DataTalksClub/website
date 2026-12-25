from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest.mock import patch

from community_base.jobs.models import JobIntent
from community_base.jobs.registry import JobContext, registered_schedules
from django.test import TestCase

from core.operator_alerts import OperatorAlertError
from courses.models.cohort import Cohort, Course, DeliveryMode
from courses.models.homework import Homework, HomeworkState
from courses.models.project import Project, ProjectState
from courses.overdue_coursework_jobs import (
    ALERT_KIND,
    LOOKBACK,
    MAX_LINES,
    OVERDUE_COURSEWORK_SCHEDULE,
    check_overdue_coursework,
    overdue_items,
)

NOW = datetime(2026, 12, 18, 7, tzinfo=UTC)
OVERDUE = NOW - timedelta(hours=13)
MODULE = "courses.overdue_coursework_jobs"


class OverdueCourseworkCheckTests(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch(f"{MODULE}.timezone.now", return_value=NOW))
        course = Course.objects.create(slug="overdue-course", title="Overdue course")
        self.cohort = Cohort.objects.create(
            course=course,
            slug="overdue-course-2026",
            title="Overdue course",
            year=2026,
            project_passing_score=1,
        )
        practice_course = Course.objects.create(slug="practice-course", title="Practice")
        self.self_paced = Cohort.objects.create(
            course=practice_course,
            slug="practice-course-self-paced",
            title="Practice",
            year=2026,
            identifier="self-paced",
            delivery_mode=DeliveryMode.SELF_PACED,
        )

    def homework(self, slug: str, due: datetime, **kwargs: Any) -> Homework:
        kwargs.setdefault("course", self.cohort)
        return Homework.objects.create(slug=slug, title=slug, due_date=due, **kwargs)

    def project(self, slug: str, submit_due: datetime, review_due: datetime, state: str) -> Project:
        return Project.objects.create(
            course=self.cohort,
            slug=slug,
            title=slug,
            submission_due_date=submit_due,
            peer_review_due_date=review_due,
            state=state,
        )

    def run_check(self) -> tuple[int, Any]:
        with patch(f"{MODULE}.queue_ops_alert") as queue:
            count = check_overdue_coursework(cast(JobContext, None), {})
        return count, queue

    def test_nothing_overdue_sends_nothing(self) -> None:
        self.homework("future", NOW + timedelta(days=1))
        # Inside the 12-hour grace plus the sweep margin: the automation's turn.
        self.homework("grace", OVERDUE + timedelta(seconds=1))
        self.homework("scored", OVERDUE, state=HomeworkState.SCORED.value)
        self.homework("not-opened", OVERDUE, state=HomeworkState.CLOSED.value)
        self.homework("practice", OVERDUE, course=self.self_paced)
        self.homework("ancient", NOW - LOOKBACK - timedelta(seconds=1))
        later = NOW + timedelta(days=7)
        self.project("collecting", later, later, ProjectState.COLLECTING_SUBMISSIONS.value)
        self.project("reviewing", OVERDUE, later, ProjectState.PEER_REVIEWING.value)
        self.project("done", OVERDUE, OVERDUE, ProjectState.COMPLETED.value)
        self.project("planned", later + timedelta(seconds=1), later, ProjectState.CLOSED.value)

        count, queue = self.run_check()

        self.assertEqual(count, 0)
        queue.assert_not_called()

    def test_daily_email_includes_closed_coursework_due_soon_and_zero_passing_score(self) -> None:
        self.cohort.project_passing_score = 0
        self.cohort.save(update_fields=["project_passing_score"])
        due = NOW + timedelta(days=7)
        self.homework("closed-hw", due, state=HomeworkState.CLOSED.value)
        self.homework("far-hw", due + timedelta(seconds=1), state=HomeworkState.CLOSED.value)
        self.project("closed-project", due, due, ProjectState.CLOSED.value)

        count, queue = self.run_check()

        self.assertEqual(count, 3)
        summary = queue.call_args.args[1]["alert_summary"]
        self.assertIn("homework closed-hw", summary)
        self.assertIn("project closed-project", summary)
        self.assertIn("closed with deadline within 7 days", summary)
        self.assertIn("has projects but project passing score is 0", summary)
        self.assertNotIn("far-hw", summary)

    def test_each_waiting_stage_is_listed_in_one_daily_notice(self) -> None:
        later = NOW + timedelta(days=7)
        homework = self.homework("hw08", OVERDUE)
        unopened = self.project("capstone1", OVERDUE, later, ProjectState.CLOSED.value)
        collecting = self.project(
            "capstone2", OVERDUE, later, ProjectState.COLLECTING_SUBMISSIONS.value
        )
        reviewing = self.project(
            "midterm", NOW - timedelta(days=30), OVERDUE, ProjectState.PEER_REVIEWING.value
        )

        count, queue = self.run_check()

        self.assertEqual(count, 4)
        queue.assert_called_once()
        key, context = queue.call_args.args
        self.assertEqual(key, "overdue-coursework:20261218")
        self.assertEqual(context["alert_kind"], ALERT_KIND)
        summary = context["alert_summary"]
        self.assertIn("4 live-cohort item(s)", summary)
        deadline = f"{OVERDUE:%Y-%m-%d %H:%M}Z"
        for line in (
            f"- overdue-course-2026 homework hw08 (id {homework.pk}): "
            f"deadline {deadline}, not scored",
            f"- overdue-course-2026 project capstone1 (id {unopened.pk}): "
            f"deadline {deadline}, never opened for submissions",
            f"- overdue-course-2026 project capstone2 (id {collecting.pk}): "
            f"deadline {deadline}, peer reviews not assigned",
            f"- overdue-course-2026 project midterm (id {reviewing.pk}): "
            f"deadline {deadline}, not scored",
        ):
            self.assertIn(line, summary)

    def test_the_check_changes_no_coursework_and_queues_no_scoring(self) -> None:
        homework = self.homework("hw09", OVERDUE)
        project = self.project("midterm", OVERDUE, OVERDUE, ProjectState.PEER_REVIEWING.value)

        self.run_check()
        self.run_check()

        homework.refresh_from_db()
        project.refresh_from_db()
        self.assertEqual(homework.state, HomeworkState.OPEN.value)
        self.assertEqual(project.state, ProjectState.PEER_REVIEWING.value)
        self.assertFalse(JobIntent.objects.exists())

    def test_the_notice_is_one_ops_mail_per_day(self) -> None:
        from community_base.mail.models import EmailDelivery

        self.homework("hw08", OVERDUE)
        check_overdue_coursework(cast(JobContext, None), {})
        check_overdue_coursework(cast(JobContext, None), {})

        delivery = EmailDelivery.objects.get(idempotency_key="overdue-coursework:20261218")
        self.assertEqual(delivery.purpose, "ops-alert")
        self.assertEqual(delivery.context_data["alert_kind"], ALERT_KIND)
        self.assertEqual(EmailDelivery.objects.count(), 1)

    def test_a_long_list_is_capped(self) -> None:
        for number in range(MAX_LINES + 2):
            self.homework(f"hw{number:02d}", OVERDUE - timedelta(minutes=number))

        count, queue = self.run_check()

        self.assertEqual(count, MAX_LINES + 2)
        summary = queue.call_args.args[1]["alert_summary"]
        self.assertEqual(summary.count(" homework hw"), MAX_LINES)
        self.assertIn("- and 2 more", summary)

    def test_a_refused_notice_does_not_fail_the_job(self) -> None:
        self.homework("hw08", OVERDUE)
        with (
            patch(f"{MODULE}.queue_ops_alert", side_effect=OperatorAlertError("suppressed")),
            self.assertLogs(MODULE, level="WARNING") as logs,
        ):
            count = check_overdue_coursework(cast(JobContext, None), {})
        self.assertEqual(count, 1)
        self.assertIn("overdue_coursework_alert_queue_failed", "\n".join(logs.output))

    def test_items_are_ordered_by_deadline(self) -> None:
        self.homework("second", OVERDUE)
        self.homework("first", OVERDUE - timedelta(days=1))
        self.assertEqual([item.slug for item in overdue_items(NOW)], ["first", "second"])

    def test_the_check_runs_daily_on_the_worker(self) -> None:
        from core.tests import test_bootstrap_context

        definition = {item.name: item for item in registered_schedules()}[
            OVERDUE_COURSEWORK_SCHEDULE
        ]
        self.assertEqual(definition.cron, "0 7 * * *")
        result = test_bootstrap_context.BootstrapParserTests().import_deployed_settings(
            "production",
            command=(
                "from website.settings import worker; "
                f"assert {OVERDUE_COURSEWORK_SCHEDULE!r} in worker.WORKER_LOCAL_SCHEDULES"
            ),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
