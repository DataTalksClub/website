from django.utils import timezone

from courses import coursework_badges
from courses.models.cohort import Cohort
from courses.models.homework import Homework, HomeworkState, Submission


def homework_rows_for_cohort(course: Cohort) -> list[Homework]:
    """The cohort's plain homework rows, viewer-independent (safe to share across requests)."""

    return list(Homework.objects.filter(course=course).order_by("due_date"))


def get_homeworks_for_course(
    course: Cohort, user, rows: list[Homework] | None = None
) -> list[Homework]:
    """The cohort's homeworks decorated with this viewer's submission state.

    ``rows`` are plain rows this request owns (for example a fresh copy from
    the shared public cache); they are decorated in place.  One query for a
    signed-in viewer's own submissions, none for anyone else.
    """

    homeworks = homework_rows_for_cohort(course) if rows is None else rows
    submissions: dict[int, list[Submission]] = {}
    if user.is_authenticated and homeworks:
        by_id = {homework.pk: homework for homework in homeworks}
        for submission in _viewer_submissions(user, by_id):
            # As the former prefetch did: the submission points at this row.
            submission.homework = by_id[submission.homework_id]
            submissions.setdefault(submission.homework_id, []).append(submission)
    for homework in homeworks:
        homework.submissions = submissions.get(homework.pk, [])
        update_homework_with_additional_info(homework)

    return homeworks


def _viewer_submissions(user, by_id: dict[int, Homework]):
    """The viewer's submissions for these homeworks, oldest first.

    Inside a request the shared learner value holds them (no statement);
    outside one they are read live, as before.
    """

    from courses.services.learner_state import learner_value_active

    if learner_value_active():
        from courses.services.learner_state import learner_submissions

        held = learner_submissions(user)
        return [held[homework_id] for homework_id in by_id if homework_id in held]
    return list(Submission.objects.filter(student=user, homework_id__in=list(by_id)).order_by("id"))


def update_homework_with_additional_info(homework: Homework) -> None:
    days_until_due = 0

    if homework.due_date > timezone.now():
        days_until_due = (homework.due_date - timezone.now()).days + 1

    homework.days_until_due = days_until_due
    homework.submitted = False
    homework.score = None

    if homework.submissions:
        submission = homework.submissions[0]

        homework.submitted = True
        if homework.is_scored():
            homework.score = submission.total_score
        else:
            homework.submitted_at = submission.submitted_at

    homework.badge_state_name, homework.badge_pill = homework_badge(homework)


def homework_badge(homework: Homework) -> tuple[str, str]:
    """The words and the pill for one homework's state in a course table.

    The words and the rules are the course management platform's own course
    page, one for one (owner feedback 2026-12-06: "use the same names as in
    old CMP"): a homework in the ``CL`` state, which is also the state of a
    homework not opened yet, reads "Closed" whatever its deadline; a scored
    one reads "Scored (N)" with the learner's score or "Scored" without a
    submission; a submitted one reads "Submitted"; anything else reads
    "Open".  The pill reads :mod:`courses.coursework_badges`, the same
    vocabulary the project rows read, so the two tables a course page stacks
    agree.
    """

    if homework.state == HomeworkState.CLOSED.value:
        return "Closed", coursework_badges.PAST
    if homework.is_scored():
        if homework.submitted:
            return f"Scored ({homework.score})", coursework_badges.RESULT
        return "Scored", coursework_badges.RESULT
    if homework.submitted:
        return "Submitted", coursework_badges.DONE
    return "Open", coursework_badges.YOUR_MOVE
