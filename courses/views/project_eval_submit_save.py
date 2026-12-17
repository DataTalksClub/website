import re
from collections.abc import Iterable

from community_base.coursework.peer_review_form import (
    autosave,
    missing_criteria_message,
    save_review,
)
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import HttpRequest
from django.utils import timezone

from course_management.observability import record_event
from courses.models.project import (
    CriteriaResponse,
    PeerReview,
    PeerReviewState,
    Project,
    ReviewCriteria,
    ReviewCriteriaTypes,
    project_yaml_criteria,
)
from courses.services.deadline_availability import project_accepting_reviews
from courses.views.homework_learning_links import (
    clean_learning_in_public_links,
)
from courses.views.submission_formatting import parse_time_spent_hours


class ProjectCriteriaValidationError(ValidationError):
    """A safe, atomic rejection of criteria outside the current project."""


class ProjectReviewIncompleteError(ValidationError):
    """A submit that leaves a required criterion unanswered.

    A single-choice criterion (a scale: radio buttons) needs exactly one
    option.  A checklist (checkboxes, the bonus rows) is any subset, the empty
    one included, so it is never missing.  The view re-renders the form with
    the learner's picks and one error beside each missing criterion; nothing
    is saved and the review stays "to review".
    """

    def __init__(
        self,
        missing_titles,
        *,
        missing_criteria_ids=(),
        answers_by_field=None,
        evaluation_form=None,
    ):
        super().__init__(missing_criteria_message(missing_titles))
        self.missing_titles = list(missing_titles)
        self.missing_criteria_ids = frozenset(missing_criteria_ids)
        self.answers_by_field = answers_by_field
        self.evaluation_form = evaluation_form


POSTED_ANSWER_INDEX_PATTERN = re.compile(r"[1-9][0-9]*")


def lock_project_rows(rows):
    """Serialize project POSTs on the project row, even when joining related rows."""
    return rows.select_for_update(of=("self",))


def locked_peer_reviewing_project(project: Project) -> Project:
    """Re-read the project under row lock and require an open review form.

    The view-level state gate is advisory UI; this check inside the mutation
    transaction rejects a review that races the project being closed or
    scored.
    """

    # Joined: the state gate reads locked.course and the submit event reads
    # locked.course.slug, and without this each is a primary round trip while
    # the row lock is held.
    locked = lock_project_rows(Project.objects.select_related("course")).get(
        pk=project.pk
    )
    if not project_accepting_reviews(locked):
        raise ValidationError("Peer review form is closed.")
    return locked


def _save_yaml_criteria_review(
    request: HttpRequest,
    project: Project,
    review: PeerReview,
    yaml_criteria: list[dict],
) -> dict | None:
    is_draft = request.POST.get("action") == "draft"
    with transaction.atomic():
        project = locked_peer_reviewing_project(project)
        apply_review_learning_in_public_links(request, project, review)
        apply_review_time_spent(request, project, review)
        if project.problems_comments_field:
            review.problems_comments = (request.POST.get("problems_comments") or "").strip()
        if is_draft:
            result = autosave(review, yaml_criteria, request.POST)
            review.save(
                update_fields=[
                    "learning_in_public_links",
                    "time_spent_reviewing",
                    "problems_comments",
                ]
            )
            return result
        form_data, complete = save_review(review, yaml_criteria, request.POST)
        if not complete:
            # Raising inside the transaction rolls back the draft that
            # ``save_review`` stored on the way: a rejected submit saves nothing.
            raise ProjectReviewIncompleteError(
                form_data["missing_titles"],
                evaluation_form=form_data,
            )
        review.save(
            update_fields=[
                "learning_in_public_links",
                "time_spent_reviewing",
                "problems_comments",
            ]
        )
    record_event(
        "project.review_submitted",
        request=request,
        properties={
            "course_slug": project.course.slug,
            "project_slug": project.slug,
            "project_id": project.id,
            "review_id": review.id,
            "reviewer_submission_id": review.reviewer_id,
            "submission_id": review.submission_under_evaluation_id,
            "criteria_count": len(yaml_criteria),
        },
    )
    messages.success(
        request,
        "Thank you for submitting your evaluation, it is now saved. You can update it at any point.",
        extra_tags="homework",
    )


def project_eval_post_submission(
    request: HttpRequest,
    project: Project,
    review: PeerReview,
    review_criteria: Iterable[ReviewCriteria],
) -> dict | None:
    """Save the posted review; a structured-criteria draft returns its autosave result."""
    yaml_criteria = project_yaml_criteria(project)
    if yaml_criteria:
        return _save_yaml_criteria_review(request, project, review, yaml_criteria)

    review_criteria = tuple(review_criteria)
    answers_by_field = project_eval_answers_from_post(request.POST)
    validate_project_criteria_answers(review_criteria, answers_by_field)

    with transaction.atomic():
        project = locked_peer_reviewing_project(project)
        # The review fields are read first so a rejected submit re-renders
        # with what the learner typed; the rollback keeps them out of the
        # database.
        apply_review_learning_in_public_links(request, project, review)
        apply_review_time_spent(request, project, review)
        if project.problems_comments_field:
            problems_comments = request.POST.get("problems_comments", "")
            review.problems_comments = problems_comments.strip()

        note_to_peer = request.POST.get("note_to_peer", "")
        review.note_to_peer = note_to_peer.strip()

        require_answered_criteria(review_criteria, answers_by_field)
        save_project_eval_criteria_responses(
            review,
            review_criteria,
            answers_by_field,
        )

        review.submitted_at = timezone.now()
        review.state = PeerReviewState.SUBMITTED.value
        review.save()
    criteria_count = len(review_criteria)
    record_event(
        "project.review_submitted",
        request=request,
        properties={
            "course_slug": project.course.slug,
            "project_slug": project.slug,
            "project_id": project.id,
            "review_id": review.id,
            "reviewer_submission_id": review.reviewer_id,
            "submission_id": review.submission_under_evaluation_id,
            "criteria_count": criteria_count,
        },
    )

    messages.success(
        request,
        "Thank you for submitting your evaluation, it is now saved. You can update it at any point.",
        extra_tags="homework",
    )


def project_eval_answers_from_post(post_data):
    answers = {}
    posted_answers = post_data.lists()
    for answer_id, answer in posted_answers:
        if not answer_id.startswith("answer_"):
            continue
        cleaned_answer_items = []
        for value in answer:
            cleaned_value = value.strip()
            cleaned_answer_items.append(cleaned_value)
        answers[answer_id] = ",".join(cleaned_answer_items)
    return answers


def validate_project_criteria_answers(review_criteria, answers_by_field):
    """Reject forged, stale, or cross-project criterion identifiers upfront,
    and reject answer values the rubric cannot score."""

    allowed_ids = {str(criteria.id): criteria for criteria in review_criteria}
    posted_ids = {
        field_name.removeprefix("answer_")
        for field_name in answers_by_field
    }
    if posted_ids - allowed_ids.keys():
        raise ProjectCriteriaValidationError(
            "The review contains a criterion that is not assigned to this project."
        )
    for criteria_id in posted_ids:
        validate_criteria_answer_value(
            allowed_ids[criteria_id],
            answers_by_field[f"answer_{criteria_id}"],
        )


def require_answered_criteria(review_criteria, answers_by_field):
    """Refuse a submit that leaves a single-choice criterion unanswered."""

    missing = [
        criteria
        for criteria in review_criteria
        if criteria.review_criteria_type == ReviewCriteriaTypes.RADIO_BUTTONS.value
        and not answers_by_field.get(f"answer_{criteria.id}")
    ]
    if missing:
        raise ProjectReviewIncompleteError(
            [criteria.description for criteria in missing],
            missing_criteria_ids=[criteria.id for criteria in missing],
            answers_by_field=answers_by_field,
        )


def validate_criteria_answer_value(criteria, raw_answer):
    """Validate one posted answer against its criterion definition.

    Values must be canonical 1-based option indexes without repeats; a radio
    criterion takes exactly one choice, a checkbox criterion any distinct
    subset. An empty or absent value means "not answered"; whether that is
    allowed is ``require_answered_criteria``'s decision, not this one's.
    """

    indexes = _posted_answer_indexes(criteria, raw_answer)
    if not indexes:
        return

    if (
        criteria.review_criteria_type
        == ReviewCriteriaTypes.RADIO_BUTTONS.value
    ):
        if len(indexes) != 1:
            raise ValidationError(
                f"Select exactly one option for '{criteria.description}'."
            )
    elif (
        criteria.review_criteria_type
        != ReviewCriteriaTypes.CHECKBOXES.value
    ):
        raise ValidationError(
            f"'{criteria.description}' has an unsupported criterion type."
        )


def _posted_answer_indexes(criteria, raw_answer):
    if raw_answer is None or raw_answer == "":
        return []

    indexes = []
    seen = set()
    for token in raw_answer.split(","):
        if not POSTED_ANSWER_INDEX_PATTERN.fullmatch(token):
            raise ValidationError(
                f"The selected options for '{criteria.description}' "
                "are not valid choices."
            )
        index = int(token)
        if not 1 <= index <= len(criteria.options):
            raise ValidationError(
                f"The selected option for '{criteria.description}' "
                "is not one of the available choices."
            )
        if index in seen:
            raise ValidationError(
                f"Select each option at most once for "
                f"'{criteria.description}'."
            )
        seen.add(index)
        indexes.append(index)
    return indexes


def save_project_eval_criteria_responses(
    review,
    review_criteria,
    answers_by_field,
):
    """Store one answer per rubric row in three statements, not 2N.

    The loop of ``update_or_create`` paid a SELECT plus a savepoint pair per
    criterion on the primary, all while holding the project row lock; one
    SELECT plus one bulk INSERT and one bulk UPDATE hold it for three round
    trips however long the rubric is.
    """
    review_criteria = list(review_criteria)
    existing = {
        response.criteria_id: response
        for response in CriteriaResponse.objects.filter(
            review=review,
            criteria_id__in=[criteria.id for criteria in review_criteria],
        )
    }
    to_create = []
    to_update = []
    for criteria in review_criteria:
        answer = answers_by_field.get(f"answer_{criteria.id}")
        response = existing.get(criteria.id)
        if response is None:
            to_create.append(
                CriteriaResponse(review=review, criteria=criteria, answer=answer)
            )
        elif response.answer != answer:
            response.answer = answer
            to_update.append(response)
    if to_create:
        CriteriaResponse.objects.bulk_create(to_create)
    if to_update:
        CriteriaResponse.objects.bulk_update(to_update, ["answer"])


def apply_review_learning_in_public_links(request, project, review):
    if project.learning_in_public_cap_review <= 0:
        return

    links = request.POST.getlist("learning_in_public_links[]")
    review.learning_in_public_links = clean_learning_in_public_links(
        links,
        project.learning_in_public_cap_review,
    )


def apply_review_time_spent(request, project, review):
    if not project.time_spent_evaluation_field:
        return

    # The shared optional-hours parser raises ValidationError for malformed,
    # non-finite, or negative input; the submit view's handler re-renders the
    # form and the enclosing transaction rolls back, so nothing partial is
    # saved.
    time_spent_reviewing = parse_time_spent_hours(
        request.POST.get("time_spent_reviewing"),
        "time spent reviewing",
    )
    if time_spent_reviewing is not None:
        review.time_spent_reviewing = time_spent_reviewing
