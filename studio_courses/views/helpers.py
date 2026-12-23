from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Count
from django.shortcuts import get_object_or_404, redirect
from django.utils.http import url_has_allowed_host_and_scheme

from accounts.course_operator_scope import (
    allowed_course_ids_for_operator,
    can_operate_campaign,
    can_operate_cohort,
    is_global_course_operator,
)
from accounts.navigation import (
    can_access_course_studio,
    course_studio_required,
    global_course_studio_required,
)
from courses.models.cohort import Cohort

STUDIO_COURSES_PAGE_SIZE = 25


def login_as_enabled():
    """Whether the loginas impersonation routes are mounted (website/urls.py).

    Production mounts them only in break-glass mode, so Studio must not
    reverse ``loginas-user-login`` unless this is true.
    """
    return bool(settings.ADMIN_BREAK_GLASS)


def paginate_queryset(request, queryset, per_page=STUDIO_COURSES_PAGE_SIZE):
    paginator = Paginator(queryset, per_page)
    page_number = request.GET.get("page")
    return paginator.get_page(page_number)


def pagination_querystring(request):
    params = request.GET.copy()
    params.pop("page", None)
    encoded = params.urlencode()
    if encoded:
        querystring = f"&{encoded}"
        return querystring
    return ""


def redirect_after_action(request, default_view_name, **kwargs):
    next_url = request.POST.get("next")
    allowed_hosts = {request.get_host()}
    require_https = request.is_secure()
    if next_url and url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts=allowed_hosts,
        require_https=require_https,
    ):
        response = redirect(next_url)
        return response
    response = redirect(default_view_name, **kwargs)
    return response


def first_form_error(form):
    for errors in form.errors.values():
        if errors:
            return errors[0]
    return "Invalid form data"


def is_course_studio_operator(user):
    return can_access_course_studio(user)


def staff_required(function):
    """Require one of the roles or per-course scopes authorized for Studio course operations."""
    return course_studio_required(function)


def global_staff_required(function):
    """Require a global site_admin or course_operator role (not a per-course scope)."""
    return global_course_studio_required(function)


def get_authorized_cohort_or_404(request, course_slug, *, queryset=None):
    """Load a Cohort by slug and enforce per-course operator scope (403 on denial)."""
    base = queryset if queryset is not None else Cohort.objects.select_related("course")
    cohort = get_object_or_404(base, slug=course_slug)
    if not can_operate_cohort(request.user, cohort):
        raise PermissionDenied("You do not have operator access to this course.")
    return cohort


def require_campaign_scope(request, campaign):
    """Enforce per-course operator scope on a RegistrationCampaign (403 on denial)."""
    if not can_operate_campaign(request.user, campaign):
        raise PermissionDenied("You do not have operator access to this course.")


__all__ = (
    "STUDIO_COURSES_PAGE_SIZE",
    "allowed_course_ids_for_operator",
    "can_operate_campaign",
    "can_operate_cohort",
    "count_by",
    "first_form_error",
    "get_authorized_cohort_or_404",
    "global_staff_required",
    "is_course_studio_operator",
    "is_global_course_operator",
    "login_as_enabled",
    "paginate_queryset",
    "pagination_querystring",
    "redirect_after_action",
    "require_campaign_scope",
    "staff_required",
)


def count_by(queryset, field):
    count_annotation = Count("id")
    rows = queryset.values(field).annotate(count=count_annotation).order_by("-count", field)
    return list(rows)
