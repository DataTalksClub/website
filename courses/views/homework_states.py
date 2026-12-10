"""Per-learner homework status for navigation rows and the homework page.

The label comes from the shared ``community_base.homework_steps.state`` model
(Not submitted / Draft / Submitted / Unsubmitted changes / Scored / Closed —
not submitted), computed from the same descriptor the stepper builds, so a
row and the homework page can never disagree. Rows are batch-loaded: one
query each for the questions, the learner's submissions, their answers, the
enrollment and the drafts, whatever the number of homework rows.
"""

from collections import defaultdict

from community_base.homework_steps.models import HomeworkDraft
from community_base.homework_steps.state import calculate_homework_state

from courses import coursework_badges
from courses.models.cohort import Enrollment
from courses.models.homework import Answer, Question, Submission
from courses.services.enrollment_flags import learning_in_public_disabled
from courses.views.homework_steps import (
    assignment_key,
    build_state_assignment,
    learning_in_public_cap,
)

# The course page's one coursework vocabulary (`courses.coursework_badges`).
HOMEWORK_STATE_PILLS = {
    "not_submitted": coursework_badges.YOUR_MOVE,
    "draft": coursework_badges.YOUR_MOVE,
    "unsubmitted_changes": coursework_badges.YOUR_MOVE,
    "submitted": coursework_badges.DONE,
    "scored": coursework_badges.RESULT,
    "closed_not_submitted": coursework_badges.PAST,
}


def homework_state_pill(state) -> str:
    return HOMEWORK_STATE_PILLS.get(getattr(state, "value", ""), coursework_badges.PAST)


def learner_homework_states(
    user,
    course,
    homeworks,
    *,
    enrollment=None,
    enrollment_loaded: bool = False,
    questions_by_homework=None,
    submissions=None,
    drafts=None,
    answers_by_submission=None,
) -> dict:
    """``{homework.pk: LearnerHomeworkState}`` for one learner in one cohort.

    A page that has already read some of these rows passes them in:
    ``questions_by_homework`` (``{homework.pk: [Question]}``), ``submissions``
    (``{homework.pk: Submission}``, a missing key meaning no submission) and
    ``drafts`` (``{assignment_key: HomeworkDraft}``) each replace their query.
    """

    homeworks = [homework for homework in homeworks if homework.course_id == course.pk]
    if not getattr(user, "is_authenticated", False) or not homeworks:
        return {}
    if questions_by_homework is None:
        questions_by_homework = defaultdict(list)
        for question in Question.objects.filter(homework__in=homeworks).order_by("id"):
            questions_by_homework[question.homework_id].append(question)
    if submissions is None:
        submissions = {}
        for row in Submission.objects.filter(student=user, homework__in=homeworks).order_by("id"):
            submissions.setdefault(row.homework_id, row)
    else:
        submissions = {pk: row for pk, row in submissions.items() if row is not None}
    if answers_by_submission is None:
        answers_by_submission = defaultdict(list)
        if submissions:
            for answer in Answer.objects.filter(submission__in=list(submissions.values())):
                answers_by_submission[answer.submission_id].append(answer)
    if not enrollment_loaded:
        enrollment = Enrollment.objects.filter(student=user, course=course).first()
    disable_lip = learning_in_public_disabled(enrollment)
    if drafts is None:
        drafts = {
            draft.assignment_key: draft
            for draft in HomeworkDraft.objects.filter(
                user=user,
                assignment_key__in=[assignment_key(homework) for homework in homeworks],
            ).only("assignment_key", "answers", "final_fields")
        }
    states = {}
    for homework in homeworks:
        questions = questions_by_homework.get(homework.pk, [])
        submission = submissions.get(homework.pk)
        assignment = build_state_assignment(
            course=course,
            homework=homework,
            questions=questions,
            submission=submission,
            answers=answers_by_submission.get(submission.pk, []) if submission else [],
            lip_cap=learning_in_public_cap(homework, disable_lip),
        )
        draft = drafts.get(assignment.key)
        states[homework.pk] = calculate_homework_state(
            assignment,
            draft_answers=draft.answers if draft else {},
            draft_final_fields=draft.final_fields if draft else {},
            draft_exists=draft is not None,
        )
    return states


def learner_homework_state(
    user,
    homework,
    *,
    course=None,
    enrollment=None,
    enrollment_loaded: bool = False,
    questions=None,
    submission=None,
    submission_loaded: bool = False,
    draft=None,
    draft_loaded: bool = False,
    answers=None,
):
    """One learner's state for one homework, or None for an anonymous reader.

    The homework page passes the questions, submission, enrollment and draft it
    has already read (each with its ``*_loaded`` flag where ``None`` is a real
    answer), so the state costs no further query.  ``answers`` are the loaded
    submission's ``Answer`` rows, when the caller has read them.
    """

    target_course = course if course is not None else homework.course
    return learner_homework_states(
        user,
        target_course,
        [homework],
        enrollment=enrollment,
        enrollment_loaded=enrollment_loaded,
        questions_by_homework={homework.pk: list(questions)} if questions is not None else None,
        submissions={homework.pk: submission} if submission_loaded else None,
        drafts=(
            ({draft.assignment_key: draft} if draft is not None else {}) if draft_loaded else None
        ),
        answers_by_submission=(
            {submission.pk: list(answers)}
            if answers is not None and submission_loaded and submission is not None
            else None
        ),
    ).get(homework.pk)
