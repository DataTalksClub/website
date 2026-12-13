"""Views for the shared current curriculum pages.

``/courses/<family>/<module>`` and ``/courses/<family>/<module>/<lesson>`` are
canonical, cohort-free paths: one current curriculum, one page per module and
lesson, shared by every delivery.  They are the self-paced pages: content
only.  A cohort's deadlines and the learner's status are drawn only while
that cohort is running today (:func:`_rail_delivery`); a cohort is otherwise
reached by its own path, never by a query, the session or a switch.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import render
from django.urls import reverse

from core.shared_public_cache import CONTENT_VALUE_TTL_SECONDS, shared_public_value
from courses.course_state import cohort_runs_today, homework_is_live
from courses.models import (
    Cohort,
    CohortSharedModule,
    Course,
    DeliveryMode,
    Question,
    SharedLesson,
    SharedModule,
)
from courses.services.attempt_flow import LearnerAttempts, attempt_rows
from courses.services.course_context import resolve_delivery_context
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
from courses.services.module_homework import (
    LIVE,
    SUBMITTED,
    embedded_homework_enabled,
    module_homework_path,
)
from courses.services.module_syllabus import module_syllabus
from courses.services.registration_campaigns import family_registration
from courses.services.unit_assets import shared_lesson_edit_url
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
        ttl=CONTENT_VALUE_TTL_SECONDS,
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
        ttl=CONTENT_VALUE_TTL_SECONDS,
    )


def _lesson_bundle(
    course_slug: str, module_slug: str, lesson_slug: str
) -> tuple[SharedLesson, list[SharedLesson], str, str, str] | None:
    """The published lesson (with module, curriculum, course), its siblings, and its meta.

    The same for every reader, so it is read from the shared cache; ``None``
    when no visible published lesson matches (a 404).

    The rendered body (without a repeated leading heading and legacy Notes,
    with optimized images), the head description and the document title are
    pure functions of the stored rows, so they are built once here instead of
    re-parsing the lesson HTML on every request (auth and anon misses alike).
    """

    def build() -> tuple[SharedLesson, list[SharedLesson], str, str, str] | None:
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
        module = lesson.module
        course = module.curriculum.course
        body_html = lesson_body_html(lesson.rendered_html, lesson.title)
        description = lesson_description(
            lesson.rendered_html,
            fallback=lesson.summary
            or f"{lesson.title}: a lesson of {module.display_title} in {course.title}.",
        )
        document_title = lesson_document_title(lesson, module, course)
        return lesson, siblings, body_html, description, document_title

    # Course content: a lesson edit or sync bumps the courses family, which
    # re-keys it, so it may outlive the hour (intake fa3ac061).
    return shared_public_value(
        "lesson-bundle",
        build,
        parts=(course_slug, module_slug, lesson_slug),
        ttl=CONTENT_VALUE_TTL_SECONDS,
    )


def _homework_question_count(homework) -> int:
    homework_id = homework.pk
    return shared_public_value(
        "homework-question-count",
        lambda: homework.question_set.count(),
        parts=(homework_id,),
        ttl=CONTENT_VALUE_TTL_SECONDS,
    )


def _homework_questions(homework) -> list[Question]:
    """A homework's questions, in order: the same for every reader, so shared."""

    homework_id = homework.pk
    return shared_public_value(
        "homework-questions",
        lambda: list(Question.objects.filter(homework_id=homework_id).order_by("id")),
        parts=(homework_id,),
        ttl=CONTENT_VALUE_TTL_SECONDS,
    )


def _apply_context(request: HttpRequest, course: Course):
    """Resolve the delivery context and mark privacy when it varies."""

    context = resolve_delivery_context(request, course)
    if context.varies_response:
        request.private_response_required = True
    return context


def _delivery_panel(course: Course, context) -> dict[str, object]:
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
        "delivery_multiple_enrollments": context.has_multiple_enrollments,
        "delivery_placements": placements,
        "archive_cohort": archive_cohort,
        "self_paced": (cohort is not None and cohort.delivery_mode == DeliveryMode.SELF_PACED),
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


@dataclass(frozen=True, slots=True)
class RailDelivery:
    """Whose homework a cohort-free page shows, and whether it is the self-paced page.

    ``self_paced`` is the rule of these pages (owner 2026-12-10): unless a
    cohort is running today the homework is content -- no deadline, no
    learner status, no project attempts, and the row opens the module's own
    homework page.
    """

    placement: CohortSharedModule | None
    self_paced: bool

    @property
    def cohort(self) -> Cohort | None:
        return self.placement.cohort if self.placement is not None else None

    @property
    def homework(self):
        return self.placement.terminal_homework if self.placement is not None else None


def _rail_delivery(course: Course, module: SharedModule, panel: dict[str, object]) -> RailDelivery:
    """Resolve the module's homework placement for a cohort-free page.

    The reader's own cohort decides while it is running (even when it sets no
    homework for this module) or while its homework for the module is open;
    otherwise the newest visible cohort that sets homework for the module,
    whose homework is live only while that cohort runs or the homework is open.
    """

    own = panel["delivery_cohort"]
    if isinstance(own, Cohort) and own.visible and own.curriculum_format == "shared":
        own_placement = None
        for placement in panel["delivery_placements"]:  # type: ignore[attr-defined]
            if placement.shared_module_id == module.pk:
                placement.cohort = own
                own_placement = placement
        if own_placement is not None and homework_is_live(own, own_placement.terminal_homework):
            return RailDelivery(own_placement, self_paced=False)
        if own_placement is None and cohort_runs_today(own):
            return RailDelivery(None, self_paced=False)
    placement = rail_placement(course, module, None)
    live = placement is not None and homework_is_live(placement.cohort, placement.terminal_homework)
    return RailDelivery(placement, self_paced=not live)


def _homework_url(course: Course, module: SharedModule, delivery: RailDelivery) -> str:
    """Where the module's homework opens: its own page, or a running cohort's."""

    homework = delivery.homework
    if homework is None:
        return ""
    if delivery.self_paced or embedded_homework_enabled(course):
        return module_homework_path(course, module)
    cohort = delivery.cohort
    assert cohort is not None
    # Slug segments only (see courses.urls "cohort_homework"): no resolver needed.
    return f"/courses/{course.slug}/{cohort.identifier}/homework/{homework.slug}"


def _rail_homework_state(request: HttpRequest, context, delivery: RailDelivery, reuse=None):
    """The signed-in learner's status on a running cohort's homework, else ``None``."""

    homework = delivery.homework
    if delivery.self_paced or homework is None or not request.user.is_authenticated:
        return None
    cohort = delivery.cohort
    # The context read every enrollment of the reader in this course, and the
    # homework's questions are course content: only the reader's submission
    # and draft are read here (intake fa3ac061).
    loaded = context.authenticated and cohort is not None
    if reuse is not None and reuse.homework.pk == homework.pk and reuse.mode in {LIVE, SUBMITTED}:
        # The lesson's anchored-question block already read this homework's
        # submission, answers and draft: the rail state reuses them instead of
        # reading the same rows (or the learner value) a second time.
        return learner_homework_state(
            request.user,
            homework,
            course=cohort,
            enrollment=reuse.enrollment,
            enrollment_loaded=True,
            questions=(
                reuse.full_questions
                if reuse.full_questions is not None
                else _homework_questions(homework)
            ),
            submission=reuse.submission,
            submission_loaded=True,
            answers=reuse.answers,
            draft=reuse.draft if reuse.mode == LIVE else None,
            draft_loaded=True,
        )
    submission = None
    submission_loaded = False
    answers = None
    draft = None
    draft_loaded = False
    if loaded:
        from courses.services.learner_state import learner_value_active

        if learner_value_active():
            from courses.services.learner_state import (
                learner_answers,
                learner_drafts,
                learner_submissions,
            )
            from courses.views.homework_steps import assignment_key

            submission = learner_submissions(request.user).get(homework.pk)
            submission_loaded = True
            if submission is not None:
                answers = list(learner_answers(request.user).get(submission.pk, ()))
            draft = learner_drafts(request.user).get(assignment_key(homework))
            draft_loaded = True
    return learner_homework_state(
        request.user,
        homework,
        course=cohort,
        enrollment=context.enrollments.get(cohort.pk) if loaded else None,
        enrollment_loaded=loaded,
        questions=_homework_questions(homework),
        submission=submission,
        submission_loaded=submission_loaded,
        answers=answers,
        draft=draft,
        draft_loaded=draft_loaded,
    )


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

    context = _apply_context(request, course)
    panel = _delivery_panel(course, context)
    lessons = lessons_of(module)
    rail = course_rail(request.user, module)
    syllabus = module_syllabus(
        module,
        lessons,
        # Slug segments only (see courses.urls "shared_lesson"): one plain
        # path per lesson, no resolver round trip.
        lesson_url=lambda lesson: f"/courses/{course.slug}/{module.slug}/{lesson.slug}",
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
    delivery = _rail_delivery(course, module, panel)
    rail_cohort = delivery.cohort
    homework = delivery.homework
    homework_url = _homework_url(course, module, delivery)
    homework_state = _rail_homework_state(request, context, delivery)
    read_count = sum(1 for row in syllabus_lessons if row.is_read)
    project_rows = []
    # Project attempts belong to a running cohort; the self-paced page has none.
    if rail_cohort is not None and not delivery.self_paced:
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
    canonical_path = f"/courses/{course.slug}/{module.slug}"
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
            "rail_self_paced": delivery.self_paced,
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
    lesson, siblings, lesson_html, lesson_description_text, lesson_title = bundle
    module = lesson.module
    course = module.curriculum.course
    context = _apply_context(request, course)
    index = next((i for i, item in enumerate(siblings) if item.pk == lesson.pk), 0)
    previous_lesson = siblings[index - 1] if index > 0 else None
    next_lesson = siblings[index + 1] if index + 1 < len(siblings) else None

    def lesson_path(target: SharedLesson) -> str:
        return f"/courses/{course.slug}/{module.slug}/{target.slug}"

    panel = _delivery_panel(course, context)
    # The rail shows the same homework row as the module page does.
    delivery = _rail_delivery(course, module, panel)
    rail_homework = delivery.homework
    # Build the rail in the view (as the module page does) so the template's
    # ``course_rail_outline`` tag reuses it instead of rebuilding the rail --
    # its read-marks query and shared-curriculum lookup -- inside the
    # outermost template render.
    rail = course_rail(request.user, module)
    # The anchored-question block loads the reader's submission and draft for
    # this homework; the rail's homework state below reuses those rows instead
    # of reading them a second time.
    embedded_context, embedded_found = _lesson_homework_context(
        request, course, module, lesson, rail_homework, context
    )
    module_path = f"/courses/{course.slug}/{module.slug}"
    canonical_path = f"/courses/{course.slug}/{module.slug}/{lesson.slug}"
    canonical_url = f"https://datatalks.club{canonical_path}"
    request._resolved_canonical_url = canonical_url  # type: ignore[attr-defined]
    from courses.registration import youtube_embed_url

    raw_embed_url = youtube_embed_url(lesson.video_url)
    video_embed_url = (
        raw_embed_url if raw_embed_url.startswith("https://www.youtube.com/embed/") else ""
    )
    video_watch_url = video_embed_url.replace(
        "https://www.youtube.com/embed/", "https://www.youtube.com/watch?v=", 1
    )
    return render(
        request,
        "courses/shared_lesson.html",
        {
            "course_family": course,
            "module": module,
            "lesson": lesson,
            "rail": rail,
            "lesson_document_title": lesson_title,
            "lesson_description": lesson_description_text,
            "lesson_html": lesson_html,
            "video_embed_url": video_embed_url,
            "video_watch_url": video_watch_url,
            "lesson_edit_url": shared_lesson_edit_url(
                course, module, lesson, cohort=panel["delivery_cohort"]
            ),
            "lessons": siblings,
            "previous_lesson": previous_lesson,
            "next_lesson": next_lesson,
            "previous_lesson_url": (lesson_path(previous_lesson) if previous_lesson else ""),
            "next_lesson_url": (lesson_path(next_lesson) if next_lesson else ""),
            # The shared reading row (`core/_reading_nav.html`) takes plain
            # strings: an `{% include %}` argument cannot traverse a missing
            # neighbor the way `{{ }}` can, so the titles travel beside the
            # lesson objects, empty when there is no neighbor.
            "previous_lesson_title": previous_lesson.title if previous_lesson else "",
            "next_lesson_title": next_lesson.title if next_lesson else "",
            "terminal_homework_title": (rail_homework.title if rail_homework else ""),
            "module_url": module_path,
            "terminal_homework": rail_homework,
            "homework_url": _homework_url(course, module, delivery),
            "rail_cohort": delivery.cohort,
            "rail_homework": rail_homework,
            "rail_homework_state": _rail_homework_state(
                request, context, delivery, reuse=embedded_found
            ),
            "rail_self_paced": delivery.self_paced,
            "canonical_url": canonical_url,
            **panel,
            **embedded_context,
        },
    )


def _lesson_homework_context(request, course, module, lesson, rail_homework, context=None):
    """The questions of the module's homework that are anchored to this lesson.

    Returns ``(context, found)``: the template context of the anchored block
    and the loaded homework (``None`` without anchors), so the rail's
    homework state reuses its submission and draft instead of re-reading them.
    """

    if rail_homework is None:
        return {}, None
    from courses.services.module_homework import ReaderEnrollments
    from courses.views.module_homework import embedded_questions_context, lesson_embedded

    enrollments = None
    if context is not None:
        # The delivery context already read every enrollment of the reader in
        # this course: hand them to the embedded-homework lookup instead of
        # reading the same rows a second time via viewer_enrollments.
        enrollments = ReaderEnrollments(by_cohort=dict(context.enrollments))
    found = lesson_embedded(request, course, module, lesson, rail_homework, enrollments=enrollments)
    if found is None:
        return {}, None
    rows = [row for row in found.rows if row.question.lesson_id == lesson.pk]
    if not rows:
        return {}, found
    return dict(embedded_questions_context(found, rows)), found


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
        ttl=CONTENT_VALUE_TTL_SECONDS,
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

        return _render_cohort_page(request, course.slug, cohort.identifier)
    raise Http404(f"No shared module or cohort named {segment!r}.")
