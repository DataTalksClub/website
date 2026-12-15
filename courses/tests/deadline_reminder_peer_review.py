from dataclasses import dataclass
from datetime import timedelta

from accounts.models import User
from courses.models import (
    Enrollment,
    PeerReview,
    PeerReviewState,
    Project,
    ProjectState,
    ProjectSubmission,
)


@dataclass(frozen=True)
class ProjectSubmissionData:
    project: Project
    user: User
    enrollment: Enrollment
    label: str


@dataclass(frozen=True)
class PeerReviewReminderUsers:
    reviewer: User
    opted_out_reviewer: User
    author: User


@dataclass(frozen=True)
class PeerReviewReminderEnrollments:
    reviewer: Enrollment
    opted_out_reviewer: Enrollment
    author: Enrollment


@dataclass(frozen=True)
class PeerReviewReminderSubmissions:
    reviewer: ProjectSubmission
    opted_out_reviewer: ProjectSubmission
    author: ProjectSubmission


@dataclass(frozen=True)
class PeerReviewReminderFixture:
    project: Project
    reviewer_submission: ProjectSubmission
    opted_out_submission: ProjectSubmission


def create_project_submission(data):
    return ProjectSubmission.objects.create(
        project=data.project,
        student=data.user,
        enrollment=data.enrollment,
        github_link=f"https://github.com/{data.label}/project",
        commit_id="1234567",
    )


def create_peer_review_reminder_users(test_case):
    reviewer = test_case.create_user("reviewer", "reviewer@example.com")
    opted_out_reviewer = test_case.create_user(
        "opted-out-reviewer",
        "opted-out-reviewer@example.com",
        email_deadline_reminders=False,
    )
    author = test_case.create_user("author", "author@example.com")
    return PeerReviewReminderUsers(
        reviewer=reviewer,
        opted_out_reviewer=opted_out_reviewer,
        author=author,
    )


def create_peer_review_reminder_enrollments(test_case, course, users):
    reviewer = test_case.create_enrollment(users.reviewer, course)
    opted_out_reviewer = test_case.create_enrollment(
        users.opted_out_reviewer,
        course,
    )
    author = test_case.create_enrollment(users.author, course)
    return PeerReviewReminderEnrollments(
        reviewer=reviewer,
        opted_out_reviewer=opted_out_reviewer,
        author=author,
    )


def create_peer_review_project(course, now):
    return Project.objects.create(
        course=course,
        slug="project-1",
        title="Project 1",
        submission_due_date=now - timedelta(days=1),
        peer_review_due_date=now + timedelta(days=1, hours=14),
        state=ProjectState.PEER_REVIEWING.value,
    )


def create_peer_review_reminder_submissions(
    project,
    users,
    enrollments,
):
    reviewer_data = ProjectSubmissionData(
        project=project,
        user=users.reviewer,
        enrollment=enrollments.reviewer,
        label="reviewer",
    )
    reviewer = create_project_submission(reviewer_data)
    author_data = ProjectSubmissionData(
        project=project,
        user=users.author,
        enrollment=enrollments.author,
        label="author",
    )
    author = create_project_submission(author_data)
    opted_out_data = ProjectSubmissionData(
        project=project,
        user=users.opted_out_reviewer,
        enrollment=enrollments.opted_out_reviewer,
        label="opted-out",
    )
    opted_out_reviewer = create_project_submission(opted_out_data)

    return PeerReviewReminderSubmissions(
        reviewer=reviewer,
        opted_out_reviewer=opted_out_reviewer,
        author=author,
    )


def create_pending_peer_reviews(submissions):
    create_pending_peer_review(
        submissions.author,
        submissions.reviewer,
    )
    create_pending_peer_review(
        submissions.author,
        submissions.opted_out_reviewer,
    )


def create_peer_review_reminder_fixture(test_case, now):
    course = test_case.create_course()
    users = create_peer_review_reminder_users(test_case)
    enrollments = create_peer_review_reminder_enrollments(
        test_case,
        course,
        users,
    )
    project = create_peer_review_project(course, now)
    submissions = create_peer_review_reminder_submissions(
        project,
        users,
        enrollments,
    )
    create_pending_peer_reviews(submissions)
    return PeerReviewReminderFixture(
        project=project,
        reviewer_submission=submissions.reviewer,
        opted_out_submission=submissions.opted_out_reviewer,
    )


def create_pending_peer_review(author_submission, reviewer):
    return PeerReview.objects.create(
        submission_under_evaluation=author_submission,
        reviewer=reviewer,
        state=PeerReviewState.TO_REVIEW.value,
    )


def assert_peer_review_reminder_deliveries(test_case, expectation, submit_mock):
    """One batch: the reviewer who still owes a required review."""

    submit_mock.assert_called_once()
    kwargs = submit_mock.call_args.kwargs
    test_case.assertEqual(kwargs["category"], "deadline-reminders")
    test_case.assertEqual(kwargs["template_key"], "deadline-reminder")
    test_case.assertTrue(kwargs["list_key"].startswith("deadline-reminders:peer-review:"))
    members = {m["email"]: m for m in kwargs["members"]}
    test_case.assertEqual(set(members), {"reviewer@example.com"})
    reviewer = members["reviewer@example.com"]
    context = kwargs["context"]
    test_case.assertEqual(context["item_type"], "peer_review")
    test_case.assertEqual(context["item_title"], "Project 1")
    test_case.assertEqual(context["course_title"], "ML Zoomcamp 2026")
    test_case.assertEqual(context["action_text"], "Complete peer reviews")
    test_case.assertEqual(
        context["action_url"],
        "https://courses.example.com/courses/ml-zoomcamp/2026/project/project-1/eval",
    )
    test_case.assertEqual(reviewer["metadata"]["pending_count"], 1)
    test_case.assertEqual(
        reviewer["source_object_key"],
        f"project-submission:{expectation.reviewer_submission.pk}",
    )
    test_case.assertEqual(
        reviewer["metadata"]["intro_text"],
        "You have 1 peer review left for Project 1 in ML Zoomcamp 2026.",
    )
    test_case.assertEqual(
        reviewer["metadata"]["email_subject"],
        f"ML Zoomcamp 2026: peer reviews for Project 1 are due on "
        f"{reviewer['metadata']['deadline']}",
    )
