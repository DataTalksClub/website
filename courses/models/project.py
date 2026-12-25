import json
import math
import re
import statistics
from enum import Enum

from community_base.coursework import stat_display as display
from community_base.coursework.project_criteria import (
    MissingProjectCriteriaError,
    project_evaluation_criteria,
)
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import models
from django.utils import timezone

from courses.validators.criteria_validators import (
    validate_review_criteria_options,
)
from courses.validators.custom_url_validators import (
    validate_github_repository_url,
    validate_url_200,
)

from .timing import TimingOwner

from .cohort import Cohort, Enrollment

User = get_user_model()


class ProjectState(Enum):
    CLOSED = "CL"
    COLLECTING_SUBMISSIONS = "CS"
    PEER_REVIEWING = "PR"
    COMPLETED = "CO"


def _build_enum_choices(enum_type):
    choices = []
    for state in enum_type:
        # Keep historical migration state stable. Runtime model display methods
        # below provide human-readable labels without changing stored choices.
        choice = (state.value, state.name)
        choices.append(choice)
    return choices


PROJECT_STATE_CHOICES = _build_enum_choices(ProjectState)

PROJECT_STATE_LABELS = {
    ProjectState.CLOSED.value: "Closed",
    ProjectState.COLLECTING_SUBMISSIONS.value: "Collecting submissions",
    ProjectState.PEER_REVIEWING.value: "Peer reviewing",
    ProjectState.COMPLETED.value: "Completed",
}


class CourseReviewCriteriaSet(models.Model):
    """A named assessment shared by project attempts in one course."""

    course = models.ForeignKey(
        "courses.Course", on_delete=models.CASCADE, related_name="review_criteria_sets"
    )
    criteria_set = models.OneToOneField(
        "cb_coursework.ReviewCriteriaSet", on_delete=models.PROTECT, related_name="dtc_owner"
    )
    slug = models.SlugField(max_length=100)

    class Meta:
        ordering = ("slug",)
        constraints = [
            models.UniqueConstraint(fields=("course", "slug"), name="course_review_criteria_slug")
        ]

    def __str__(self):
        return str(self.criteria_set)


class Project(TimingOwner, models.Model):
    course = models.ForeignKey(Cohort, on_delete=models.CASCADE)
    slug = models.SlugField(blank=False)

    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    instructions_url = models.URLField(
        blank=True,
        null=True,
        validators=[URLValidator(schemes=["http", "https"])],
        help_text="Optional link to the project instructions.",
    )

    submission_due_date = models.DateTimeField()
    opens_at = models.DateTimeField(null=True, blank=True)

    learning_in_public_cap_project = models.IntegerField(default=14)
    peer_review_due_date = models.DateTimeField()
    peer_review_opened_at = models.DateTimeField(null=True, blank=True, editable=False)
    review_deadline_rescheduled_from = models.DateTimeField(null=True, blank=True, editable=False)
    time_spent_project_field = models.BooleanField(default=True)

    problems_comments_field = models.BooleanField(default=True)
    faq_contribution_field = models.BooleanField(
        default=True, help_text="Include field for FAQ contributions"
    )

    learning_in_public_cap_review = models.IntegerField(default=2)
    number_of_peers_to_evaluate = models.IntegerField(default=3)
    points_for_peer_review = models.IntegerField(default=3)
    time_spent_evaluation_field = models.BooleanField(default=True)

    state = models.CharField(
        max_length=2,
        choices=PROJECT_STATE_CHOICES,
        default=ProjectState.COLLECTING_SUBMISSIONS.value,
    )
    criteria_set = models.ForeignKey(
        "cb_coursework.ReviewCriteriaSet",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="dtc_projects",
        help_text="Standalone reusable review criteria set for this project.",
    )
    criteria_set_operator_managed = models.BooleanField(
        default=False, db_default=False, editable=False
    )
    evaluation_criteria = models.JSONField(default=list, blank=True)
    shared_module = models.ForeignKey(
        "courses.SharedModule",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="projects",
        help_text="The shared curriculum module this attempt is placed in, from cohort.yaml.",
    )

    def clean(self):
        super().clean()
        if (
            self.criteria_set_id
            and self.course_id
            and not CourseReviewCriteriaSet.objects.filter(
                course__cohorts__pk=self.course_id, criteria_set_id=self.criteria_set_id
            ).exists()
        ):
            raise ValidationError({"criteria_set": "Choose a set that belongs to this course."})
        if (
            not self.criteria_set_id
            and not self.evaluation_criteria
            and not (self.pk and self.criteria_assignments.exists())
        ):
            raise ValidationError(
                {"criteria_set": "Every project must reference a review criteria set."}
            )

    def __str__(self):
        return self.title

    def get_state_display(self):
        return PROJECT_STATE_LABELS.get(self.state, self.state)

    @property
    def results_final(self) -> bool:
        """Scoring has run: a submission that did not pass has really not passed."""

        return self.state == ProjectState.COMPLETED.value

    @property
    def points_to_pass(self):
        """Get the passing score from the course"""
        return self.course.project_passing_score

    def criteria_for_project(self):
        """Return this project's explicitly ordered review criteria."""

        return criteria_for_project(self)

    class Meta:
        unique_together = ("course", "slug")


def _stored_option(option) -> dict | None:
    if not isinstance(option, dict):
        return None
    points = option.get("points")
    if isinstance(points, bool) or not isinstance(points, int):
        points = 0
    return {"points": points, "text": str(option.get("text") or "")}


def _stored_criterion(criterion) -> dict | None:
    """Fill the keys a raw (admin/JSON-written) criterion may lack."""
    if not isinstance(criterion, dict):
        return None
    criterion_id = str(criterion.get("id") or "")
    kind = criterion.get("type")
    options = criterion.get("options")
    return {
        **criterion,
        "id": criterion_id,
        "title": str(criterion.get("title") or criterion_id),
        "description": str(criterion.get("description") or ""),
        "type": kind if kind in ("scale", "checklist") else "scale",
        "options": [
            option
            for option in map(_stored_option, options if isinstance(options, list) else [])
            if option is not None
        ],
    }


def normalize_stored_criteria(criteria) -> list[dict]:
    """Make stored criteria safe to render: parse_criteria output passes through unchanged."""
    return [
        criterion
        for criterion in map(_stored_criterion, criteria if isinstance(criteria, list) else [])
        if criterion is not None
    ]


def project_yaml_criteria(project) -> list[dict]:
    """Return structured YAML criteria from the project's ReviewCriteriaSet or inline criteria."""
    if project is None:
        return []
    criteria_set = getattr(project, "criteria_set", None)
    if criteria_set is not None and getattr(criteria_set, "criteria", None):
        return normalize_stored_criteria(criteria_set.criteria)
    return normalize_stored_criteria(project_evaluation_criteria(project))


def require_project_yaml_criteria(project) -> list[dict]:
    """Return structured YAML criteria for ``project``, or raise MissingProjectCriteriaError."""
    criteria = project_yaml_criteria(project)
    if not criteria:
        raise MissingProjectCriteriaError(
            f"Project {project!r} has no review criteria set assigned."
        )
    return criteria


class RepoStatus(models.TextChoices):
    """Public reachability of a submitted GitHub repository."""

    AVAILABLE = "available", "Available"
    NOT_FOUND = "not_found", "Not found (404 or deleted)"
    PRIVATE = "private", "Private or inaccessible"
    UNKNOWN = "unknown", "Unknown"


#: Statuses the gallery shows as "Repository unavailable", without a GitHub link.
UNAVAILABLE_REPO_STATUSES = (RepoStatus.NOT_FOUND, RepoStatus.PRIVATE)


class ProjectSubmission(models.Model):
    project = models.ForeignKey(Project, on_delete=models.CASCADE)
    student = models.ForeignKey(User, on_delete=models.CASCADE)
    enrollment = models.ForeignKey(Enrollment, on_delete=models.CASCADE)

    github_link = models.URLField(
        validators=[
            URLValidator(),
            validate_github_repository_url,
            validate_url_200,
        ]
    )
    invalid_repository_flagged = models.BooleanField(
        default=False,
        help_text="Repository link is not a GitHub repository URL.",
    )
    repo_status = models.CharField(
        max_length=16,
        choices=RepoStatus.choices,
        default=RepoStatus.UNKNOWN,
        db_index=True,
        help_text=(
            "Whether the submitted GitHub repository is still publicly reachable, "
            "as last confirmed by check_project_repos (courses.services.repo_availability)."
        ),
    )
    repo_status_checked_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the repository was last checked; blank when never checked.",
    )
    repo_status_failed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "First failed check not yet confirmed. A repository becomes not_found or "
            "private only after a second failed check at least an hour later."
        ),
    )
    commit_id = models.CharField(max_length=40)
    description = models.TextField(
        blank=True,
        help_text="What the learner built, shown to the peers who review it.",
    )

    learning_in_public_links = models.JSONField(blank=True, null=True)
    faq_contribution = models.TextField(blank=True)
    faq_contribution_url = models.URLField(
        blank=True,
        null=True,
        help_text="Pull request or issue URL for the FAQ contribution",
    )

    time_spent = models.FloatField(blank=True, null=True)
    problems_comments = models.TextField(blank=True)

    submitted_at = models.DateTimeField(default=timezone.now)

    project_score = models.IntegerField(default=0)
    project_faq_score = models.IntegerField(default=0)
    project_learning_in_public_score = models.IntegerField(default=0)

    peer_review_score = models.IntegerField(default=0)
    peer_review_learning_in_public_score = models.IntegerField(default=0)

    total_score = models.IntegerField(default=0)

    reviewed_enough_peers = models.BooleanField(default=False)
    passed = models.BooleanField(default=False)
    volunteer_review_only = models.BooleanField(default=False)

    class Meta:
        indexes = [
            # The project gallery's "Recently submitted" sort: PostgreSQL walks
            # this index and stops after one page instead of sorting every
            # submission (courses/views/project_gallery_groups.py).
            models.Index(fields=["-submitted_at", "-id"], name="projsub_recent_idx"),
        ]

    def __str__(self):
        return f"project submission for enrollment {self.enrollment.id}"


class ProjectVote(models.Model):
    submission = models.ForeignKey(
        ProjectSubmission,
        on_delete=models.CASCADE,
        related_name="votes",
    )
    voter = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        # D5.1: cb_coursework.ProjectVote claims the bare "project_votes"
        # accessor; nothing site-side reads the reverse relation, so the
        # site table's accessor is prefixed.
        related_name="site_project_votes",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("submission", "voter")

    def __str__(self):
        return (
            f"vote by user {self.voter_id} "
            f"for project submission {self.submission_id}"
        )


def decode_review_criteria_options(options):
    """Return review criteria options as stored data, decoding a JSON string.

    The CMP content import copied ``options`` from a SQLite TEXT column, so
    production rows hold the JSON array as a jsonb *string*.  Readers iterate
    the options as a list of dicts; decoding here keeps them working without
    rewriting the stored rows.
    """
    if isinstance(options, str):
        try:
            return json.loads(options)
        except ValueError:
            return options
    return options


class ReviewCriteriaTypes(Enum):
    RADIO_BUTTONS = "RB"
    CHECKBOXES = "CB"


class ReviewCriteria(models.Model):
    """An independent criterion definition used through project assignments.

    ``course`` is retained as nullable, deprecated provenance for rows created
    by the legacy cohort-wide rubric.  New integrations must use
    :class:`ProjectCriteriaAssignment`; this field is not the operational
    ownership boundary and may be empty for newly defined criteria.
    """

    course = models.ForeignKey(
        Cohort,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        help_text=(
            "Deprecated legacy cohort provenance; use project criteria assignments."
        ),
    )
    description = models.CharField(max_length=255)

    options = models.JSONField(validators=[validate_review_criteria_options])
    # example:
    # options=[
    #     {"criteria": "Poor", "score": 0},
    #     {"criteria": "Satisfactory", "score": 1},
    #     {"criteria": "Good", "score": 2},
    #     {"criteria": "Excellent", "score": 3},
    # ]

    REVIEW_CRITERIA_TYPES = (
        (ReviewCriteriaTypes.RADIO_BUTTONS.value, "Radio Buttons"),
        (ReviewCriteriaTypes.CHECKBOXES.value, "Checkboxes"),
    )

    review_criteria_type = models.CharField(
        max_length=2, choices=REVIEW_CRITERIA_TYPES
    )

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        if "options" in instance.__dict__:
            instance.options = decode_review_criteria_options(instance.options)
        return instance

    def median_score(self) -> int:
        result = 0
        scores = []
        for option in self.options:
            score = option["score"]
            scores.append(score)

        if self.review_criteria_type == ReviewCriteriaTypes.RADIO_BUTTONS.value:
            result = statistics.median(scores)

        if self.review_criteria_type == ReviewCriteriaTypes.CHECKBOXES.value:
            result = sum(scores) / 2  # just give the middle score

        return math.ceil(result)

    @classmethod
    def for_project(cls, project):
        """Return only criteria explicitly assigned to ``project`` in order."""

        return criteria_for_project(project)

    def __str__(self):
        return self.description


class ProjectCriteriaAssignment(models.Model):
    """An ordered assignment of one criterion definition to one project."""

    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name="criteria_assignments",
    )
    criteria = models.ForeignKey(
        ReviewCriteria,
        on_delete=models.PROTECT,
        related_name="project_assignments",
    )
    position = models.PositiveIntegerField()

    def clean(self):
        super().clean()
        if not self.project_id or not self.criteria_id:
            return

        project = self.project
        criteria = self.criteria
        errors = {}

        if (
            criteria.course_id is not None
            and criteria.course_id != project.course_id
        ):
            errors["criteria"] = (
                "A criterion's deprecated cohort provenance must match the project cohort."
            )

        other_assignments = type(self).objects.filter(criteria_id=self.criteria_id)
        if self.pk:
            other_assignments = other_assignments.exclude(pk=self.pk)
        if other_assignments.exclude(
            project__course_id=project.course_id
        ).exists():
            errors["criteria"] = (
                "A criterion can only be assigned to projects in one cohort."
            )

        if errors:
            raise ValidationError(errors)

    @classmethod
    def for_project(cls, project):
        return cls.objects.filter(project=project).order_by("position", "id")

    @property
    def review_criteria(self):
        """Lifecycle terminology alias for the assigned criterion."""

        return self.criteria

    def __str__(self):
        return f"{self.project}: {self.criteria}"

    class Meta:
        ordering = ("position", "id")
        constraints = [
            models.UniqueConstraint(
                fields=("project", "position"),
                name="courses_project_criteria_position_unique",
            ),
            models.UniqueConstraint(
                fields=("project", "criteria"),
                name="courses_project_criteria_definition_unique",
            ),
        ]


def criteria_for_project(project):
    """Return the ordered rubric for one project.

    Module cohorts are strict: only explicit ProjectCriteriaAssignment rows
    are accepted. Legacy cohorts retain a narrow compatibility adapter for
    fixtures and rows created before the backfill; the migration creates
    explicit assignments for all persisted projects.
    """

    if not getattr(project, "pk", None):
        return ReviewCriteria.objects.none()

    assigned = ReviewCriteria.objects.filter(
        project_assignments__project_id=project.pk,
    ).order_by(
        "project_assignments__position",
        "project_assignments__id",
    )
    # One round trip: evaluating here fills the queryset's result cache, so
    # the caller's iteration and any later ``.exists()`` read no database
    # (the eval-submit page paid EXISTS + fetch, two standby round trips,
    # per render).
    if list(assigned):
        return assigned

    if getattr(project.course, "curriculum_format", "legacy") != "legacy":
        return assigned

    legacy = ReviewCriteria.objects.filter(
        course_id=project.course_id,
    ).order_by("id")
    list(legacy)
    return legacy


def project_has_review_criteria(project) -> bool:
    """Whether reviewers of ``project`` would have any criteria to fill in.

    A project is reviewed against its criteria set / inline YAML criteria or,
    failing that, its ordered ``criteria_for_project`` rubric.
    """

    if project_yaml_criteria(project):
        return True
    return criteria_for_project(project).exists()


class PeerReviewState(Enum):
    TO_REVIEW = "TR"
    SUBMITTED = "SU"


PEER_REVIEW_STATE_CHOICES = _build_enum_choices(PeerReviewState)

PEER_REVIEW_STATE_LABELS = {
    PeerReviewState.TO_REVIEW.value: "To review",
    PeerReviewState.SUBMITTED.value: "Submitted",
}


class PeerReview(models.Model):
    submission_under_evaluation = models.ForeignKey(
        ProjectSubmission,
        related_name="reviews_under_evaluation",
        on_delete=models.CASCADE,
    )
    reviewer = models.ForeignKey(
        ProjectSubmission,
        related_name="reviewers",
        on_delete=models.CASCADE,
    )
    note_to_peer = models.TextField()
    learning_in_public_links = models.JSONField(blank=True, null=True)
    time_spent_reviewing = models.FloatField(blank=True, null=True)
    problems_comments = models.TextField(blank=True)

    optional = models.BooleanField(
        default=False, null=False, blank=False
    )

    submitted_at = models.DateTimeField(null=True, blank=True)

    state = models.CharField(
        max_length=2,
        choices=PEER_REVIEW_STATE_CHOICES,
        default=PeerReviewState.TO_REVIEW.value,
    )
    criteria_scores = models.JSONField(default=dict, blank=True)

    def __str__(self):
        return f"Peer review {self.id}, state={self.state}"

    def get_state_display(self):
        return PEER_REVIEW_STATE_LABELS.get(self.state, self.state)


class InvalidCriteriaAnswerError(Exception):
    """A stored response cannot be scored against its criterion's options.

    Raised instead of letting malformed stored values crash scoring with a
    generic ``ValueError``/``IndexError``; the scoring run must fail with a
    diagnostic keyed by review and criterion rather than declare success.
    """

    def __init__(self, response, reason: str):
        self.response_id = response.pk
        self.review_id = response.review_id
        self.criteria_id = response.criteria_id
        super().__init__(
            f"Criteria response {response.pk} for review "
            f"{response.review_id} and criterion {response.criteria_id} "
            f"cannot be scored: {reason}"
        )


class CriteriaResponse(models.Model):
    review = models.ForeignKey(
        PeerReview,
        related_name="criteria_responses",
        on_delete=models.CASCADE,
    )
    criteria = models.ForeignKey(
        ReviewCriteria, on_delete=models.PROTECT
    )
    answer = models.CharField(max_length=255, blank=True, null=True)

    STORED_INDEX_PATTERN = re.compile(r"[0-9]+")

    def parse_answer_indexes(self):
        """Return the stored 1-based option indexes, refusing invalid data.

        An empty answer means "not answered" and scores zero. Anything else
        must be a comma-separated list of indexes that address this
        criterion's options; unreadable or out-of-range stored values raise
        :class:`InvalidCriteriaAnswerError` so scoring fails loudly instead
        of crashing or misreading the recorded choice.
        """

        if not self.answer:
            return []

        indexes = []
        for token in self.answer.split(","):
            if not self.STORED_INDEX_PATTERN.fullmatch(token):
                raise InvalidCriteriaAnswerError(
                    self, f"invalid choice {token!r}"
                )
            index = int(token)
            if not 1 <= index <= len(self.criteria.options):
                raise InvalidCriteriaAnswerError(
                    self,
                    f"choice {index} is outside the criterion's options",
                )
            indexes.append(index)
        return indexes

    def get_scores(self):
        scores = []
        for answer_index in self.parse_answer_indexes():
            option = self.criteria.options[answer_index - 1]
            score = option["score"]
            scores.append(score)

        if not scores:
            return [0]

        return scores

    def get_score(self):
        total_score = 0
        scores = self.get_scores()
        for score in scores:
            total_score += score
        return total_score

    def __str__(self):
        return f"{self.criteria.description}: {self.answer}"


class ProjectEvaluationScore(models.Model):
    submission = models.ForeignKey(
        ProjectSubmission, on_delete=models.CASCADE
    )

    review_criteria = models.ForeignKey(
        ReviewCriteria, on_delete=models.PROTECT
    )

    score = models.IntegerField()

    def __str__(self):
        return f"Score: {self.score} for submission by {self.submission.id}"


class ProjectStatistics(models.Model):
    project = models.OneToOneField(
        Project, on_delete=models.CASCADE, related_name="statistics"
    )

    total_submissions = models.IntegerField(default=0)

    # Fields for project_score
    min_project_score = models.IntegerField(null=True, blank=True)
    max_project_score = models.IntegerField(null=True, blank=True)
    avg_project_score = models.FloatField(null=True, blank=True)
    median_project_score = models.FloatField(null=True, blank=True)
    q1_project_score = models.FloatField(null=True, blank=True)
    q3_project_score = models.FloatField(null=True, blank=True)

    # Fields for project_learning_in_public_score
    min_project_learning_in_public_score = models.IntegerField(null=True, blank=True)
    max_project_learning_in_public_score = models.IntegerField(null=True, blank=True)
    avg_project_learning_in_public_score = models.FloatField(null=True, blank=True)
    median_project_learning_in_public_score = models.FloatField(null=True, blank=True)
    q1_project_learning_in_public_score = models.FloatField(null=True, blank=True)
    q3_project_learning_in_public_score = models.FloatField(null=True, blank=True)

    # Fields for peer_review_score
    min_peer_review_score = models.IntegerField(null=True, blank=True)
    max_peer_review_score = models.IntegerField(null=True, blank=True)
    avg_peer_review_score = models.FloatField(null=True, blank=True)
    median_peer_review_score = models.FloatField(null=True, blank=True)
    q1_peer_review_score = models.FloatField(null=True, blank=True)
    q3_peer_review_score = models.FloatField(null=True, blank=True)

    # Fields for peer_review_learning_in_public_score
    min_peer_review_learning_in_public_score = models.IntegerField(null=True, blank=True)
    max_peer_review_learning_in_public_score = models.IntegerField(null=True, blank=True)
    avg_peer_review_learning_in_public_score = models.FloatField(null=True, blank=True)
    median_peer_review_learning_in_public_score = models.FloatField(null=True, blank=True)
    q1_peer_review_learning_in_public_score = models.FloatField(null=True, blank=True)
    q3_peer_review_learning_in_public_score = models.FloatField(null=True, blank=True)

    # Fields for total_score
    min_total_score = models.IntegerField(null=True, blank=True)
    max_total_score = models.IntegerField(null=True, blank=True)
    avg_total_score = models.FloatField(null=True, blank=True)
    median_total_score = models.FloatField(null=True, blank=True)
    q1_total_score = models.FloatField(null=True, blank=True)
    q3_total_score = models.FloatField(null=True, blank=True)

    # Fields for time_spent
    min_time_spent = models.FloatField(null=True, blank=True)
    max_time_spent = models.FloatField(null=True, blank=True)
    avg_time_spent = models.FloatField(null=True, blank=True)
    median_time_spent = models.FloatField(null=True, blank=True)
    q1_time_spent = models.FloatField(null=True, blank=True)
    q3_time_spent = models.FloatField(null=True, blank=True)

    last_calculated = models.DateTimeField(auto_now=True)

    def get_value(self, field_name, stats_type):
        attribute_name = f"{stats_type}_{field_name}"
        return getattr(self, attribute_name)

    def get_stat_fields(self):
        sections = display.project_stat_sections()
        return display.build_stat_fields(self, sections)

    def __str__(self):
        return f"Statistics for {self.project.slug}"
