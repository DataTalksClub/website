from django.shortcuts import render
from django.utils import timezone

from core.shared_public_cache import shared_public_value
from courses.views.dashboard_context import dashboard_context
from courses.views.url_utils import get_cohort_or_404

#: The dashboard aggregates learner rows (enrollments, submissions, scores)
#: whose writes never bump the page-cache generation, so this lifetime is how
#: stale its numbers may get.  A cold build spent 15-17 statements and up to
#: 747 ms on 9 Dec 2026 (intake 633ca85c).
DASHBOARD_SHARED_TTL_SECONDS = 600


def dashboard_view(request, course_slug: str, cohort_identifier: str | int | None = None):
    course = get_cohort_or_404(course_slug, cohort_identifier)
    # Everything on the page depends on the cohort only, never the viewer.
    context = shared_public_value(
        "cohort-dashboard",
        lambda: dashboard_context(course),
        parts=(course.pk,),
        # The lifecycle pill reads today's date.
        bucket=timezone.localdate().isoformat(),
        ttl=DASHBOARD_SHARED_TTL_SECONDS,
    )
    response = render(
        request,
        "courses/dashboard.html",
        context,
    )
    return response
