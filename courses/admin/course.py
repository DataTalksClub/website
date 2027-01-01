import csv
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import render
from django.urls import path
from django.utils import timezone
from unfold.admin import ModelAdmin, TabularInline
from unfold.widgets import UnfoldAdminTextareaWidget, UnfoldAdminTextInputWidget

from courses.leaderboard import update_leaderboard
from courses.models.cohort import (
    Cohort,
    Course,
    CourseRegistration,
    LeaderboardComplaint,
    RegistrationCampaign,
)
from courses.models.course_sponsor import CourseSponsor
from courses.models.curriculum import CurriculumFlowItem, Module, Unit
from courses.models.homework import Homework, Question
from courses.models.project import (
    Project,
    ProjectCriteriaAssignment,
    ReviewCriteria,
    criteria_for_project,
)
from courses.validators.criteria_validators import (
    validate_review_criteria_options,
)

CRITERIA_DESCRIPTION_WIDGET = UnfoldAdminTextInputWidget(
    attrs={"size": "60"}
)
CRITERIA_OPTIONS_WIDGET = UnfoldAdminTextareaWidget(
    attrs={"cols": 60, "rows": 4}
)


class CriteriaForm(forms.ModelForm):
    class Meta:
        model = ReviewCriteria
        fields = "__all__"
        widgets = {
            "description": CRITERIA_DESCRIPTION_WIDGET,
            "options": CRITERIA_OPTIONS_WIDGET,
        }

    def clean_options(self):
        """Validate the options field to ensure it has the correct structure."""
        options = self.cleaned_data.get("options")

        if options is None:
            raise ValidationError("Options field cannot be empty.")

        try:
            validate_review_criteria_options(options)
        except ValidationError as exc:
            error_messages = getattr(exc, "messages", None)
            if error_messages:
                error_msg = error_messages[0]
            else:
                error_msg = str(exc)

            raise ValidationError(
                f"Invalid options format. {error_msg}\n\n"
                f"Expected format:\n"
                f'[{{"criteria": "Poor", "score": 0}}, '
                f'{{"criteria": "Good", "score": 1}}, ...]'
            ) from exc

        return options


class CriteriaInline(TabularInline):
    model = ReviewCriteria
    form = CriteriaForm
    extra = 0


def update_leaderboard_admin(modeladmin, request, queryset):
    for course in queryset:
        update_leaderboard(course)
        modeladmin.message_user(
            request,
            f"Leaderboard updated for course {course}",
            level=messages.SUCCESS,
        )


update_leaderboard_admin.short_description = "Update leaderboard"


def duplicate_course(modeladmin, request, queryset):
    current_year = timezone.now().year

    for course in queryset:
        new_course = _duplicate_course(course, current_year)
        modeladmin.message_user(
            request,
            f"Course '{course.title}' was duplicated to "
            f"'{new_course.title}'",
            level=messages.SUCCESS,
        )


duplicate_course.short_description = "Duplicate selected courses"


def _duplicate_course(course, current_year):
    target_year = _next_duplicate_year(course, current_year)
    target_identifier = _next_duplicate_identifier(course, str(target_year))
    duplicate_fields = _course_duplicate_fields(
        course,
        target_year,
        target_identifier,
    )
    with transaction.atomic():
        new_course = Cohort.objects.create(**duplicate_fields)
        _copy_curriculum(course, new_course)
    return new_course


def _next_duplicate_year(course, requested_year):
    """Choose the requested year unless this Course already has that edition."""

    used_years = set(
        Cohort.objects.filter(course=course.course).values_list("year", flat=True)
    )
    year = requested_year
    while year in used_years:
        year += 1
    return year


def _next_duplicate_identifier(course, requested_identifier):
    """Choose a unique route identifier within the reusable Course family."""

    used_identifiers = set(
        Cohort.objects.filter(course=course.course).values_list(
            "identifier",
            flat=True,
        )
    )
    identifier = requested_identifier
    suffix = 2
    while identifier in used_identifiers:
        identifier = f"{requested_identifier}-{suffix}"
        suffix += 1
    return identifier


def _course_duplicate_fields(course, current_year, identifier):
    title = _year_rollover_value(course.title, current_year, " ")
    slug = _year_rollover_value(course.slug, current_year, "-")
    return {
        "course": course.course,
        "identifier": identifier,
        "year": current_year,
        "title": title,
        "slug": slug,
        "description": course.description,
        "outcome": course.outcome,
        "start_date": course.start_date,
        "end_date": course.end_date,
        "registration_url": course.registration_url,
        "github_repo_url": course.github_repo_url,
        "social_media_hashtag": course.social_media_hashtag,
        "first_homework_scored": False,
        "finished": False,
        "project_passing_score": course.project_passing_score,
        "curriculum_format": course.curriculum_format,
        "visible": course.visible,
    }


def _year_rollover_value(value, current_year, separator):
    previous_year = str(current_year - 1)
    current_year_text = str(current_year)
    if previous_year in value:
        return value.replace(previous_year, current_year_text)
    return f"{value}{separator}{current_year}"


def _copy_curriculum(source_course, target_course):
    """Copy curriculum definitions without learner or lifecycle history."""

    homework_map = {}
    for homework in Homework.objects.filter(course=source_course).order_by("id"):
        fields = _copyable_fields(homework, excluded={"id", "course"})
        copied_homework = Homework.objects.create(course=target_course, **fields)
        homework_map[homework.pk] = copied_homework
        for question in Question.objects.filter(homework=homework).order_by("id"):
            question_fields = _copyable_fields(question, excluded={"id", "homework"})
            Question.objects.create(homework=copied_homework, **question_fields)

    project_map = {}
    source_projects = list(
        Project.objects.filter(course=source_course).order_by("id")
    )
    for project in source_projects:
        fields = _copyable_fields(project, excluded={"id", "course"})
        project_map[project.pk] = Project.objects.create(
            course=target_course,
            **fields,
        )

    source_criteria = list(
        ReviewCriteria.objects.filter(course=source_course).order_by("id")
    )
    assignments = list(
        ProjectCriteriaAssignment.objects.filter(project__course=source_course)
        .select_related("criteria")
        .order_by("project_id", "position", "id")
    )
    seen_criteria = {criteria.pk for criteria in source_criteria}
    for assignment in assignments:
        if assignment.criteria_id not in seen_criteria:
            source_criteria.append(assignment.criteria)
            seen_criteria.add(assignment.criteria_id)

    criteria_map = {}
    for criteria in source_criteria:
        criteria_map[criteria.pk] = ReviewCriteria.objects.create(
            course=target_course,
            description=criteria.description,
            options=criteria.options,
            review_criteria_type=criteria.review_criteria_type,
        )

    for project in source_projects:
        project_assignments = list(
            ProjectCriteriaAssignment.objects.filter(project=project)
            .select_related("criteria")
            .order_by("position", "id")
        )
        if not project_assignments:
            project_assignments = [
                (criteria, position)
                for position, criteria in enumerate(criteria_for_project(project))
            ]
        else:
            project_assignments = [
                (assignment.criteria, assignment.position)
                for assignment in project_assignments
            ]
        for criteria, position in project_assignments:
            copied_criteria = criteria_map.get(criteria.pk)
            if copied_criteria is None:
                continue
            ProjectCriteriaAssignment.objects.create(
                project=project_map[project.pk],
                criteria=copied_criteria,
                position=position,
            )

    module_map = {}
    for module in Module.objects.filter(cohort=source_course).order_by("position", "id"):
        copied_module = Module.objects.create(
            cohort=target_course,
            position=module.position,
            slug=module.slug,
            title=module.title,
            link=module.link,
            terminal_homework=homework_map[module.terminal_homework_id],
        )
        module_map[module.pk] = copied_module
        for unit in Unit.objects.filter(module=module).order_by("position", "id"):
            Unit.objects.create(
                module=copied_module,
                position=unit.position,
                slug=unit.slug,
                title=unit.title,
                link=unit.link,
            )

    for flow_item in CurriculumFlowItem.objects.filter(
        cohort=source_course
    ).order_by("position", "id"):
        CurriculumFlowItem.objects.create(
            cohort=target_course,
            position=flow_item.position,
            module=module_map.get(flow_item.module_id),
            project=project_map.get(flow_item.project_id),
        )


def _copyable_fields(instance, *, excluded):
    fields = {}
    for field in instance._meta.concrete_fields:
        if field.name in excluded:
            continue
        fields[field.name] = getattr(instance, field.name)
    return fields


class CourseSponsorInline(TabularInline):
    """The family's sponsors from the sponsor directory, in ``position`` order."""

    model = CourseSponsor
    fields = ["sponsor", "position", "note"]
    extra = 0


@admin.register(Course)
class CourseFamilyAdmin(ModelAdmin):
    inlines = [CourseSponsorInline]
    list_display = ["title", "slug", "visible"]
    search_fields = ["title", "slug"]
    fields = [
        "title",
        "slug",
        "starting_point",
        "prerequisites",
        "weekly_commitment",
        "progression",
        "outcome",
        "project_summary",
        "description",
        "newsletter_offer",
        "catalog_topic",
        "catalog_level",
        "catalog_duration_weeks",
        "catalog_duration_from_cohort_dates",
        "catalog_hours_per_week",
        "catalog_tools",
        "catalog_project",
        "catalog_fits",
        "visible",
    ]


@admin.register(Cohort)
class CourseAdmin(ModelAdmin):
    actions = [update_leaderboard_admin, duplicate_course]
    inlines = [CriteriaInline]
    list_display = [
        "title",
        "identifier",
        "curriculum_format",
        "start_date",
        "end_date",
        "visible",
        "featured",
        "finished",
    ]
    list_filter = ["featured", "visible"]


admin.site.register(Module, ModelAdmin)
admin.site.register(Unit, ModelAdmin)
admin.site.register(CurriculumFlowItem, ModelAdmin)


@admin.register(RegistrationCampaign)
class RegistrationCampaignAdmin(ModelAdmin):
    prepopulated_fields = {"slug": ("title",)}
    list_display = [
        "title",
        "slug",
        "current_course",
        "is_active",
        "requires_approval",
    ]
    search_fields = ["title", "slug"]
    list_filter = [
        "is_active",
        "requires_approval",
        "exclude_from_suggestions",
        "current_course",
    ]
    readonly_fields = ["created_at", "updated_at"]
    filter_horizontal = ["suggested_campaigns"]
    fieldsets = [
        (
            "Landing page",
            {
                "fields": [
                    "title",
                    "slug",
                    "edition_label",
                    "current_course",
                    "is_active",
                    "requires_approval",
                    "application_notice",
                    "registration_questions",
                    "hero_image_url",
                    "video_url",
                    "meta_description",
                    "marketing_markdown",
                ]
            },
        ),
        (
            "Cross-sell",
            {
                "description": (
                    "Courses suggested after someone registers here. Curated "
                    "picks come first, then the soonest-starting open courses. "
                    "See _docs/runbooks/cross-sell.md."
                ),
                "fields": ["suggested_campaigns", "exclude_from_suggestions"],
            },
        ),
        (
            "Timestamps",
            {
                "classes": ["collapse"],
                "fields": ["created_at", "updated_at"],
            },
        ),
    ]


@admin.register(CourseRegistration)
class CourseRegistrationAdmin(ModelAdmin):
    change_list_template = "admin/courses/courseregistration/change_list.html"
    list_display = [
        "email_normalized",
        "campaign",
        "course",
        "company_name",
        "country",
        "ukraine_region",
        "automation_exclusion",
        "region",
        "role",
        "status",
        "auto_approved_at",
        "created_at",
    ]
    search_fields = ["email", "email_normalized", "name", "company_name"]
    list_filter = [
        "campaign",
        "course",
        "region",
        "ukraine_region",
        "role",
        "status",
        "source",
    ]
    actions = ["approve_registrations", "reject_registrations"]
    readonly_fields = [
        "email_normalized",
        "referred_by",
        "created_at",
        "updated_at",
        "auto_approved_at",
    ]
    fieldsets = [
        (
            "Registration",
            {
                "fields": [
                    "campaign",
                    "course",
                    "user",
                    "email",
                    "email_normalized",
                    "name",
                    "company_name",
                    "country",
                    "ukraine_region",
                    "region",
                    "role",
                    "experience",
                    "years_experience",
                    "prereq_python",
                    "prereq_docker",
                    "prereq_http_apis",
                    "prereq_cli",
                    "linkedin_url",
                    "github_url",
                    "motivation",
                    "comment",
                    "accepted_newsletter",
                    "accepted_nebius_sharing",
                ]
            },
        ),
        (
            "Review",
            {
                "fields": ["status"],
            },
        ),
        (
            "Source",
            {
                "fields": ["source", "referred_by"],
            },
        ),
        (
            "Timestamps",
            {
                "classes": ["collapse"],
                "fields": ["created_at", "updated_at", "auto_approved_at"],
            },
        ),
    ]

    @admin.display(description="Automation exclusion", empty_value="—")
    def automation_exclusion(self, obj):
        from courses.genmedia_policy import CAMPAIGN_SLUG, excluded_reason

        if obj.campaign_id and obj.campaign.slug == CAMPAIGN_SLUG:
            reason = excluded_reason(obj)
            return f"excluded: {reason}" if reason else ""
        return ""

    def get_urls(self):
        return [
            path(
                "genmedia-approval-preview/",
                self.admin_site.admin_view(self.genmedia_approval_preview),
                name="genmedia_approval_preview",
            ),
            *super().get_urls(),
        ]

    def genmedia_approval_preview(self, request):
        from courses.genmedia_policy import AUTO_APPROVAL_TIMEZONE, CAMPAIGN_SLUG

        if not self.has_view_permission(request):
            raise PermissionDenied
        campaign = RegistrationCampaign.objects.filter(slug=CAMPAIGN_SLUG).first()
        registrations = CourseRegistration.objects.none()
        latest_at = None
        local_date = None
        if campaign is not None:
            registrations = CourseRegistration.objects.filter(
                campaign=campaign,
                course_id=campaign.current_course_id,
                auto_approved_at__isnull=False,
            )
            latest = registrations.order_by("-auto_approved_at").first()
            if latest is not None:
                zone = ZoneInfo(AUTO_APPROVAL_TIMEZONE)
                latest_at = latest.auto_approved_at
                local_date = timezone.localtime(latest_at, zone).date()
                local_start = timezone.make_aware(
                    datetime.combine(local_date, time.min), zone
                )
                local_end = timezone.make_aware(
                    datetime.combine(local_date + timedelta(days=1), time.min), zone
                )
                registrations = registrations.filter(
                    auto_approved_at__gte=local_start,
                    auto_approved_at__lt=local_end,
                ).order_by("auto_approved_at", "pk")

        if request.GET.get("format") == "csv":
            response = HttpResponse(content_type="text/csv; charset=utf-8")
            filename_date = local_date.isoformat() if local_date else "empty"
            response["Content-Disposition"] = (
                f'attachment; filename="genmedia-approved-{filename_date}.csv"'
            )
            writer = csv.writer(response)
            writer.writerow(("name", "email", "country", "ukraine_region", "approved_at"))
            zone = ZoneInfo(AUTO_APPROVAL_TIMEZONE)
            for registration in registrations:
                writer.writerow(
                    (
                        registration.name,
                        registration.email,
                        registration.country,
                        registration.get_ukraine_region_display(),
                        timezone.localtime(registration.auto_approved_at, zone).isoformat(),
                    )
                )
            return response

        context = {
            **self.admin_site.each_context(request),
            "opts": self.model._meta,
            "registrations": registrations,
            "latest_at": latest_at,
            "local_date": local_date,
        }
        return render(request, "admin/courses/courseregistration/genmedia_preview.html", context)

    def save_model(self, request, obj, form, change):
        # A single-object status edit is an operator review decision: save
        # normally first, then route a changed decision through the review
        # service so the applicant is notified once per decision, exactly
        # like the bulk actions below.
        from courses.services.application_notifications import review_registration

        previous_status = None
        if change:
            previous_status = (
                CourseRegistration.objects.filter(pk=obj.pk)
                .values_list("status", flat=True)
                .first()
            )
        super().save_model(request, obj, form, change)
        if (
            previous_status is not None
            and previous_status != obj.status
            and obj.status
            in (
                CourseRegistration.Status.APPROVED,
                CourseRegistration.Status.REJECTED,
            )
        ):
            review_registration(obj, obj.status)

    @admin.action(description="Approve selected applications")
    def approve_registrations(self, request, queryset):
        # Per-object review decisions, not ``queryset.update``: a bulk SQL
        # update bypasses model lifecycle and would skip the applicant
        # email, so direct status writes stay unsuitable for decisions.
        from courses.services.application_notifications import review_registration

        approved = 0
        for registration in queryset.iterator():
            _, changed, _ = review_registration(
                registration, CourseRegistration.Status.APPROVED
            )
            approved += 1 if changed else 0
        self.message_user(
            request,
            f"Approved {approved} application(s); applicants were notified.",
        )

    @admin.action(description="Reject selected applications")
    def reject_registrations(self, request, queryset):
        from courses.services.application_notifications import review_registration

        rejected = 0
        for registration in queryset.iterator():
            _, changed, _ = review_registration(
                registration, CourseRegistration.Status.REJECTED
            )
            rejected += 1 if changed else 0
        self.message_user(
            request,
            f"Rejected {rejected} application(s); applicants were notified.",
        )


@admin.register(LeaderboardComplaint)
class LeaderboardComplaintAdmin(ModelAdmin):
    list_display = [
        "enrollment",
        "issue_type",
        "resolved",
        "created_at",
        "resolved_at",
    ]
    list_filter = ["resolved", "issue_type", "enrollment__course"]
    search_fields = [
        "description",
        "enrollment__display_name",
        "enrollment__student__email",
        "reporter__email",
    ]
    readonly_fields = ["created_at"]
