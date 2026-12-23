from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import DateTimeField, Q, Value
from django.db.models.functions import JSONObject
from django.shortcuts import redirect, render

from accounts.email_preferences import EMAIL_PREFERENCE_CATEGORIES
from accounts.forms import AccountSettingsForm, cached_ordered_countries
from accounts.models import ResourceDownload
from accounts.services import downloads_catalog
from accounts.services.newsletter_consent import activate_pending_verified_consent
from accounts.services.social_connections import (
    connectable_providers,
    list_social_connections,
)
from accounts.services.timezones import browser_timezone_name, get_timezone_label
from accounts.views.account_toggles import LOCAL_ACCOUNT_TOGGLE_FIELDS
from course_management.mail_payloads import normalized_user_email
from courses.models import CourseRegistration, Enrollment

SETTINGS_SAVED_TAG = "settings-saved"


@login_required
def account_settings(request):
    user = request.user
    if request.method == "GET":
        activate_pending_verified_consent(user)
    form = _account_settings_form(request, user)

    if request.method == "POST" and form.is_valid():
        name_changed = "certificate_name" in form.changed_data
        new_name = (form.cleaned_data.get("certificate_name") or "").strip()
        form.save()
        if name_changed and new_name:
            from community_base.coursework.certificate_reissue import (
                correct_profile_name_and_reissue,
            )
            from community_base.curriculum.models import Certificate as CBCertificate

            if CBCertificate.objects.filter(enrollment__user=user).exclude(url="").exists():
                reissue_result = correct_profile_name_and_reissue(
                    user=user,
                    new_name=new_name,
                    origin="self_service",
                )
                if reissue_result.failed_count > 0:
                    messages.warning(
                        request,
                        f"Your name was updated, {reissue_result.succeeded_count} certificate(s) "
                        f"reissued, and {reissue_result.failed_count} failed. Visit "
                        "/certificates/name-correction/ to retry.",
                        extra_tags=SETTINGS_SAVED_TAG,
                    )
                    return redirect("account_settings")
        # Tagged so the page reports it at the top, where the reload lands,
        # and not with the sign-in method outcomes further down.
        messages.success(
            request,
            "Your account settings are saved.",
            extra_tags=SETTINGS_SAVED_TAG,
        )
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
    enrollments, registrations, downloads = _settings_rows(user)
    preferred_timezone_label = get_timezone_label(user.preferred_timezone)
    browser_timezone_label = _browser_timezone_label(request, user)
    social_connections = list_social_connections(user)

    return {
        "form": form,
        "learner_profile": _learner_profile(user),
        "enrollments": enrollments,
        "course_registrations": registrations,
        "resource_downloads": downloads_catalog.download_entries(user, downloads),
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


def _settings_rows(user):
    """Fetch the three independent, private lists in one round trip.

    Keep the ownership checks in each branch. UNION ALL avoids both a
    cartesian product and accidental deduplication. Common sort columns
    retain the original database ordering and native download timestamps.
    """
    from types import SimpleNamespace

    from courses.registration_confirmation import management_token

    email = normalized_user_email(user)
    owned = Q(user=user)
    if email:
        owned |= Q(email_normalized=email)

    enrollments = (
        Enrollment.objects.filter(student=user)
        .order_by()
        .annotate(
            sort_date=Value(None, output_field=DateTimeField()),
        )
        .values_list(
            Value("enrollment"),
            "pk",
            "course__title",
            "sort_date",
            JSONObject(
                display_name="display_name",
                identifier="course__identifier",
                slug="course__course__slug",
            ),
        )
    )
    registrations = (
        CourseRegistration.objects.filter(owned)
        .order_by()
        .values_list(
            Value("registration"),
            "pk",
            Value(""),
            "created_at",
            JSONObject(
                email_normalized="email_normalized",
                email_confirmed="email_confirmed",
                title="campaign__title",
            ),
        )
    )
    downloads = (
        ResourceDownload.objects.filter(user=user)
        .order_by()
        .values_list(
            Value("download"),
            "pk",
            Value(""),
            "last_downloaded_at",
            JSONObject(download_slug="download_slug", download_count="download_count"),
        )
    )
    rows = enrollments.union(registrations, downloads, all=True).order_by(
        "course__title", "-sort_date", "-pk"
    )
    enrolled, registered, downloaded = [], [], []
    for kind, pk, title, created, data in rows:
        if kind == "enrollment":
            enrolled.append(
                {
                    "display_name": data["display_name"],
                    "course": {
                        "title": title,
                        "identifier": data["identifier"],
                        "course": {"slug": data["slug"]},
                    },
                }
            )
        elif kind == "registration":
            registration = SimpleNamespace(pk=pk, campaign={"title": data.pop("title")}, **data)
            if not registration.email_confirmed:
                registration.confirmation_management_token = management_token(registration)
            registered.append(registration)
        else:
            downloaded.append(SimpleNamespace(last_downloaded_at=created, **data))
    return enrolled, registered, downloaded


def _browser_timezone_label(request, user):
    if user.preferred_timezone:
        return ""

    browser_timezone = browser_timezone_name(request)
    if not browser_timezone:
        return ""
    return get_timezone_label(browser_timezone)
