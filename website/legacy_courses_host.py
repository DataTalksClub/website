"""Inactive-by-default handling of the retired ``courses.`` hostname inside the application.

The proxy file rendered by ``scripts/render_courses_host_routing.py`` is the primary mechanism.
This is the same rule one layer in, so the apex catalogue stays the answer for ``/`` even if the
host reaches the site without the proxy rule: GET/HEAD on ``/`` of the ``CMP_BASE_URL`` host
leaves for the canonical ``/courses`` catalogue (query kept).  Off unless
``LEGACY_COURSES_HOST_ROUTING_ENABLED`` is true, and it touches only that one host and path.
"""

from urllib.parse import urlsplit

from django.conf import settings
from django.http import HttpResponsePermanentRedirect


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
