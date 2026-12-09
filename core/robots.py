"""Cohort pages stay ``noindex`` whatever their cache class (intake 2e866577).

The SEO plan indexes a course family page (``/courses/<course>``) and its
shared modules and lessons; every cohort page (``/courses/<course>/<cohort>``
and everything under it) stays ``noindex, follow`` so its links still pass
to the family and curriculum pages.

Robots and caching are separate decisions.  ``website.cutover`` lifts the
site-wide ``noindex`` header from anonymous responses of shareable cache
classes; a cohort page may be edge-cached (``course_view`` is
``PUBLIC_CATALOG_DETAIL``) and must still keep it.  So the rule here is
explicit and independent of ``core.cache_policy``:

- every ``cohort_*`` route (homework, project, leaderboard, dashboard,
  projects gallery, stats, eval, results, ...) is a cohort page by name;
- the ambiguous two-segment ``cohort`` route also serves shared modules, so
  only the view knows: ``mark_cohort_page`` marks the request (for the
  template's robots meta) and the response (for the header).  The anonymous
  page cache keeps the response mark, so a cache hit stays ``noindex`` too.
"""

from __future__ import annotations

from typing import Any

COHORT_ROBOTS_VALUE = "noindex, follow"
#: Request and response attribute: this page must keep ``noindex``.
KEEP_NOINDEX_ATTR = "dtc_keep_noindex"


def is_cohort_route(match: Any) -> bool:
    """A route that only ever renders a cohort page (``cohort_*`` names)."""

    if match is None or bool(getattr(match, "namespace", None)):
        return False
    return str(getattr(match, "url_name", "") or "").startswith("cohort_")


def mark_cohort_page(request: Any, response: Any = None) -> None:
    setattr(request, KEEP_NOINDEX_ATTR, True)
    if response is not None:
        setattr(response, KEEP_NOINDEX_ATTR, True)


def request_is_cohort_page(request: Any) -> bool:
    return bool(getattr(request, KEEP_NOINDEX_ATTR, False)) or is_cohort_route(
        getattr(request, "resolver_match", None)
    )


def keeps_noindex(request: Any, response: Any, match: Any = None) -> bool:
    """Whether this response must keep its ``noindex`` on an indexable host."""

    if getattr(response, KEEP_NOINDEX_ATTR, False) or getattr(request, KEEP_NOINDEX_ATTR, False):
        return True
    return is_cohort_route(match or getattr(request, "resolver_match", None))
