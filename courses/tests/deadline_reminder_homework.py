from dataclasses import dataclass
from datetime import timedelta

from courses.models import Enrollment, Homework, Submission


@dataclass(frozen=True)
class HomeworkReminderFixture:
    homework: Homework
    eligible_enrollment: Enrollment
    opted_out_enrollment: Enrollment


@dataclass(frozen=True)
class HomeworkReminderUsers:
    eligible_user: object
    submitted_user: object
    opted_out_user: object


@dataclass(frozen=True)
class HomeworkReminderEnrollments:
    eligible_enrollment: Enrollment
    submitted_enrollment: Enrollment
    opted_out_enrollment: Enrollment


def create_homework(course, now):
    return Homework.objects.create(
        course=course,
        slug="homework-1",
        title="Homework 1",
        due_date=now + timedelta(days=1, hours=14),
    )


def create_homework_reminder_users(test_case):
    eligible_user = test_case.create_user(
        "eligible",
        "eligible@example.com",
        preferred_timezone="Europe/Berlin",
    )
    submitted_user = test_case.create_user(
        "submitted",
        "submitted@example.com",
    )
    opted_out_user = test_case.create_user(
        "opted-out",
        "opted-out@example.com",
        email_deadline_reminders=False,
    )
    return HomeworkReminderUsers(
        eligible_user=eligible_user,
        submitted_user=submitted_user,
        opted_out_user=opted_out_user,
    )


def create_homework_reminder_enrollments(test_case, course, users):
    eligible_enrollment = test_case.create_enrollment(
        users.eligible_user,
        course,
    )
    submitted_enrollment = test_case.create_enrollment(
        users.submitted_user,
        course,
    )
    opted_out_enrollment = test_case.create_enrollment(
        users.opted_out_user,
        course,
    )
    return HomeworkReminderEnrollments(
        eligible_enrollment=eligible_enrollment,
        submitted_enrollment=submitted_enrollment,
        opted_out_enrollment=opted_out_enrollment,
    )


def create_submitted_homework(homework, user, enrollment):
    Submission.objects.create(
        homework=homework,
        student=user,
        enrollment=enrollment,
    )


def create_homework_reminder_fixture(test_case, now):
    course = test_case.create_course()
    homework = create_homework(course, now)
    users = create_homework_reminder_users(test_case)
    enrollments = create_homework_reminder_enrollments(
        test_case,
        course,
        users,
    )
    create_submitted_homework(
        homework,
        users.submitted_user,
        enrollments.submitted_enrollment,
    )
    return HomeworkReminderFixture(
        homework=homework,
        eligible_enrollment=enrollments.eligible_enrollment,
        opted_out_enrollment=enrollments.opted_out_enrollment,
    )


def assert_homework_reminder_deliveries(test_case, expectation, submit_mock):
    """One batch: the learner who still misses the homework, with the context
    the shipped ``deadline-reminder`` template renders."""

    submit_mock.assert_called_once()
    kwargs = submit_mock.call_args.kwargs
    test_case.assertEqual(kwargs["category"], "deadline-reminders")
    test_case.assertEqual(kwargs["template_key"], "deadline-reminder")
    test_case.assertEqual(
        kwargs["idempotency_key"], f"deadline-reminder:homework:{expectation.homework.pk}:24h"
    )
    members = kwargs["members"]
    test_case.assertEqual([member["email"] for member in members], ["eligible@example.com"])
    (eligible,) = members
    context = kwargs["context"]
    test_case.assertEqual(context["item_type"], "homework")
    test_case.assertEqual(context["item_title"], "Homework 1")
    test_case.assertEqual(context["course_title"], "ML Zoomcamp 2026")
    test_case.assertEqual(context["action_text"], "Submit homework")
    test_case.assertEqual(
        context["action_url"],
        "https://courses.example.com/courses/ml-zoomcamp/2026/homework/homework-1",
    )
    test_case.assertEqual(context["course_url"], context["action_url"])
    # Relay lets the batch context win over a member's value, so the
    # per-learner deadline lives on the member only.
    test_case.assertNotIn("deadline", context)
    test_case.assertEqual(
        eligible["source_object_key"],
        f"enrollment:{expectation.eligible_enrollment.pk}",
    )
    metadata = eligible["metadata"]
    test_case.assertEqual(metadata["user_name"], "there")
    test_case.assertEqual(
        metadata["deadline"],
        "Thursday, 18 June 2026, 01:00 Europe/Berlin",
    )
    test_case.assertEqual(
        metadata["intro_text"],
        "Please submit Homework 1 for ML Zoomcamp 2026.",
    )
    test_case.assertEqual(
        metadata["email_subject"],
        "ML Zoomcamp 2026: Homework 1 is due on Thursday, 18 June 2026, 01:00 Europe/Berlin",
    )
