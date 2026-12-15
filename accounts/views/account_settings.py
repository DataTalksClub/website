from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render

from accounts.email_preferences import EMAIL_PREFERENCE_CATEGORIES
from accounts.forms import AccountSettingsForm, cached_ordered_countries
from accounts.services import downloads_catalog
from accounts.services.social_connections import (
    connectable_providers,
    list_social_connections,
)
from accounts.services.timezones import browser_timezone_name, get_timezone_label
from accounts.views.account_toggles import LOCAL_ACCOUNT_TOGGLE_FIELDS
from course_management.mail_payloads import normalized_user_email
from courses.models import CourseRegistration, Enrollment


@login_required
def account_settings(request):
    user = request.user
    form = _account_settings_form(request, user)

    if request.method == "POST" and form.is_valid():
        form.save()
        response = redirect("account_settings")
        return response

    context = _account_settings_context(request, user, form)
    response = render(
        request,
        "accounts/account_settings.html",
        context,
    )
    return response


def _account_settings_form(request, user):
    if request.method != "POST":
        return AccountSettingsForm(instance=user)

    post_data = _account_settings_post_data(request, user)
    return AccountSettingsForm(
        post_data,
        instance=user,
    )


def _account_settings_post_data(request, user):
    data = request.POST.copy()
    if "preferred_timezone" not in data:
        data["preferred_timezone"] = user.preferred_timezone
    _preserve_local_account_toggles(data, user)
    return data


def _preserve_local_account_toggles(data, user):
    from courses.models.learner_profile import learner_profile_for, profile_field_default

    profile = learner_profile_for(user)
    for field in LOCAL_ACCOUNT_TOGGLE_FIELDS:
        value = getattr(profile, field) if profile is not None else profile_field_default(field)
        if value:
            data[field] = "on"
        else:
            data.pop(field, None)


def _account_settings_context(request, user, form):
    # Both row lists are materialized here, not lazily in the template: the
    # template's ``{% if %}``/``{% for %}`` would otherwise run each read
    # inside the outermost template render, where the access log counts it
    # toward ``render_ms``.  The enrollment rows join their cohort's family
    # in the same read: the template names the family per row
    # (``enrollment.course.course.slug``), and without the join every
    # enrollment cost its own family lookup during the render.
    enrollments = list(
        Enrollment.objects.filter(student=user)
        .select_related("course__course")
        .only("display_name", "course__title", "course__identifier", "course__course__slug")
        .order_by("course__title")
    )
    preferred_timezone_label = get_timezone_label(user.preferred_timezone)
    browser_timezone_label = _browser_timezone_label(request, user)
    social_connections = list_social_connections(user)

    return {
        "form": form,
        "learner_profile": _learner_profile(user),
        "enrollments": enrollments,
        "course_registrations": list(_user_course_registrations(user)),
        "resource_downloads": downloads_catalog.user_downloads(user),
        "preferred_timezone_label": preferred_timezone_label,
        "browser_timezone_label": browser_timezone_label,
        "email_preference_categories": EMAIL_PREFERENCE_CATEGORIES,
        # The registration form's country list, for the shared combobox.
        "country_options": cached_ordered_countries(),
        # Sign-in methods moved here from the separate /accounts/3rdparty/ page.
        "social_connections": social_connections,
        # Only providers the member has not linked yet are offered to connect.
        "connectable_providers": connectable_providers(request, social_connections),
    }


def _learner_profile(user):
    from courses.models.learner_profile import learner_profile_for

    return learner_profile_for(user)


def _user_course_registrations(user):
    from django.db.models import Q

    email_normalized = normalized_user_email(user)
    filters = Q(user=user)
    if email_normalized:
        filters = filters | Q(email_normalized=email_normalized)
    # The template reads the campaign per row (its title) but never the
    # cohort: joining only the campaign keeps the row narrow.
    return (
        CourseRegistration.objects.filter(filters)
        .select_related("campaign")
        .only("email_normalized", "email_confirmed", "campaign__title")
        .order_by("-created_at")
    )


def _browser_timezone_label(request, user):
    if user.preferred_timezone:
        return ""

    browser_timezone = browser_timezone_name(request)
    if not browser_timezone:
        return ""
    return get_timezone_label(browser_timezone)
