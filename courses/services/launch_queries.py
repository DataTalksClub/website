"""Bounded operator queries contain no recipient data or transport credentials."""

import uuid

from django.core.exceptions import ValidationError
from django.db.models import Model

from courses.models import (
    Announcement,
    AnnouncementAssignment,
    AnnouncementTemplate,
    AnnouncementTemplateVersion,
    Cohort,
    CohortAnnouncementPlan,
    CohortSharedModule,
    Course,
    Homework,
    Module,
    Project,
)
from courses.services.launch_announcements import serialize_announcement
from courses.services.launch_assignments import serialize_assignment
from courses.services.launch_batch import preview_batch
from courses.services.launch_templates import serialize_template
from courses.services.launch_timing import TIMING_MODELS, serialize_timing
from courses.services.launch_validation import LaunchError


def serialize_version(row):
    return {
        "id": str(row.pk),
        "template_id": str(row.template_id),
        "number": row.number,
        "channel": row.channel,
        "kind": row.kind,
        "subject": row.subject,
        "body": row.body,
        "offset_minutes": row.offset_minutes,
    }


def serialize_course(row):
    return {"id": str(row.pk), "title": row.title, "slug": row.slug}


def serialize_cohort(row):
    return {
        "id": str(row.pk),
        "course_id": str(row.course_id),
        "title": row.title,
        "identifier": row.identifier,
        "delivery_mode": row.delivery_mode,
        "curriculum_source": row.curriculum_source,
        "revision": row.timing_revision,
    }


RESOURCES = {
    "templates": (AnnouncementTemplate, serialize_template),
    "versions": (AnnouncementTemplateVersion, serialize_version),
    "announcements": (Announcement, serialize_announcement),
    "schedules": (Announcement, serialize_announcement),
    "courses": (Course, serialize_course),
    "cohorts": (Cohort, serialize_cohort),
    "assignments": (AnnouncementAssignment, serialize_assignment),
    "plans": (CohortAnnouncementPlan, serialize_assignment),
}

_COURSE_SCOPED_MODELS = (
    Course,
    Cohort,
    Announcement,
    AnnouncementAssignment,
    CohortAnnouncementPlan,
    Module,
    CohortSharedModule,
    Project,
    Homework,
)


def scope_launch_queryset(model, rows, allowed_course_ids):
    """Restrict a launch queryset to ``allowed_course_ids`` when scoped."""

    if allowed_course_ids is None:
        return rows
    if model is Course:
        return rows.filter(pk__in=allowed_course_ids)
    if model in {Cohort, AnnouncementAssignment}:
        return rows.filter(course_id__in=allowed_course_ids)
    if model in {Announcement, CohortAnnouncementPlan, Module, CohortSharedModule}:
        return rows.filter(cohort__course_id__in=allowed_course_ids)
    if model in {Project, Homework}:
        return rows.filter(course__course_id__in=allowed_course_ids)
    return rows


def _scope_denied() -> LaunchError:
    return LaunchError(
        "You do not have operator access to this course.",
        code="course_scope_denied",
        status=403,
    )


def _check_explicit_query_scope(model, query, allowed_course_ids) -> None:
    if allowed_course_ids is None:
        return
    raw_course_id = query.get("course_id")
    if raw_course_id:
        try:
            course_uuid = uuid.UUID(str(raw_course_id))
        except (TypeError, ValueError) as error:
            raise LaunchError("Check the resource identifier.") from error
        if course_uuid not in allowed_course_ids:
            raise _scope_denied()
    raw_cohort_id = query.get("cohort_id")
    if raw_cohort_id:
        try:
            cohort_course_id = (
                Cohort.objects.filter(pk=raw_cohort_id).values_list("course_id", flat=True).first()
            )
        except (TypeError, ValueError, ValidationError) as error:
            raise LaunchError("Check the resource identifier.") from error
        if cohort_course_id is not None and cohort_course_id not in allowed_course_ids:
            raise _scope_denied()
    raw_id = query.get("id")
    if raw_id and model in _COURSE_SCOPED_MODELS:
        try:
            exists_unfiltered = model.objects.filter(pk=raw_id).exists()
        except (TypeError, ValueError, ValidationError) as error:
            raise LaunchError("Check the resource identifier.") from error
        if exists_unfiltered:
            exists_scoped = scope_launch_queryset(
                model, model.objects.filter(pk=raw_id), allowed_course_ids
            ).exists()
            if not exists_scoped:
                raise _scope_denied()


def resource_selection(query):
    model: type[Model]
    resource = query.get("resource", "announcements")
    if resource == "timings":
        kind = query.get("target_kind", "cohort")
        if kind not in TIMING_MODELS:
            raise LaunchError("Unknown timing owner.")
        model = TIMING_MODELS[kind]

        def serializer(row):
            return serialize_timing(kind, row)
    elif resource in RESOURCES:
        model, serializer = RESOURCES[resource]
    else:
        raise LaunchError("Unknown launch resource.")
    return model, serializer


def filtered_rows(model, query, *, allowed_course_ids=None):
    _check_explicit_query_scope(model, query, allowed_course_ids)
    try:
        rows = scope_launch_queryset(model, model.objects.order_by("pk"), allowed_course_ids)
        if query.get("id"):
            rows = rows.filter(pk=query["id"])
        if query.get("course_id") and model is AnnouncementAssignment:
            rows = rows.filter(course_id=query["course_id"])
        if query.get("cohort_id") and model is Announcement:
            rows = rows.filter(cohort_id=query["cohort_id"])
    except (ValueError, ValidationError) as error:
        raise LaunchError("Check the resource identifier.") from error
    if model is Announcement:
        rows = rows.select_related("cohort").prefetch_related("deliveries__email_delivery")
    return rows


def read_launch(query, *, context=None, allowed_course_ids=None):
    del context
    if query.get("resource") == "batch_preview":
        _check_explicit_query_scope(Cohort, query, allowed_course_ids)
        return preview_batch(query)
    model, serializer = resource_selection(query)
    rows = filtered_rows(model, query, allowed_course_ids=allowed_course_ids)
    try:
        page = max(1, int(query.get("page", 1)))
    except (TypeError, ValueError) as error:
        raise LaunchError("Page must be an integer.") from error
    try:
        page_rows = list(rows[(page - 1) * 50 : page * 50])
        if model is Announcement:
            from courses.services.launch_status import annotate_audiences

            annotate_audiences(page_rows)
        items = [serializer(row) for row in page_rows]
    except (ValueError, ValidationError) as error:
        raise LaunchError("Check the resource identifier.") from error
    return {
        "items": items,
        "page": page,
        "page_size": 50,
        "total_count": rows.count(),
    }
