"""Site adapter for the shared community-base project submission form (#456).

The field contract and its validation live in ``community_base.coursework``
(C5.2n, pinned at v0.5.20); this module is the site-side adoption for
``courses.models.project.ProjectSubmission``, mirroring the AI Shipping Labs
adapter (AI-Shipping-Labs/website#1777).

- ``ProjectSubmissionTarget`` exposes the package project toggles for one site
  ``Project``: every submission on this site captures the commit id, and peer
  review is cohort-based, so the package pooled-review lock never applies;
  the remaining toggles and the state lock come from the model, while the
  package deadline lock never applies (the site's state machine owns closure).
- ``ProjectSubmissionForm`` subclasses the shared form so saving writes the
  site's ``ProjectSubmission``; the package save path writes the package
  coursework models and must not be used for persistence on this site. The
  FAQ contribution field is the documented subclass extra field and keeps the
  site's enforced ``clean_faq_contribution_url`` check.
- The site renders its own certificate-name block and saves the confirmed
  name to the learner profile.
"""

from copy import copy
from typing import cast

from community_base.coursework.project_forms import (
    ProjectSubmissionForm as BaseProjectSubmissionForm,
)
from django import forms
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.db.models import Model
from django.db.models.expressions import RawSQL
from django.db.models.sql import InsertQuery, UpdateQuery
from django.utils import timezone

from courses.certificate_pages import recipient_name
from courses.models.cohort import Enrollment
from courses.models.learner_profile import LearnerProfile
from courses.models.project import ProjectState, ProjectSubmission
from courses.random_names import generate_random_name, is_generated_name
from courses.registration_wall import require_registration_approval
from courses.services.deadline_availability import project_accepting_submissions
from courses.services.enrollment import enroll_learner
from courses.validators.url_status_transport import clean_faq_contribution_url


class ProjectSubmissionTarget:
    """The package project-toggles contract for one site ``Project``."""

    # Every submission captures the commit id, and peer review is
    # cohort-based: the package pooled-review lock never applies.
    commit_id_field = True
    uses_pooled_review = False

    def __init__(self, project):
        self.project = project

    @property
    def submission_due_date(self):
        """The deadline once it has closed the project, otherwise ``None``.

        Save, update, and removal stay available for as long as the site's
        own gate accepts submissions (issue #456), so an open dated project
        presents as undated to the package deadline lock. When the managed
        deadline has closed a project that staff have not moved on yet, the
        form locks with the write gate: it must not offer an edit the save
        refuses (issue #794).
        """
        project = self.project
        if project.state != ProjectState.COLLECTING_SUBMISSIONS.value:
            return None
        if project_accepting_submissions(project):
            return None
        return project.submission_due_date

    def __getattr__(self, name):
        # The remaining toggles and the state lock are the model's own
        # fields: learning_in_public_cap_project, time_spent_project_field,
        # faq_contribution_field, state.
        return getattr(self.project, name)


class ProjectSubmissionForm(BaseProjectSubmissionForm):
    """The shared form persisting to the site's ``ProjectSubmission``."""

    extra_fields_template = "include/project_submission_extra_fields.html"

    certificate_recipient = forms.CharField(
        label="Name on your certificate",
        max_length=255,
        widget=forms.TextInput(attrs={"class": "cb-input", "autocomplete": "name"}),
    )
    certificate_name_confirmed = forms.BooleanField(
        label="I confirm this is the name I want on my certificate.",
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )

    # The shared base attribute's type does not resolve under this site's
    # django-stubs run; this form persists the site's ProjectSubmission rows.
    submission: ProjectSubmission | None

    description = forms.CharField(
        label="Project description",
        required=False,
        max_length=5000,
        widget=forms.Textarea,
    )
    faq_contribution_url = forms.URLField(
        label="FAQ contribution PR or issue URL",
        required=False,
    )

    def __init__(
        self,
        data=None,
        *,
        project,
        submission=None,
        enrollment=None,
        user=None,
        resolve_commit: bool = False,
        auth_headers=None,
        **kwargs,
    ):
        super().__init__(
            data,
            project=ProjectSubmissionTarget(project),
            submission=submission,
            enrollment=enrollment,
            user=user,
            # The site renders the name and its confirmation together.
            certificate_name_field=False,
            resolve_commit=resolve_commit,
            auth_headers=auth_headers,
            **kwargs,
        )
        # The shared template already has dedicated guidance for these fields.
        self.fields["commit_id"].help_text = ""
        if "learning_in_public_links" in self.fields:
            self.fields["learning_in_public_links"].help_text = ""
        if not project.faq_contribution_field:
            self.fields.pop("faq_contribution_url", None)

    def add_prefix(self, field_name: str) -> str:
        # Preserve the POST parameter while using the shared extra-fields slot.
        return super().add_prefix(
            "certificate_name" if field_name == "certificate_recipient" else field_name
        )

    @property
    def generated_leaderboard_name(self) -> str:
        name = self.enrollment.display_name.strip() if self.enrollment else ""
        return name if is_generated_name(name) else ""

    def _initial_from(self, submission, enrollment) -> dict:
        initial = super()._initial_from(submission, enrollment)
        name = initial.pop("certificate_name", "")
        if submission is not None:
            initial["description"] = submission.description
        if enrollment is not None:
            name = recipient_name(enrollment) or enrollment.display_name.strip()
        elif getattr(self.user, "is_authenticated", False):
            name = _profile_certificate_name(self.user).strip() or name
        initial["certificate_recipient"] = name
        return initial

    def clean_certificate_recipient(self) -> str:
        name = self.cleaned_data["certificate_recipient"]
        if (
            name == self.generated_leaderboard_name
            and self.data.get("confirmed_leaderboard_name") != name
        ):
            raise ValidationError(
                "Enter the name you want on your certificate or confirm the generated name "
                "in the confirmation pop-up.",
                code="leaderboard_name_unconfirmed",
            )
        return name

    def clean_faq_contribution_url(self):
        url = self.cleaned_data.get("faq_contribution_url") or ""
        try:
            return clean_faq_contribution_url(url)
        except ValidationError as error:
            raise ValidationError(error.messages) from None

    def save(self) -> tuple[ProjectSubmission, bool]:
        """Create or update the site submission. Call only after ``is_valid()``.

        Keeps the site's update semantics: ``submitted_at`` is refreshed so
        deadline reminders see the latest activity, and a missing enrollment
        is created only inside the save transaction, so a rejected POST
        leaves nothing behind.
        """
        require_registration_approval(self.project.project.course, self.user)
        with transaction.atomic():
            enrollment = self._save_enrollment()
            submission = self.prepare_submission(enrollment)
            submission.full_clean()
            submission.save()
            self._save_certificate_name()
        created = self.submission is None
        self.submission = submission
        return submission, created

    def prepare_submission(self, enrollment: Enrollment | None) -> ProjectSubmission:
        """Apply validated form data before any submission or profile write."""
        data = self.cleaned_data
        submission = self.submission
        if submission is None:
            submission = ProjectSubmission(
                project=self.project.project, student=self.user, enrollment=enrollment
            )
        else:
            submission.submitted_at = timezone.now()
        submission.github_link = data["github_link"]
        if self.resolved_commit:
            submission.commit_id = self.resolved_commit
        elif self.clear_commit:
            submission.commit_id = ""
        else:
            submission.commit_id = data.get("commit_id", "")
        if "learning_in_public_links" in self.fields:
            submission.learning_in_public_links = data.get("learning_in_public_links") or []
        if "time_spent" in self.fields:
            submission.time_spent = data.get("time_spent")
        if "faq_contribution_url" in self.fields:
            submission.faq_contribution_url = data.get("faq_contribution_url") or ""
        submission.description = (data.get("description") or "").strip()
        submission.invalid_repository_flagged = False
        return submission

    def _save_enrollment(self) -> Enrollment:
        """The learner's enrollment, created only inside the save transaction."""
        if self.submission is not None:
            return self.submission.enrollment
        enrollment, _ = enroll_learner(self.user, self.project.project.course)
        self.enrollment = enrollment
        return enrollment

    def _save_certificate_name(self) -> None:
        """Persist the confirmed certificate name to the learner profile."""
        from courses.models.learner_profile import ensure_learner_profile

        profile = ensure_learner_profile(self.user)
        profile.certificate_name = self.cleaned_data["certificate_recipient"]
        profile.save(update_fields=["certificate_name"])


def _profile_certificate_name(user) -> str:
    from courses.models.learner_profile import (
        learner_profile_for,
        profile_field_default,
    )

    profile = learner_profile_for(user)
    return (
        profile.certificate_name
        if profile is not None
        else profile_field_default("certificate_name")
    ) or ""


def build_project_submission_form(
    project,
    *,
    user,
    data=None,
    enrollment=None,
    resolve_commit: bool = False,
    auth_headers=None,
    viewer_rows_loaded: bool = False,
    submission=None,
):
    """The adapter form for the viewer's own submission.

    The enrollment is looked up without creating it: the save path creates a
    missing enrollment inside its transaction, so a rejected POST leaves
    nothing behind. The project page has already read the viewer's
    enrollment and submission and passes both with ``viewer_rows_loaded``
    (``None`` then means "none exists"). Without an enrollment,
    learning-in-public links stay enabled, which matches a brand-new
    enrollment.
    """
    if not viewer_rows_loaded:
        submission = None
    if user.is_authenticated and not viewer_rows_loaded:
        if enrollment is None:
            enrollment = Enrollment.objects.filter(
                student=user,
                course=project.course,
            ).first()
        submission = ProjectSubmission.objects.filter(
            project=project,
            student=user,
            volunteer_review_only=False,
        ).first()
    return ProjectSubmissionForm(
        data,
        project=project,
        submission=submission,
        enrollment=enrollment,
        user=user,
        resolve_commit=resolve_commit,
        auth_headers=auth_headers,
    )


def insert_sql(instance: Model, *, include_pk: bool = False):
    """Compile the model defaults, timestamps and DB adapters into one INSERT."""
    model = type(instance)
    fields = [field for field in model._meta.concrete_fields if include_pk or not field.primary_key]
    query = InsertQuery(model)
    query.insert_values(fields, [instance])
    (statement,) = query.get_compiler(connection=connection).as_sql()
    return statement


def insert_from(sql: str, source: str) -> str:
    """Make a compiled single-row INSERT conditional on a CTE's returned row."""
    head, values = sql.split(" VALUES (", 1)
    return f"{head} SELECT {values[:-1]} FROM {source}"


def _submission_sql(submission: ProjectSubmission, form: ProjectSubmissionForm):
    if submission.pk is None:
        return insert_sql(submission)
    fields = {
        "github_link",
        "commit_id",
        "description",
        "submitted_at",
        "invalid_repository_flagged",
    }
    fields.update(
        name
        for name in ("time_spent", "learning_in_public_links", "faq_contribution_url")
        if name in form.fields
    )
    rows = ProjectSubmission.objects.filter(pk=submission.pk)
    query = cast(UpdateQuery, rows.query.chain(UpdateQuery))
    query.add_update_values({name: getattr(submission, name) for name in fields})
    return query.get_compiler(connection=connection).as_sql()


def _write_submission(
    submission: ProjectSubmission,
    form: ProjectSubmissionForm,
    *,
    enrollment: Enrollment | None = None,
) -> tuple[int, int] | None:
    """Write all learner rows together. No row returns on an enrollment race."""
    ctes, params = [], []
    row = submission
    if enrollment is not None:
        enrollment_sql, enrollment_params = insert_sql(enrollment)
        ctes.append(
            f'new_enrollment AS ({enrollment_sql} ON CONFLICT ("student_id", "course_id") '
            'DO NOTHING RETURNING "id")'
        )
        params.extend(enrollment_params)
        row = copy(submission)
        row.enrollment_id = RawSQL('new_enrollment."id"', ())

    profile = LearnerProfile(
        user=form.user, certificate_name=form.cleaned_data["certificate_recipient"]
    )
    profile_sql, profile_params = insert_sql(profile)
    if enrollment is not None:
        profile_sql = insert_from(profile_sql, "new_enrollment")
    ctes.append(
        f'profile AS ({profile_sql} ON CONFLICT ("user_id") DO UPDATE '
        'SET "certificate_name" = EXCLUDED."certificate_name" '
        'WHERE "courses_learnerprofile"."certificate_name" IS DISTINCT FROM '
        'EXCLUDED."certificate_name")'
    )
    params.extend(profile_params)

    sql, submission_params = _submission_sql(row, form)
    if enrollment is not None:
        sql = insert_from(sql, "new_enrollment")
    if ctes:
        sql = f"WITH {', '.join(ctes)} {sql}"
    with connection.cursor() as cursor:
        cursor.execute(f'{sql} RETURNING "id", "enrollment_id"', [*params, *submission_params])
        return cast("tuple[int, int] | None", cursor.fetchone())


def save_locked_project_submission(
    form: ProjectSubmissionForm,
) -> tuple[ProjectSubmission, Enrollment | None]:
    """Save a validated, authorized POST. Return its newly created enrollment, if any."""
    submission = form.prepare_submission(form.enrollment)
    # The locked route resolved the project, the session resolved the user,
    # and the enrollment comes from the same primary lookup or is inserted
    # below. PostgreSQL still enforces the foreign keys at commit.
    submission.full_clean(exclude={"project", "student", "enrollment"})
    new_enrollment = None
    if submission.enrollment_id is not None:
        saved = _write_submission(submission, form)
    else:
        enrollment = Enrollment(
            student=submission.student,
            course=submission.project.course,
            display_name=generate_random_name(),
        )
        saved = _write_submission(submission, form, enrollment=enrollment)
        if saved is not None:
            enrollment.pk = saved[1]
            enrollment._state.adding = False
            enrollment._state.db = connection.alias
            new_enrollment = enrollment
            submission.enrollment = enrollment
        else:
            # Another enrollment action won the unique-key race. Its row is
            # visible to this new statement. Only the creator confirms it.
            submission.enrollment = Enrollment.objects.get(
                student=enrollment.student, course=enrollment.course
            )
            saved = _write_submission(submission, form)
    if saved is None:
        raise ProjectSubmission.DoesNotExist("The submission was removed during the save.")
    submission.pk = saved[0]
    submission._state.adding = False
    submission._state.db = connection.alias
    form.submission = submission
    return submission, new_enrollment
