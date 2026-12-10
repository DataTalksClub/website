import logging
from typing import Any

from django.conf import settings
from django.core.cache import cache, caches
from django.shortcuts import render
from django.utils import timezone

from core.request_phases import note_shared_value, shared_read
from core.shared_public_cache import value_scope
from courses.views.dashboard_context import dashboard_context
from courses.views.url_utils import get_cohort_or_404

logger = logging.getLogger(__name__)

#: The dashboard aggregates learner rows (enrollments, submissions, scores).
#: A score write bumps the cohort's leaderboard version
#: (``invalidate_leaderboard_cache``), which is part of the key, so the
#: lifetime only bounds the rarer writes that bump nothing (registrations,
#: certificates, a homework renamed).  A finished cohort barely changes;
#: a running one may lag by up to an hour (intake 2a615bbd: only 8 of about
#: 60 requests were warm under the old 10-minute lifetime).
DASHBOARD_FINISHED_TTL_SECONDS = 24 * 60 * 60
DASHBOARD_SHARED_TTL_SECONDS = 60 * 60

#: Bump when the context's shape changes in a way the builder's source digest
#: does not capture.
DASHBOARD_CACHE_VERSION = 1

_MISSING = object()


def dashboard_shared_ttl(course) -> int:
    return DASHBOARD_FINISHED_TTL_SECONDS if course.finished else DASHBOARD_SHARED_TTL_SECONDS


def dashboard_cache_key(course, leaderboard_version: Any) -> str:
    """The cohort's dashboard key: leaderboard version and lifecycle bucket only.

    Unlike ``shared_public_value`` it deliberately leaves out the page-cache
    generation: in production the global and ``courses`` generations move
    every few minutes (docs syncs, project repo enrichment), so on 10 Dec no
    organic repeat 90 s apart hit (intake 2a615bbd).  The dashboard's numbers
    move with the leaderboard version; the TTL bounds everything else.
    """

    # The lifecycle pill of a running cohort reads today's date; a finished
    # cohort's pill does not.
    bucket = "" if course.finished else timezone.localdate().isoformat()
    return (
        f"cohort-dashboard:v{DASHBOARD_CACHE_VERSION}:{value_scope(dashboard_context)}"
        f":{course.pk}:{leaderboard_version}:{bucket}"
    )


def cohort_dashboard_context(course) -> dict[str, Any]:
    """The cohort's dashboard context, shared by every viewer; fails open."""

    if not getattr(settings, "ANONYMOUS_PAGE_CACHE_ENABLED", False):
        return dashboard_context(course)
    backend = caches["anonymous_pages"]
    try:
        leaderboard_version = cache.get(f"leaderboard_cache_version:{course.pk}", 1)
        key = dashboard_cache_key(course, leaderboard_version)
        with shared_read():
            found = backend.get(key, _MISSING)
    except Exception:  # An outage or a value that no longer unpickles: build it.
        logger.warning("cohort dashboard cache lookup failed", exc_info=True)
        return dashboard_context(course)
    if found is not _MISSING:
        note_shared_value(hit=True)
        return found  # type: ignore[no-any-return]
    note_shared_value(hit=False)
    context = dashboard_context(course)
    try:
        backend.set(key, context, dashboard_shared_ttl(course))
    except Exception:  # A cache backend outage must never fail a page.
        logger.warning("cohort dashboard cache store failed", exc_info=True)
    return context


def dashboard_view(request, course_slug: str, cohort_identifier: str | int | None = None):
    course = get_cohort_or_404(course_slug, cohort_identifier)
    # Everything on the page depends on the cohort only, never the viewer.
    context = cohort_dashboard_context(course)
    return render(request, "courses/dashboard.html", context)
