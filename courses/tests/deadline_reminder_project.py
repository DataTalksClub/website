from dataclasses import dataclass
from datetime import datetime, timedelta

from courses.models import Cohort, Project, ProjectState


@dataclass(frozen=True)
class ProjectReminderData:
    course: Cohort
    now: datetime
    slug: str
    title: str
    submission_delta: timedelta
    state: str


def create_project(data):
    return Project.objects.create(
        course=data.course,
        slug=data.slug,
        title=data.title,
        submission_due_date=data.now + data.submission_delta,
        peer_review_due_date=data.now + timedelta(days=10),
        state=data.state,
    )


def create_project_submission_reminder_fixture(test_case, now):
    course = test_case.create_course()
    user = test_case.create_user("student", "student@example.com")
    opted_out_user = test_case.create_user(
        "opted-out",
        "opted-out@example.com",
        email_deadline_reminders=False,
    )
    test_case.create_enrollment(user, course)
    test_case.create_enrollment(opted_out_user, course)
    project_week_delta = timedelta(days=8, hours=2)
    project_week = ProjectReminderData(
        course=course,
        now=now,
        slug="project-week",
        title="Project Week",
        submission_delta=project_week_delta,
        state=ProjectState.COLLECTING_SUBMISSIONS.value,
    )
    create_project(project_week)
    project_day_delta = timedelta(days=1, hours=14)
    project_day = ProjectReminderData(
        course=course,
        now=now,
        slug="project-day",
        title="Project Day",
        submission_delta=project_day_delta,
        state=ProjectState.COLLECTING_SUBMISSIONS.value,
    )
    create_project(project_day)


def assert_project_reminder_deliveries(test_case, submit_mock):
    """One batch per reminder window: the learners who still miss the project."""

    test_case.assertEqual(submit_mock.call_count, 2)
    list_keys = [call.kwargs["list_key"] for call in submit_mock.call_args_list]
    reminder_keys = {key.split(":")[4] for key in list_keys}
    test_case.assertEqual(reminder_keys, {"24h", "7d"})
    for call in submit_mock.call_args_list:
        kwargs = call.kwargs
        test_case.assertEqual(kwargs["category"], "deadline-reminders")
        test_case.assertEqual(kwargs["template_key"], "deadline-reminder")
        test_case.assertTrue(
            kwargs["list_key"].startswith("deadline-reminders:project-submission:"),
        )
        context = kwargs["context"]
        test_case.assertEqual(context["item_type"], "project")
        test_case.assertEqual(context["course_title"], "ML Zoomcamp 2026")
        test_case.assertEqual(context["action_text"], "Submit project")
        test_case.assertIn(
            context["action_url"],
            (
                "https://courses.example.com/courses/ml-zoomcamp/2026/project/project-week",
                "https://courses.example.com/courses/ml-zoomcamp/2026/project/project-day",
            ),
        )
        recipients = [member["email"] for member in kwargs["members"]]
        test_case.assertEqual(recipients, ["student@example.com"])
        member = kwargs["members"][0]
        test_case.assertEqual(
            member["metadata"]["intro_text"],
            f"Please submit your project for ML Zoomcamp 2026: {context['item_title']}.",
        )
        test_case.assertEqual(
            member["metadata"]["email_subject"],
            f"ML Zoomcamp 2026: {context['item_title']} is due on {member['metadata']['deadline']}",
        )
