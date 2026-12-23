from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect, render

from courses.models.cohort import Cohort, RegistrationCampaign
from studio_courses.forms import RegistrationCampaignForm
from .campaign_forms import (
    campaign_edit_context,
    campaign_form_course,
    campaign_form_initial,
    handle_campaign_form_post,
)
from .campaign_lifecycle import handle_campaign_lifecycle_post
from .campaign_registration_list import (
    campaign_registrations_context,
    campaign_registrations_context_data,
)
from .helpers import (
    allowed_course_ids_for_operator,
    can_operate_cohort,
    require_campaign_scope,
    staff_required,
)


def _scope_campaign_form(form, allowed_course_ids):
    if allowed_course_ids is None or "current_course" not in form.fields:
        return
    field = form.fields["current_course"]
    field.queryset = Cohort.objects.filter(course_id__in=allowed_course_ids).order_by(
        "finished", "-id"
    )
    field.required = True


@staff_required
def campaign_create(request):
    allowed_course_ids = allowed_course_ids_for_operator(request.user)
    if request.method == "POST":
        if allowed_course_ids is not None:
            raw_course_id = request.POST.get("current_course", "").strip()
            if not raw_course_id:
                raise PermissionDenied("You do not have operator access to this course.")
            target = Cohort.objects.filter(pk=raw_course_id).first()
            if target is None or not can_operate_cohort(request.user, target):
                raise PermissionDenied("You do not have operator access to this course.")
        form = RegistrationCampaignForm(request.POST)
        _scope_campaign_form(form, allowed_course_ids)
        if form.is_valid():
            campaign = form.save()
            messages.success(request, "Registration landing page created.")
            response = redirect("studio_courses_campaign_edit", campaign_slug=campaign.slug)
            return response
    else:
        initial = campaign_form_initial(request)
        initial_course = initial.get("current_course")
        if initial_course is not None and not can_operate_cohort(request.user, initial_course):
            raise PermissionDenied("You do not have operator access to this course.")
        form = RegistrationCampaignForm(initial=initial)
        _scope_campaign_form(form, allowed_course_ids)

    course = campaign_form_course(form)
    context = {
        "form": form,
        "campaign": None,
        "course": course,
        "page_title": "Create registration landing page",
        "submit_label": "Create landing page",
    }
    response = render(request, "studio_courses/campaign_form.html", context)
    return response


def campaign_edit_post_result(request, campaign):
    if request.POST.get("campaign_action"):
        post_result = handle_campaign_lifecycle_post(request, campaign)
        return post_result

    post_result = handle_campaign_form_post(request, campaign)
    return post_result


@staff_required
def campaign_edit(request, campaign_slug):
    campaigns = RegistrationCampaign.objects.select_related(
        "current_course", "current_course__course"
    )
    campaign = get_object_or_404(
        campaigns,
        slug=campaign_slug,
    )
    require_campaign_scope(request, campaign)
    allowed_course_ids = allowed_course_ids_for_operator(request.user)

    if request.method == "POST":
        post_result = campaign_edit_post_result(request, campaign)
        if post_result.response:
            return post_result.response
        campaign = post_result.campaign or campaign
        form = post_result.form
        open_new_cohort_form = post_result.open_new_cohort_form
    else:
        form = RegistrationCampaignForm(instance=campaign)
        open_new_cohort_form = None

    context = campaign_edit_context(
        campaign,
        form,
        open_new_cohort_form,
        allowed_course_ids=allowed_course_ids,
    )
    response = render(request, "studio_courses/campaign_form.html", context)
    return response


@staff_required
def campaign_registrations(request, campaign_slug):
    campaigns = RegistrationCampaign.objects.select_related(
        "current_course", "current_course__course"
    )
    campaign = get_object_or_404(
        campaigns,
        slug=campaign_slug,
    )
    require_campaign_scope(request, campaign)
    context_data = campaign_registrations_context_data(request, campaign)
    context = campaign_registrations_context(context_data)
    response = render(request, "studio_courses/campaign_registrations.html", context)
    return response
