"""Staff read and update services for a course family's catalogue fields.

The ``/courses`` catalogue card shows a family's one-line ``outcome`` under its
title and a facts line built from the curated ``catalog_*`` fields; the family
landing page reads ``description`` and the same facts.  These are database-owned
course facts, so staff change them here -- through the management API and the
``dtc courses`` CLI -- rather than in code.

An update is partial: only the fields in the payload change, each is validated
with the model's own field validators, and nothing is written when any field is
refused.
"""

from __future__ import annotations

from typing import Any

from django.core.exceptions import ValidationError

from courses.models.cohort import Course

#: API field -> ``Course`` field.  ``outcome`` is the line the catalogue card shows.
FIELD_MAP: dict[str, str] = {
    "outcome": "outcome",
    "description": "description",
    "topic": "catalog_topic",
    "level": "catalog_level",
    "duration_weeks": "catalog_duration_weeks",
    "duration_from_cohort_dates": "catalog_duration_from_cohort_dates",
    "hours_per_week": "catalog_hours_per_week",
    "tools": "catalog_tools",
    "project": "catalog_project",
    "fits": "catalog_fits",
}
WRITABLE_FIELDS: tuple[str, ...] = tuple(FIELD_MAP)

_TEXT_FIELDS = frozenset({"outcome", "description", "topic", "level", "hours_per_week", "project"})
_LIST_FIELDS = frozenset({"tools", "fits"})
BOOL_FIELDS = frozenset({"duration_from_cohort_dates"})


class CourseCatalogError(Exception):
    """Domain error mapped to HTTP status codes by management_api."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


def _course(slug: str) -> Course:
    course = Course.objects.filter(slug=slug).first()
    if course is None:
        raise CourseCatalogError(404, "unknown_course", "Course family was not found.")
    return course


def serialize_catalog(course: Course) -> dict[str, Any]:
    return {
        "course": course.slug,
        "title": course.title,
        "visible": bool(course.visible),
        **{field: getattr(course, model_field) for field, model_field in FIELD_MAP.items()},
    }


def list_course_catalog(payload: dict[str, Any], *, context=None) -> dict[str, Any]:
    del payload, context
    return {"courses": [serialize_catalog(course) for course in Course.objects.order_by("slug")]}


def read_course_catalog(
    payload: dict[str, Any], *, course_slug: str, context=None
) -> dict[str, Any]:
    del payload, context
    return serialize_catalog(_course(course_slug))


def _clean_value(field: str, value: Any) -> Any:
    if field in _TEXT_FIELDS:
        if not isinstance(value, str):
            raise CourseCatalogError(400, "invalid_field", f"{field} must be a string.")
        return value.strip()
    if field in _LIST_FIELDS:
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise CourseCatalogError(400, "invalid_field", f"{field} must be a list of strings.")
        return [item.strip() for item in value]
    if field in BOOL_FIELDS:
        return _clean_bool(field, value)
    # duration_weeks
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise CourseCatalogError(
            400, "invalid_field", "duration_weeks must be a positive integer or null."
        )
    return value


def _clean_bool(field: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise CourseCatalogError(400, "invalid_field", f"{field} must be true or false.")
    return value


def update_course_catalog(
    payload: dict[str, Any], *, course_slug: str, context=None
) -> dict[str, Any]:
    del context
    unknown = sorted(set(payload) - set(WRITABLE_FIELDS))
    if unknown:
        raise CourseCatalogError(400, "unknown_field", f"Unknown fields: {unknown}.")
    if not payload:
        raise CourseCatalogError(400, "empty_update", "Name at least one field to change.")
    course = _course(course_slug)
    changed: list[str] = []
    for field, value in payload.items():
        model_field = FIELD_MAP[field]
        cleaned = _clean_value(field, value)
        if getattr(course, model_field) != cleaned:
            setattr(course, model_field, cleaned)
            changed.append(model_field)
    if changed:
        excluded = [f.name for f in Course._meta.concrete_fields if f.name not in changed]
        try:
            course.clean_fields(exclude=excluded)
        except ValidationError as exc:
            raise CourseCatalogError(400, "validation_error", "; ".join(exc.messages)) from exc
        course.save()
    result = serialize_catalog(course)
    result["changed"] = sorted(field for field, mf in FIELD_MAP.items() if mf in changed)
    return result


# -- One cohort's project: its instructions link and summary ------------------
#
# A project page links "Instructions" to ``Project.instructions_url`` and falls back
# to the cohort's repository folder when it is empty; ``description`` is the
# Markdown summary of what learners build.  The curriculum import never sets
# ``instructions_url``, so staff set it here.

PROJECT_WRITABLE_FIELDS: tuple[str, ...] = ("instructions_url", "description")


def _project(course_slug: str, cohort_ref: str, project_slug: str):
    from courses.models.cohort import Cohort
    from courses.models.project import Project

    course = _course(course_slug)
    cohorts = Cohort.objects.filter(course=course)
    cohort = (
        cohorts.filter(identifier=cohort_ref).first() or cohorts.filter(slug=cohort_ref).first()
    )
    if cohort is None and cohort_ref.isdigit():
        by_year = list(cohorts.filter(year=int(cohort_ref))[:2])
        if len(by_year) > 1:
            raise CourseCatalogError(
                409, "ambiguous_cohort", "Several cohorts share that year; use the cohort slug."
            )
        cohort = by_year[0] if by_year else None
    if cohort is None:
        raise CourseCatalogError(404, "unknown_cohort", "Cohort was not found.")
    project = Project.objects.filter(course=cohort, slug=project_slug).first()
    if project is None:
        raise CourseCatalogError(404, "unknown_project", "Project was not found.")
    return cohort, project


def _serialize_project(cohort, project) -> dict[str, Any]:
    return {
        "course": cohort.course.slug,
        "cohort": cohort.slug,
        "project": project.slug,
        "title": project.title,
        "instructions_url": project.instructions_url or "",
        "description": project.description,
    }


def read_cohort_project(
    payload: dict[str, Any], *, course_slug: str, cohort: str, project: str, context=None
) -> dict[str, Any]:
    del payload, context
    return _serialize_project(*_project(course_slug, cohort, project))


def update_cohort_project(
    payload: dict[str, Any], *, course_slug: str, cohort: str, project: str, context=None
) -> dict[str, Any]:
    del context
    unknown = sorted(set(payload) - set(PROJECT_WRITABLE_FIELDS))
    if unknown:
        raise CourseCatalogError(400, "unknown_field", f"Unknown fields: {unknown}.")
    if not payload:
        raise CourseCatalogError(400, "empty_update", "Name at least one field to change.")
    cohort_row, row = _project(course_slug, cohort, project)
    changed: list[str] = []
    for field, value in payload.items():
        if not isinstance(value, str):
            raise CourseCatalogError(400, "invalid_field", f"{field} must be a string.")
        cleaned: str | None = value.strip()
        if field == "instructions_url" and not cleaned:
            cleaned = None
        if getattr(row, field) != cleaned:
            setattr(row, field, cleaned)
            changed.append(field)
    if changed:
        excluded = [f.name for f in type(row)._meta.concrete_fields if f.name not in changed]
        try:
            row.clean_fields(exclude=excluded)
        except ValidationError as exc:
            raise CourseCatalogError(400, "validation_error", "; ".join(exc.messages)) from exc
        row.save(update_fields=changed)
    result = _serialize_project(cohort_row, row)
    result["changed"] = sorted(changed)
    return result
