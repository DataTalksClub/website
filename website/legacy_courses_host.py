"""Inactive-by-default handling of the retired ``courses.`` hostname inside the application.

The proxy file rendered by ``scripts/render_courses_host_routing.py`` is the primary mechanism.
This is the same rule one layer in, so the apex catalogue stays the answer for ``/`` even if the
host reaches the site without the proxy rule: GET/HEAD on ``/`` of the ``CMP_BASE_URL`` host
leaves for the canonical ``/courses`` catalogue (query kept).  Off unless
``LEGACY_COURSES_HOST_ROUTING_ENABLED`` is true, and it touches only that one host and path.
"""

import re
from copy import copy
from urllib.parse import urlsplit

from django.conf import settings
from django.http import Http404, HttpRequest, HttpResponse, HttpResponsePermanentRedirect
from django.urls import Resolver404, resolve, reverse
from django.views.decorators.csrf import csrf_exempt

from courses.certificate_pages import enrollment_for_address
from courses.models import RegistrationCampaign
from courses.services.courses_host_routing import REGISTRATION_RECOVERY_ACTIONS
from courses.views.course_aliases import legacy_cmp_redirect, legacy_course_redirect

_CERTIFICATE_PATH = re.compile(r"/certificates/([a-z0-9_-]+)/([0-9]{4})/([a-zA-Z0-9_-]+)(\.pdf|/)?")


@csrf_exempt
def retired_courses_destination(request: HttpRequest, old_path: str) -> HttpResponse:
    """Resolve data-dependent redirects on the apex using the existing course aliases."""
    path = "/" + old_path.removeprefix("courses/")
    query = request.META.get("QUERY_STRING", "")

    def redirect(path: str) -> HttpResponsePermanentRedirect:
        return HttpResponsePermanentRedirect(f"{path}?{query}" if query else path)

    if path.startswith("/certificates/"):
        if certificate := _CERTIFICATE_PATH.fullmatch(path):
            address = (certificate[1], int(certificate[2]), certificate[3])
            if enrollment_for_address(*address):
                return redirect(reverse("course_certificate_page", args=address))
        return HttpResponsePermanentRedirect("/courses")

    if path == "/api/health/live":
        return redirect("/health/live")

    registration_action = path.removeprefix("/register/").rstrip("/")
    if path.startswith("/register/") and registration_action in REGISTRATION_RECOVERY_ACTIONS:
        if request.method == "POST":
            response = redirect(f"/courses/register/{registration_action}/")
            response.status_code = 308
            return response
        return HttpResponsePermanentRedirect("/courses")

    for candidate in dict.fromkeys((path, path.rstrip("/") + "/", path.rstrip("/"))):
        try:
            match = resolve(candidate)
        except Resolver404:
            continue
        if path.startswith("/api/") and match.route.startswith("api/"):
            return redirect(candidate)
        if match.func not in {legacy_cmp_redirect, legacy_course_redirect}:
            continue
        if campaign := match.kwargs.get("campaign_slug"):
            if not RegistrationCampaign.objects.filter(slug=campaign, is_active=True).exists():
                break
        alias_request = copy(request)
        alias_request.path_info = candidate
        alias_request.resolver_match = match
        try:
            if match.func is legacy_cmp_redirect:
                return legacy_cmp_redirect(alias_request, require_destination=True, **match.kwargs)
            return match.func(alias_request, **match.kwargs)
        except Http404:
            break
    return HttpResponsePermanentRedirect("/courses")


class LegacyCoursesHostMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if (
            getattr(settings, "LEGACY_COURSES_HOST_ROUTING_ENABLED", False)
            and request.path == "/"
            and request.method in {"GET", "HEAD"}
        ):
            legacy_host = urlsplit(getattr(settings, "CMP_BASE_URL", "")).netloc.lower()
            if legacy_host and request.get_host().lower() == legacy_host:
                target = settings.ACCOUNT_CANONICAL_ORIGIN.rstrip("/") + "/courses"
                query = request.META.get("QUERY_STRING", "")
                return HttpResponsePermanentRedirect(f"{target}?{query}" if query else target)
        return self.get_response(request)
