import yaml
from community_base.coursework.models import ReviewCriteriaSet
from community_base.coursework.project_criteria import CriteriaError, require_criteria
from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from courses.models.cohort import Cohort
from courses.models.project import CourseReviewCriteriaSet, PeerReview, Project, ProjectState
from courses.services.launch_validation import serialize_rows
from courses.services.project_criteria_sets import create_course_review_criteria_set

from .helpers import get_authorized_cohort_or_404, staff_required


class CriteriaSetForm(forms.Form):
    title = forms.CharField(max_length=255, widget=forms.TextInput(attrs={"class": "field-input"}))
    slug = forms.RegexField(
        r"^[a-z0-9]+(?:[-_][a-z0-9]+)*$",
        max_length=100,
        widget=forms.TextInput(attrs={"class": "field-input"}),
    )
    description = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"class": "field-input", "rows": 2}),
    )
    criteria = forms.CharField(
        label="Criteria YAML",
        max_length=30000,
        widget=forms.Textarea(attrs={"class": "field-input", "rows": 12, "spellcheck": "false"}),
        help_text="Paste a YAML list of criteria, or the contents of a criteria-set YAML file.",
    )

    def clean_criteria(self):
        try:
            data = yaml.safe_load(self.cleaned_data["criteria"])
            if isinstance(data, dict):
                data = data.get("criteria")
            return require_criteria(data, "Criteria")
        except yaml.YAMLError as error:
            raise ValidationError("Enter valid YAML for the criteria.") from error
        except CriteriaError as error:
            raise ValidationError(str(error)) from error


class CriteriaSelectionForm(forms.Form):
    project = forms.IntegerField(min_value=1)
    criteria_set = forms.IntegerField(min_value=1)


def _review_has_started(project):
    return project.state in (ProjectState.PEER_REVIEWING.value, ProjectState.COMPLETED.value)


@transaction.atomic
def assign_project_criteria(request, cohort):
    form = CriteriaSelectionForm(request.POST)
    if not form.is_valid():
        return HttpResponseBadRequest("Select a project and one criteria set.")
    selection = get_object_or_404(
        CourseReviewCriteriaSet.objects.select_related("criteria_set"),
        course_id=cohort.course_id,
        criteria_set_id=form.cleaned_data["criteria_set"],
        criteria_set__status=ReviewCriteriaSet.STATUS_PUBLISHED,
    )
    projects = Project.objects.filter(course=cohort, pk=form.cleaned_data["project"])
    serialize_rows(projects)
    project = get_object_or_404(projects)
    if (
        _review_has_started(project)
        or PeerReview.objects.filter(submission_under_evaluation__project=project).exists()
    ):
        messages.error(request, "The criteria set is locked because peer review has started.")
    else:
        project.criteria_set = selection.criteria_set
        project.criteria_set_operator_managed = True
        project.clean()
        project.save(update_fields=["criteria_set", "criteria_set_operator_managed"])
        messages.success(request, f"Saved the criteria set for {project.title}.")
    return redirect("studio_courses_project_criteria", course_slug=cohort.slug)


@staff_required
@require_http_methods(["GET", "HEAD", "POST"])
def project_criteria_settings(request, course_slug):
    cohort = get_authorized_cohort_or_404(
        request,
        course_slug,
        queryset=Cohort.objects.select_related("course").filter(course__isnull=False),
    )
    action = request.POST.get("action") if request.method == "POST" else None
    if action == "assign":
        return assign_project_criteria(request, cohort)
    if request.method == "POST" and action != "create":
        return HttpResponseBadRequest("Choose a criteria set action.")
    form = CriteriaSetForm(request.POST if action == "create" else None)
    if action == "create" and form.is_valid():
        try:
            create_course_review_criteria_set(course=cohort.course, **form.cleaned_data)
        except ValidationError as error:
            for message in error.messages:
                form.add_error(None, message)
        else:
            messages.success(request, "Created the criteria set.")
            return redirect("studio_courses_project_criteria", course_slug=cohort.slug)

    criteria_sets = list(
        CourseReviewCriteriaSet.objects.filter(course_id=cohort.course_id)
        .select_related("criteria_set")
        .order_by("criteria_set__title", "slug")
    )
    projects = list(
        Project.objects.filter(course=cohort)
        .select_related("criteria_set")
        .annotate(
            has_reviews=Exists(
                PeerReview.objects.filter(submission_under_evaluation__project_id=OuterRef("pk"))
            )
        )
        .order_by("submission_due_date", "pk")
    )
    rows = [
        {"project": project, "locked": _review_has_started(project) or project.has_reviews}
        for project in projects
    ]
    return render(
        request,
        "studio_courses/project_criteria.html",
        {
            "course": cohort,
            "form": form,
            "criteria_sets": criteria_sets,
            "published_sets": [
                item
                for item in criteria_sets
                if item.criteria_set.status == ReviewCriteriaSet.STATUS_PUBLISHED
            ],
            "rows": rows,
        },
    )
