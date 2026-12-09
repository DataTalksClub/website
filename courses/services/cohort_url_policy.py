"""Which course families keep their cohort in the URL path only.

The cohort-param pilot (owner-approved for ML Zoomcamp): for a family listed
in ``settings.COHORT_PATH_ONLY_COURSES`` a cohort lives only in the URL path
(``/courses/<family>/<cohort>/...``), never in a ``?cohort=`` query, and the
cohort-free paths (``/courses/<family>/<module>[/<lesson>]``) always mean the
current edition.  The reader's delivery context on those cohort-free pages
comes from their enrollment or session instead of the query
(:mod:`courses.services.course_context`).

A *closed* cohort (``Cohort.finished``) of such a family is a legacy
workspace: its homework and project pages drop the current-edition lesson rail
and use the classic one-page form.  Every other family is unchanged.
"""

from __future__ import annotations

from django.conf import settings


def _family_slug(course_or_cohort) -> str:
    """The family slug of a ``Course``, a ``Cohort`` or a plain slug."""

    if course_or_cohort is None:
        return ""
    if isinstance(course_or_cohort, str):
        return course_or_cohort
    # A Cohort's family is its ``course``; a Course is its own family.
    family = getattr(course_or_cohort, "course", None)
    if family is not None and hasattr(family, "slug"):
        return family.slug
    return getattr(course_or_cohort, "slug", "") or ""


def cohort_path_only(course_or_cohort) -> bool:
    """Whether this family keeps its cohort in the path, never in a query."""

    slug = _family_slug(course_or_cohort)
    return bool(slug) and slug in getattr(settings, "COHORT_PATH_ONLY_COURSES", frozenset())


def legacy_workspace(cohort) -> bool:
    """Whether a cohort's pages are a legacy workspace (a closed pilot cohort)."""

    return bool(cohort is not None and getattr(cohort, "finished", False)) and cohort_path_only(
        cohort
    )


__all__ = ("cohort_path_only", "legacy_workspace")
