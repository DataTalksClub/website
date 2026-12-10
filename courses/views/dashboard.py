from django.core.cache import cache
from django.shortcuts import render
from django.utils import timezone

from core.shared_public_cache import shared_public_value
from courses.views.dashboard_context import dashboard_context
from courses.views.url_utils import get_cohort_or_404

#: The dashboard aggregates learner rows (enrollments, submissions, scores)
#: whose writes never bump the page-cache generation.  A score write bumps the
#: cohort's leaderboard version (``invalidate_leaderboard_cache``), which is
#: part of the key, so the lifetime only bounds the rarer writes that bump
#: nothing (registrations, certificates).  A finished cohort barely changes;
#: a running one may lag by up to an hour (intake 2a615bbd: only 8 of about
#: 60 requests were warm under the old 10-minute lifetime).
DASHBOARD_FINISHED_TTL_SECONDS = 24 * 60 * 60
DASHBOARD_SHARED_TTL_SECONDS = 60 * 60


def dashboard_shared_ttl(course) -> int:
    return DASHBOARD_FINISHED_TTL_SECONDS if course.finished else DASHBOARD_SHARED_TTL_SECONDS


def dashboard_view(request, course_slug: str, cohort_identifier: str | int | None = None):
    course = get_cohort_or_404(course_slug, cohort_identifier)
    leaderboard_version = cache.get(f"leaderboard_cache_version:{course.pk}", 1)
    # Everything on the page depends on the cohort only, never the viewer.
    context = shared_public_value(
        "cohort-dashboard",
        lambda: dashboard_context(course),
        parts=(course.pk, leaderboard_version),
        # The lifecycle pill of a running cohort reads today's date; a
        # finished cohort's pill does not.
        bucket="" if course.finished else timezone.localdate().isoformat(),
        ttl=dashboard_shared_ttl(course),
    )
    response = render(
        request,
        "courses/dashboard.html",
        context,
    )
    return response
