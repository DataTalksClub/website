"""Views for the shared current curriculum pages.

``/courses/<family>/<module>`` and ``/courses/<family>/<module>/<lesson>`` are
canonical, cohort-free paths: one current curriculum, one page per module and
lesson, shared by every delivery.  The delivery panel (cohort, homework links,
archive notice) is selected by :mod:`courses.services.course_context` and never
changes the page body or the canonical path.
"""

from __future__ import annotations

from urllib.parse import urlencode

from django.http import Http404, HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from core.shared_public_cache import shared_public_value
from courses.models import (
    Cohort,
    CohortSharedModule,
    Course,
    DeliveryMode,
    SharedLesson,
    SharedModule,
)
from courses.services.attempt_flow import LearnerAttempts, attempt_rows
from courses.services.cohort_url_policy import cohort_path_only
from courses.services.course_context import (
    COHORT_QUERY_KEY,
    MAX_QUERY_VALUE_CHARS,
    context_query,
    delivery_choices,
    remember_cohort,
    remember_cohort_identifier,
    resolve_delivery_context,
)
from courses.services.course_rail import (
    NAVIGATION_LESSON_DEFERRED_FIELDS,
    RAIL_MODULE_DEFERRED_FIELDS,
    course_rail,
    lessons_of,
    rail_placement,
)
from courses.services.lesson_page_meta import (
    lesson_body_html,
    lesson_description,
    lesson_document_title,
)
from courses.services.module_homework import embedded_homework_enabled, module_homework_path
from courses.services.module_syllabus import module_syllabus
from courses.services.registration_campaigns import family_registration
from courses.templatetags.attempt_rail import ATTEMPT_STATUS_PILLS, cohort_attempts_for_request
from courses.views.homework_states import learner_homework_state


def _course_or_404(course_slug: str) -> Course:
    course = shared_public_value(
        "visible-course",
        lambda: Course.objects.filter(visible=True, slug=course_slug).first(),
        parts=(course_slug,),
    )
    if course is None:
        raise Http404(f"No visible course named {course_slug!r}.")
    return course


def _cohort_placements(cohort_id: int) -> list[CohortSharedModule]:
    """A shared cohort's module placements: public, so read from the shared cache."""

    return shared_public_value(
        "cohort-placements",
        lambda: list(
            CohortSharedModule.objects.filter(cohort_id=cohort_id)
            .select_related(
                "shared_module",
                "terminal_homework",
            )
            .order_by("position", "id")
        ),
        parts=(cohort_id,),
    )


def _published_module(course: Course, module_slug: str) -> SharedModule | None:
    course_id = course.pk
    return shared_public_value(
        "published-module",
        lambda: (
            SharedModule.objects.filter(
                curriculum__course_id=course_id,
                slug=module_slug,
                published=True,
            )
            .select_related("curriculum", "curriculum__course")
            .first()
        ),
        parts=(course_id, module_slug),
    )


def _lesson_bundle(
    course_slug: str, module_slug: str, lesson_slug: str
) -> tuple[SharedLesson, list[SharedLesson]] | None:
    """The published lesson (with module, curriculum, course) and its siblings.

    The same for every reader, so it is read from the shared cache; ``None``
    when no visible published lesson matches (a 404).
    """

    def build() -> tuple[SharedLesson, list[SharedLesson]] | None:
        lesson = (
            SharedLesson.objects.filter(
                module__curriculum__course__slug=course_slug,
                module__curriculum__course__visible=True,
                module__slug=module_slug,
                published=True,
                slug=lesson_slug,
            )
            .select_related("module", "module__curriculum", "module__curriculum__course")
            # The lesson page draws its module's title and slug only; the module's
            # README overview belongs to the module page.
            .defer(*(f"module__{name}" for name in RAIL_MODULE_DEFERRED_FIELDS))
            .first()
        )
        if lesson is None:
            return None
        # Siblings feed the rail rows and the previous/next links (title and
        # slug): never transfer every lesson body of the module for them.
        siblings = list(
            SharedLesson.objects.filter(module_id=lesson.module_id, published=True)
            .defer(*NAVIGATION_LESSON_DEFERRED_FIELDS)
            .order_by("position", "id")
        )
        return lesson, siblings

    return shared_public_value(
        "lesson-bundle", build, parts=(course_slug, module_slug, lesson_slug)
    )


def _homework_question_count(homework) -> int:
    homework_id = homework.pk
    return shared_public_value(
        "homework-question-count",
        lambda: homework.question_set.count(),
        parts=(homework_id,),
    )


def _apply_context(request: HttpRequest, course: Course, explicit_identifier=None):
    """Resolve the delivery context and mark privacy when it varies."""

    context = resolve_delivery_context(request, course, explicit_identifier)
    if context.source == "explicit" and context.cohort is not None:
        remember_cohort(request, course, context.cohort)
    if context.varies_response:
        request.private_response_required = True
    return context


def _cohort_query_redirect(request: HttpRequest, course: Course) -> HttpResponse | None:
    """Move a path-only family's ``?cohort=X`` into the session and drop it.

    A cohort lives only in the URL path for such a family: the old query
    links (bookmarks, emails, search results) still land on the right
    delivery -- the value is remembered when it names a cohort of the family
    -- and then 302 to the clean, canonical path (302 while the pilot runs).
    """

    if COHORT_QUERY_KEY not in request.GET or not cohort_path_only(course):
        return None
    values = request.GET.getlist(COHORT_QUERY_KEY)
    if len(values) == 1 and len(values[0]) <= MAX_QUERY_VALUE_CHARS:
        cohort = Cohort.objects.filter(course=course, identifier=values[0]).first()
        if cohort is not None:
            remember_cohort(request, course, cohort)
    remaining = [(key, value) for key, value in request.GET.lists() if key != COHORT_QUERY_KEY]
    query = urlencode([(key, value) for key, items in remaining for value in items])
    request.private_response_required = True
    return HttpResponseRedirect(f"{request.path}?{query}" if query else request.path)


def _viewing_as_choices(request: HttpRequest, course: Course, context) -> list[Cohort]:
    """A path-only family's own deliveries a multi-enrolled reader may switch between."""

    if not (context.has_multiple_enrollments and cohort_path_only(course)):
        return []
    if not getattr(request.user, "is_authenticated", False):
        return []
    return list(
        Cohort.objects.filter(course=course, visible=True, enrollment__student=request.user)
        .distinct()
        .order_by("-year", "-identifier")
    )


def _delivery_panel(request: HttpRequest, course: Course, context) -> dict[str, object]:
    placements: list[CohortSharedModule] = []
    archive_cohort = None
    cohort = context.cohort
    if cohort is not None:
        if cohort.curriculum_source == "github_archive":
            archive_cohort = cohort
        elif cohort.curriculum_format == "shared":
            placements = _cohort_placements(cohort.pk)
    return {
        "delivery_cohort": cohort,
        "delivery_source": context.source,
        "delivery_enrollment": context.enrollment,
        "delivery_choices": (delivery_choices(course, request) if context.needs_chooser else []),
        "delivery_multiple_enrollments": context.has_multiple_enrollments,
        "delivery_placements": placements,
        "archive_cohort": archive_cohort,
        "self_paced": (cohort is not None and cohort.delivery_mode == DeliveryMode.SELF_PACED),
        "context_q": context_query(context.cohort, course),
        "viewing_as_choices": _viewing_as_choices(request, course, context),
    }


def _registration_action(user, course: Course) -> dict[str, str] | None:
    """The module page's secondary action for a visitor who is not signed in.

    Lessons are open to everyone, so the primary action always opens lesson
    1; the family's open registration (homework, projects, the certificate)
    sits beside it as the secondary action.  It used to be the primary one,
    labelled "Register to start lesson 1", which sent a reader who only
    wanted to read lesson 1 into a registration form.
    """

    if getattr(user, "is_authenticated", False):
        return None
    registration = family_registration(course)
    if not registration:
        return None
    return {
        "label": "Register for the course",
        "aria": "Register for the course: homework, projects and the certificate",
        "url": reverse("registration_campaign", args=[registration.campaign.slug]),
    }


def _module_action(
    *,
    user,
    syllabus_lessons,
    next_module,
    next_module_url: str,
    homework,
    homework_url: str,
):
    """The module page's one primary action, from the reader's own progress.

    Start lesson 1, continue with the first unread lesson, then go on to the
    next module.  A visitor who is not signed in starts lesson 1 (the
    lessons need no account); registration is the secondary action.
    """

    if not syllabus_lessons:
        return None
    first = syllabus_lessons[0]

    def lesson_action(label, row):
        return {
            "label": label,
            "url": row.url,
            "note": row.lesson.title,
            "aria": f"{label}: {row.lesson.title}",
        }

    if not getattr(user, "is_authenticated", False):
        return lesson_action("Start lesson 1", first)
    unread = next((row for row in syllabus_lessons if not row.is_read), None)
    if unread is first:
        return lesson_action("Start lesson 1", first)
    if unread is not None:
        return lesson_action(f"Continue with lesson {unread.number}", unread)
    if next_module is not None:
        label = f"Continue to module {next_module.number}"
        return {
            "label": label,
            "url": next_module_url,
            "note": next_module.module.display_title,
            "aria": f"{label}: {next_module.module.display_title}",
        }
    if homework is not None and homework_url:
        return {
            "label": "Open the homework",
            "url": homework_url,
            "note": homework.title,
            "aria": f"Open {homework.title}",
        }
    return None


def _append_context(path: str, context_q: str) -> str:
    return f"{path}{context_q}" if context_q else path


def _resolve_rail_placement(course: Course, module: SharedModule, panel: dict[str, object]):
    """Resolve the module's rail placement without re-querying CohortSharedModule."""
    delivery_cohort = panel["delivery_cohort"]
    if (
        delivery_cohort is not None
        and getattr(delivery_cohort, "curriculum_format", None) == "shared"
    ):
        if not delivery_cohort.visible:
            return None
        for placement in panel["delivery_placements"]:
            if placement.shared_module_id == module.pk:
                placement.cohort = delivery_cohort
                return placement
        return None
    return rail_placement(course, module, delivery_cohort)


def shared_module_view(
    request: HttpRequest,
    course_slug: str,
    module_slug: str,
    *,
    course: Course | None = None,
    module: SharedModule | None = None,
) -> HttpResponse:
    """One shared module of the course's one current curriculum.

    A two-segment URL that names no shared module is the old cohort-page
    shape: when the second segment names a cohort of this family, one hop
    redirects to the canonical ``/cohorts/<identifier>`` path.  Anything else
    is a real 404.
    """

    if course is None:
        course = _course_or_404(course_slug)
    if module is None:
        module = _published_module(course, module_slug)
    if module is None:
        return _legacy_two_segment_fallback(request, course, module_slug)

    if (redirect := _cohort_query_redirect(request, course)) is not None:
        return redirect
    context = _apply_context(request, course)
    panel = _delivery_panel(request, course, context)
    context_q = panel["context_q"]
    lessons = lessons_of(module)
    rail = course_rail(request.user, module, context_q)
    syllabus = module_syllabus(
        module,
        lessons,
        lesson_url=lambda lesson: _append_context(
            reverse("shared_lesson", args=[course.slug, module.slug, lesson.slug]), context_q
        ),
        read_ids=rail.read_lesson_ids,
    )
    syllabus_lessons = [row for part in syllabus.parts for row in part.lessons]
    # The rail's module numbers follow the slug prefix and may skip one, so
    # the next module is the next rail row, not ``modules[number]``.
    current_index = next((i for i, item in enumerate(rail.modules) if item.is_current), None)
    next_module = (
        rail.modules[current_index + 1]
        if current_index is not None and current_index + 1 < len(rail.modules)
        else None
    )
    placement = _resolve_rail_placement(course, module, panel)
    rail_cohort = placement.cohort if placement else None
    homework = placement.terminal_homework if placement else None
    if homework and embedded_homework_enabled(course):
        homework_url = module_homework_path(course, module)
    elif homework:
        homework_url = reverse(
            "cohort_homework", args=[course.slug, rail_cohort.identifier, homework.slug]
        )
    else:
        homework_url = ""
    homework_state = (
        learner_homework_state(
            request.user,
            homework,
            course=rail_cohort,
            enrollment=context.enrollment if rail_cohort == context.cohort else None,
            enrollment_loaded=(rail_cohort == context.cohort),
        )
        if homework is not None and request.user.is_authenticated
        else None
    )
    read_count = sum(1 for row in syllabus_lessons if row.is_read)
    project_rows = []
    if rail_cohort is not None:
        all_attempts = cohort_attempts_for_request(request, request.user, rail_cohort)
        module_projects = [
            project for project in all_attempts.projects if project.shared_module_id == module.pk
        ]
        if module_projects:
            module_attempts = LearnerAttempts(
                projects=module_projects,
                submissions=all_attempts.submissions,
                assigned=all_attempts.assigned,
                phases=all_attempts.phases,
            )
            project_rows = attempt_rows(module_attempts)
            for row in project_rows:
                row["pill"] = ATTEMPT_STATUS_PILLS.get(row["status_key"], "")
    canonical_path = reverse(
        "shared_module", kwargs={"course_slug": course.slug, "module_slug": module.slug}
    )
    canonical_url = f"https://datatalks.club{canonical_path}"
    request._resolved_canonical_url = canonical_url  # type: ignore[attr-defined]
    return render(
        request,
        "courses/shared_module.html",
        {
            "course_family": course,
            "module": module,
            "lessons": lessons,
            "syllabus": syllabus,
            "rail": rail,
            "rail_cohort": rail_cohort,
            "rail_homework": homework,
            "rail_homework_state": homework_state,
            "homework_url": homework_url,
            "homework_question_count": _homework_question_count(homework) if homework else 0,
            "project_rows": project_rows,
            "read_count": read_count,
            "read_percent": round(100 * read_count / len(lessons)) if lessons else 0,
            "registration_action": _registration_action(request.user, course),
            "primary_action": _module_action(
                user=request.user,
                syllabus_lessons=syllabus_lessons,
                next_module=next_module,
                next_module_url=next_module.url if next_module else "",
                homework=homework,
                homework_url=homework_url,
            ),
            "canonical_url": canonical_url,
            **panel,
        },
    )


def shared_lesson_view(
    request: HttpRequest,
    course_slug: str,
    module_slug: str,
    lesson_slug: str,
) -> HttpResponse:
    bundle = _lesson_bundle(course_slug, module_slug, lesson_slug)
    if bundle is None:
        raise Http404("No published lesson matches the given path.")
    lesson, siblings = bundle
    module = lesson.module
    course = module.curriculum.course
    if (redirect := _cohort_query_redirect(request, course)) is not None:
        return redirect
    context = _apply_context(request, course)
    index = next((i for i, item in enumerate(siblings) if item.pk == lesson.pk), 0)
    previous_lesson = siblings[index - 1] if index > 0 else None
    next_lesson = siblings[index + 1] if index + 1 < len(siblings) else None

    def lesson_path(target: SharedLesson) -> str:
        path = reverse(
            "shared_lesson",
            kwargs={
                "course_slug": course.slug,
                "module_slug": module.slug,
                "lesson_slug": target.slug,
            },
        )
        return path

    panel = _delivery_panel(request, course, context)
    placement_by_module: dict[int, CohortSharedModule] = {
        placement.shared_module_id: placement for placement in panel["delivery_placements"]
    }
    placement = placement_by_module.get(module.pk)
    # The rail shows the reader's own cohort's homework, or the newest
    # cohort's when no delivery is resolved, exactly as the module page does.
    shown = _resolve_rail_placement(course, module, panel)
    rail_cohort = shown.cohort if shown else None
    rail_homework = shown.terminal_homework if shown else None
    module_path = reverse(
        "shared_module",
        kwargs={"course_slug": course.slug, "module_slug": module.slug},
    )
    canonical_path = reverse(
        "shared_lesson",
        kwargs={
            "course_slug": course.slug,
            "module_slug": module.slug,
            "lesson_slug": lesson.slug,
        },
    )
    canonical_url = f"https://datatalks.club{canonical_path}"
    request._resolved_canonical_url = canonical_url  # type: ignore[attr-defined]
    return render(
        request,
        "courses/shared_lesson.html",
        {
            "course_family": course,
            "module": module,
            "lesson": lesson,
            "lesson_document_title": lesson_document_title(lesson, module, course),
            "lesson_description": lesson_description(
                lesson.rendered_html,
                fallback=lesson.summary
                or f"{lesson.title}: a lesson of {module.display_title} in {course.title}.",
            ),
            "lesson_html": lesson_body_html(lesson.rendered_html, lesson.title),
            "lessons": siblings,
            "previous_lesson": previous_lesson,
            "next_lesson": next_lesson,
            "previous_lesson_url": (
                _append_context(lesson_path(previous_lesson), panel["context_q"])
                if previous_lesson
                else ""
            ),
            "next_lesson_url": (
                _append_context(lesson_path(next_lesson), panel["context_q"]) if next_lesson else ""
            ),
            "module_url": _append_context(module_path, panel["context_q"]),
            "terminal_homework": placement.terminal_homework if placement else None,
            "rail_cohort": rail_cohort,
            "rail_homework": rail_homework,
            "rail_homework_state": (
                learner_homework_state(
                    request.user,
                    rail_homework,
                    course=rail_cohort,
                    enrollment=context.enrollment if rail_cohort == context.cohort else None,
                    enrollment_loaded=(rail_cohort == context.cohort),
                )
                if rail_homework is not None and request.user.is_authenticated
                else None
            ),
            "canonical_url": canonical_url,
            **panel,
            **_lesson_homework_context(request, course, module, lesson, rail_homework),
        },
    )


def _lesson_homework_context(request, course, module, lesson, rail_homework):
    """The lesson's anchored questions and its link on to the module homework page.

    Only a course with embedded homework has either; otherwise the lesson
    page keeps linking out through the rail to the cohort homework page.
    """

    if not embedded_homework_enabled(course):
        return {}
    from courses.views.module_homework import lesson_embedded_questions

    context: dict[str, object] = dict(lesson_embedded_questions(request, course, module, lesson))
    if rail_homework is not None:
        context["terminal_homework"] = rail_homework
        context["homework_url"] = module_homework_path(course, module)
    return context


def dispatch_two_segment_path(request: HttpRequest, course_slug: str, segment: str):
    """Route the bare two-segment course path to its current destination.

    The second segment of ``<family>/<segment>`` could name a shared module
    or a cohort identifier; a ``SharedModule`` can never be created with a
    slug that collides with a ``Cohort`` identifier of the same family (and
    vice versa -- see each model's ``clean``/``save``), so this lookup order
    never actually has to break a tie. Returns ``None`` when neither matches
    and ``course_view`` should render the cohort page anyway (the legacy
    edition-slug shim calls in with no real cohort/module segment to check).
    """

    # Which published module (if any) the segment names is the same for every
    # viewer, and it is the question every cohort page asks first; the shared
    # cache answers it without a query on all but the first request of a
    # generation (a module or course write bumps the generation).  ``None``
    # means not a module: ``course_view`` then renders the cohort page for
    # exactly this ``(course_slug, segment)``, so no course, curriculum or
    # cohort lookup is needed to decide it.
    module = shared_public_value(
        "two-segment-module",
        lambda: (
            SharedModule.objects.filter(
                curriculum__course__slug=course_slug, slug=segment, published=True
            )
            .select_related("curriculum", "curriculum__course")
            .first()
        ),
        parts=(course_slug, segment),
    )
    if module is None:
        return None
    course = module.curriculum.course
    if not course.visible:
        raise Http404(f"No visible course named {course_slug!r}.")
    # The registry classifies the page rendered, not this dispatcher: a
    # clean anonymous module is public; cohort pages stay private.
    request.cache_view_override = "courses.views.shared_course.shared_module_view"  # type: ignore[attr-defined]
    return shared_module_view(
        request,
        course_slug,
        segment,
        course=course,
        module=module,
    )


def _legacy_two_segment_fallback(request: HttpRequest, course: Course, segment: str):
    """Resolve a two-segment path that names no shared module.

    The bare ``/courses/<family>/<identifier>`` shape is already canonical
    for a cohort (issue #320), so a matching cohort renders directly here
    rather than redirecting anywhere. Anything that names neither a shared
    module nor a cohort is a real 404.
    """

    cohort = Cohort.objects.filter(course=course, identifier=segment).first()
    if cohort is not None:
        from .course import _render_cohort_page

        remember_path_cohort(request, course.slug, cohort.identifier)

        return _render_cohort_page(request, course.slug, cohort.identifier)
    raise Http404(f"No shared module or cohort named {segment!r}.")


def remember_path_cohort(request: HttpRequest, course_slug: str, identifier: str) -> None:
    """A signed-in learner on a path-only family's cohort page now views that cohort."""

    if not getattr(getattr(request, "user", None), "is_authenticated", False):
        return
    if request.method not in {"GET", "HEAD"} or not cohort_path_only(course_slug):
        return
    remember_cohort_identifier(request, course_slug, identifier)


@require_POST
def viewing_as_view(request: HttpRequest, course_slug: str) -> HttpResponse:
    """Switch which of their own deliveries a multi-enrolled learner views.

    The choice goes to the session (the URL never changes): the learner is
    sent back to the clean page they switched from.
    """

    course = _course_or_404(course_slug)
    next_url = request.POST.get("next") or ""
    if not url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        next_url = reverse("course_family", kwargs={"course_slug": course.slug})
    identifier = request.POST.get(COHORT_QUERY_KEY) or ""
    if getattr(request.user, "is_authenticated", False) and cohort_path_only(course):
        cohort = Cohort.objects.filter(
            course=course,
            identifier=identifier,
            visible=True,
            enrollment__student=request.user,
        ).first()
        if cohort is not None:
            remember_cohort(request, course, cohort)
    return HttpResponseRedirect(next_url)
