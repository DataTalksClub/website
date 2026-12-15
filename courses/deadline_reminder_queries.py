from collections.abc import Collection
from datetime import UTC, datetime, time, timedelta

from community_base.coursework.deadlines import DeadlineStage
from django.db.models import Count, Q, QuerySet

from courses.deadline_reminder_specs import (
    HOMEWORK_ITEM_TYPE,
    PEER_REVIEW_ITEM_TYPE,
    PROJECT_ITEM_TYPE,
)
from courses.deadline_reminder_types import ReminderItemData, ReminderWindow
from courses.models.cohort import CurriculumSource, DeliveryMode, Enrollment
from courses.models.homework import Homework, HomeworkState, Submission
from courses.models.project import (
    PeerReview,
    PeerReviewState,
    Project,
    ProjectState,
    ProjectSubmission,
)

#: Only a live cohort's dated coursework gets reminders: a self-paced cohort
#: has no deadlines, an archived one is read-only and a finished one is closed.
LIVE_COHORT: dict[str, object] = {
    "course__delivery_mode": DeliveryMode.LIVE,
    "course__curriculum_source": CurriculumSource.CURRENT,
    "course__finished": False,
}

_ITEM_STAGE = {
    HOMEWORK_ITEM_TYPE: DeadlineStage.HOMEWORK,
    PROJECT_ITEM_TYPE: DeadlineStage.PROJECT_SUBMISSION,
    PEER_REVIEW_ITEM_TYPE: DeadlineStage.PROJECT_REVIEW,
}
_STAGE_DUE_FIELD = {
    DeadlineStage.HOMEWORK: "due_date",
    DeadlineStage.PROJECT_SUBMISSION: "submission_due_date",
    DeadlineStage.PROJECT_REVIEW: "peer_review_due_date",
}


def utc_day_window(now, *, days_ahead):
    now_utc = now.astimezone(UTC)
    target_date = (now_utc + timedelta(days=days_ahead)).date()
    start = datetime.combine(
        target_date,
        time.min,
        tzinfo=UTC,
    )
    return start, start + timedelta(days=1)


def reminder_window(now, reminder_key):
    days_by_key = {
        "24h": 1,
        "7d": 8,
    }
    return utc_day_window(now, days_ahead=days_by_key[reminder_key])


def matching_reminder_key(deadline, windows):
    for window in windows:
        if is_within_window(deadline, window.start, window.end):
            return window.key
    return None


def is_within_window(value, start, end):
    value_utc = value.astimezone(UTC)
    return start <= value_utc < end


def eligible_learners(queryset):
    """Active accounts that have not turned deadline reminders off."""

    return queryset.filter(student__is_active=True).exclude(student__email_deadline_reminders=False)


def open_homework(now: datetime) -> QuerySet[Homework]:
    """Homework of a live cohort that is open and not past its deadline."""

    return Homework.objects.filter(
        state=HomeworkState.OPEN.value,
        due_date__gt=now,
        **LIVE_COHORT,
    ).filter(Q(starts_at__isnull=True) | Q(starts_at__lte=now))


def open_projects(stage: DeadlineStage, now: datetime) -> QuerySet[Project]:
    """Projects of a live cohort still taking submissions or required reviews."""

    projects = Project.objects.filter(**LIVE_COHORT)
    if stage == DeadlineStage.PROJECT_REVIEW:
        return projects.filter(
            state=ProjectState.PEER_REVIEWING.value, peer_review_due_date__gt=now
        ).filter(Q(peer_review_opened_at__isnull=True) | Q(peer_review_opened_at__lte=now))
    return projects.filter(
        state=ProjectState.COLLECTING_SUBMISSIONS.value, submission_due_date__gt=now
    ).filter(Q(starts_at__isnull=True) | Q(starts_at__lte=now))


def item_is_open(item: ReminderItemData, now: datetime) -> bool:
    """Whether a due item is still the item its reminder was planned for.

    A moved deadline, a homework that closed or scored, a project that left
    its phase and a cohort that stopped being live each end the reminder.
    """

    stage = _ITEM_STAGE[item.spec.item_type]
    queryset = open_homework(now) if stage == DeadlineStage.HOMEWORK else open_projects(stage, now)
    return queryset.filter(pk=item.item_id, **{_STAGE_DUE_FIELD[stage]: item.deadline}).exists()


def _in_course(queryset, course_slug):
    if course_slug:
        return queryset.filter(course__slug=course_slug)
    return queryset


def homework_reminder_queryset(now: datetime, course_slug: str) -> QuerySet[Homework]:
    reminder_start, reminder_end = reminder_window(now, "24h")
    return (
        _in_course(
            open_homework(now).filter(due_date__gte=reminder_start, due_date__lt=reminder_end),
            course_slug,
        )
        .select_related("course__course")
        .order_by("due_date", "pk")
    )


def project_submission_reminder_windows(now: datetime) -> tuple[ReminderWindow, ...]:
    daily_start, daily_end = reminder_window(now, "24h")
    weekly_start, weekly_end = reminder_window(now, "7d")
    daily_window = ReminderWindow("24h", daily_start, daily_end)
    weekly_window = ReminderWindow("7d", weekly_start, weekly_end)
    return (daily_window, weekly_window)


def project_submission_reminder_queryset(
    now: datetime, windows: tuple[ReminderWindow, ...], course_slug: str
) -> QuerySet[Project]:
    daily_window, weekly_window = windows
    queryset = open_projects(DeadlineStage.PROJECT_SUBMISSION, now).filter(
        Q(submission_due_date__gte=daily_window.start, submission_due_date__lt=daily_window.end)
        | Q(submission_due_date__gte=weekly_window.start, submission_due_date__lt=weekly_window.end)
    )
    return (
        _in_course(queryset, course_slug)
        .select_related("course__course")
        .order_by("submission_due_date", "pk")
    )


def peer_review_reminder_queryset(now: datetime, course_slug: str) -> QuerySet[Project]:
    reminder_start, reminder_end = reminder_window(now, "24h")
    queryset = open_projects(DeadlineStage.PROJECT_REVIEW, now).filter(
        peer_review_due_date__gte=reminder_start, peer_review_due_date__lt=reminder_end
    )
    return (
        _in_course(queryset, course_slug)
        .select_related("course__course")
        .order_by("peer_review_due_date", "pk")
    )


def pending_homework_enrollments(homework: Homework) -> QuerySet[Enrollment]:
    """Learners of the cohort with no submission for this homework yet."""

    submitted_student_ids = Submission.objects.filter(homework=homework).values("student_id")
    return (
        eligible_learners(
            Enrollment.objects.filter(course=homework.course).exclude(
                student_id__in=submitted_student_ids
            )
        )
        .select_related("student", "course")
        .order_by("pk")
    )


def pending_project_submission_enrollments(project: Project) -> QuerySet[Enrollment]:
    """Learners of the cohort with no project submission for this project yet."""

    submitted_student_ids = ProjectSubmission.objects.filter(
        project=project,
        volunteer_review_only=False,
    ).values("student_id")
    return (
        eligible_learners(
            Enrollment.objects.filter(course=project.course).exclude(
                student_id__in=submitted_student_ids
            )
        )
        .select_related("student", "course")
        .order_by("pk")
    )


def pending_peer_review_submissions(project: Project) -> QuerySet[ProjectSubmission]:
    """Submitters who still have at least one required review to do."""

    return (
        eligible_learners(
            ProjectSubmission.objects.filter(
                project=project,
                volunteer_review_only=False,
                reviewers__state=PeerReviewState.TO_REVIEW.value,
                reviewers__optional=False,
            )
        )
        .select_related("student", "enrollment", "project")
        .distinct()
        .order_by("pk")
    )


def pending_review_counts(project: Project, user_ids: Collection[int]) -> dict[int, int]:
    """How many required reviews each eligible learner still owes for ``project``.

    Only learners with at least one are in the answer, so it also says who no
    longer has anything to do.
    """

    rows = (
        PeerReview.objects.filter(
            reviewer__project=project,
            reviewer__volunteer_review_only=False,
            reviewer__student_id__in=user_ids,
            state=PeerReviewState.TO_REVIEW.value,
            optional=False,
            reviewer__student__is_active=True,
        )
        .exclude(reviewer__student__email_deadline_reminders=False)
        .values("reviewer__student_id")
        .annotate(pending=Count("pk"))
    )
    return {row["reviewer__student_id"]: row["pending"] for row in rows}


def still_missing(item: ReminderItemData, user_ids: Collection[int]) -> dict[int, int]:
    """Who of ``user_ids`` still misses the action, and how much is left.

    This is the check run right before a reminder batch goes to Relay, so a
    learner who submitted, turned reminders off or deactivated the account
    after the batch was built is not told the work is still missing.
    """

    source = item.source
    if isinstance(source, Homework):
        submitted = Submission.objects.filter(homework=source).values("student_id")
        pending = (
            eligible_learners(
                Enrollment.objects.filter(course=source.course, student_id__in=user_ids)
            )
            .exclude(student_id__in=submitted)
            .values_list("student_id", flat=True)
        )
        return dict.fromkeys(pending, 1)
    if item.spec.item_type == PEER_REVIEW_ITEM_TYPE:
        return pending_review_counts(source, user_ids)
    submitted = ProjectSubmission.objects.filter(
        project=source, volunteer_review_only=False
    ).values("student_id")
    pending = (
        eligible_learners(Enrollment.objects.filter(course=source.course, student_id__in=user_ids))
        .exclude(student_id__in=submitted)
        .values_list("student_id", flat=True)
    )
    return dict.fromkeys(pending, 1)
