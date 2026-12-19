"""Public course facts for the standalone MCP service."""

import re
from collections.abc import Callable
from typing import Any

from django.db.models import F, Prefetch, QuerySet
from django.http import Http404, HttpRequest, JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_safe

from content.faq_data import faq_answer_text, faq_course_for_family_slug
from courses.course_state import cohort_last_deadlines, family_course_state, live_cohort_is_upcoming
from courses.models import Cohort, Course, SharedLesson, SharedModule
from courses.models.cohort import DeliveryMode
from courses.registration_wall import offer_requires_approval
from courses.services.registration_campaigns import family_registration
from courses.services.registration_flow import notify_only_sign_up
from courses.views.course_page_context import faq_question_without_section_label, section_title

_ENROLLMENT_QUESTION = re.compile(
    r"\b(?:apply|application|register\w*|enrol\w*|sign[ -]?up|join|admission|"
    r"requirement\w*|prerequisite\w*|eligib\w*|cost|free|fee|late|start\w*)\b",
    re.IGNORECASE,
)


def _course_record(course: Course) -> dict[str, Any]:
    return {
        "slug": course.slug,
        "title": course.title,
        "description": course.description,
        "course_path": reverse("course_family", args=[course.slug]),
    }


def _cohort_record(cohort: Cohort) -> dict[str, Any]:
    return {
        "identifier": cohort.identifier,
        "title": cohort.title,
        "start_date": cohort.start_date,
        "end_date": cohort.end_date,
        "delivery_mode": cohort.delivery_mode,
        "course_path": _course_record(cohort.course)["course_path"],
        "cohort_path": cohort.canonical_url_path,
    }


def _list_courses(_request: HttpRequest) -> dict[str, Any]:
    return {"courses": [_course_record(course) for course in _public_courses().order_by("title")]}


def _public_courses() -> QuerySet[Course]:
    return Course.objects.filter(visible=True, cohorts__visible=True).distinct()


def _find_course(request: HttpRequest) -> Course:
    course = _public_courses().filter(slug=request.GET.get("course", "")).first()
    if course is None:
        raise Http404
    return course


def _public_cohorts() -> QuerySet[Cohort]:
    return Cohort.objects.filter(visible=True, course__visible=True).select_related("course")


def _registration(course: Course) -> dict[str, Any]:
    offer = family_registration(course)
    campaign = offer.campaign
    notify_only = notify_only_sign_up(campaign)
    return {
        "registration_path": reverse("registration_campaign", args=[campaign.slug])
        if campaign
        else None,
        "cohort": offer.cohort.identifier if offer.cohort else None,
        "requires_approval": (
            not notify_only
            and offer_requires_approval(campaign, offer.cohort or campaign.current_course)
            if campaign
            else None
        ),
        "notify_only": notify_only,
        "prerequisites": course.prerequisites,
    }


def _module_record(
    course: Course, module: SharedModule, *, include_lessons: bool
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "number": module.number,
        "title": module.display_title,
        "summary": module.summary or module.overview_intro_markdown[:1000],
        "module_path": reverse("shared_module", args=[course.slug, module.slug]),
    }
    if include_lessons:
        result["lessons"] = [
            {"title": lesson.title, "summary": lesson.summary} for lesson in module.lessons.all()
        ]
    return result


def _course_details(request: HttpRequest) -> dict[str, Any]:
    course = _find_course(request)
    cohorts = list(
        _public_cohorts()
        .filter(course=course)
        .order_by(F("start_date").desc(nulls_last=True), "-year", "-id")
    )
    today = timezone.localdate()
    state = family_course_state(
        cohorts, today, last_deadlines=cohort_last_deadlines(c.pk for c in cohorts)
    )
    next_cohort = min(
        (c for c in cohorts if live_cohort_is_upcoming(c, today)),
        key=lambda c: (c.start_date, c.pk),
        default=None,
    )
    modules = SharedModule.objects.filter(
        curriculum__course=course, published=True, retired_at__isnull=True
    )
    module_number = request.GET.get("module", "")
    if module_number:
        modules = modules.prefetch_related(
            Prefetch(
                "lessons",
                queryset=SharedLesson.objects.filter(published=True, retired_at__isnull=True),
            )
        )
    syllabus = [
        _module_record(course, module, include_lessons=bool(module_number))
        for module in modules
        if not module_number or str(module.number) == module_number
    ]
    return {
        **_course_record(course),
        "status": state.state,
        "next_cohort": _cohort_record(next_cohort) if next_cohort else None,
        "cohorts": [_cohort_record(cohort) for cohort in cohorts[:8]],
        "registration": _registration(course),
        "syllabus": syllabus,
    }


def _upcoming_cohorts(_request: HttpRequest) -> dict[str, Any]:
    cohorts = _public_cohorts().filter(
        start_date__gt=timezone.localdate(), delivery_mode=DeliveryMode.LIVE, finished=False
    )
    return {"cohorts": [_cohort_record(cohort) for cohort in cohorts.order_by("start_date", "id")]}


def _enrollment_faq(request: HttpRequest) -> dict[str, Any]:
    course = _find_course(request)
    source = faq_course_for_family_slug(course.slug)
    questions = []
    if source:
        for section in source["sections"]:
            for question in section["questions"]:
                title = faq_question_without_section_label(
                    question["question"], section_title(section)
                )
                if _ENROLLMENT_QUESTION.search(title):
                    questions.append(
                        {"question": title, "answer": faq_answer_text(question)[:2000]}
                    )
    return {
        **_course_record(course),
        "registration": _registration(course),
        "faq_path": source["public_path"] if source else None,
        "questions": questions[:12],
    }


_CATALOG_READS: dict[str, Callable[[HttpRequest], dict[str, Any]]] = {
    "list": _list_courses,
    "details": _course_details,
    "schedule": _upcoming_cohorts,
    "enrollment-faq": _enrollment_faq,
}


@require_safe
def mcp_catalog(request: HttpRequest, resource: str) -> JsonResponse:
    read = _CATALOG_READS.get(resource)
    if read is None:
        return JsonResponse({"error": "resource_not_found"}, status=404)
    try:
        return JsonResponse(read(request))
    except Http404:
        return JsonResponse({"error": "course_not_found"}, status=404)
