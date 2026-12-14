"""The module rail: one module of the current curriculum as a navigation column.

The module page and every page that carries the module rail (lessons, the
homework and project pages) draw the same rail: the current module's lessons,
its homework and, while a cohort runs, its project attempts, with the
previous and next module one link away.  This module reads what the rail
needs in a fixed number of queries -- the modules with their lesson counts
(for the module's number and its neighbours) and the signed-in reader's read
lessons -- so a seven-module course costs the same as one.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from django.conf import settings
from django.db import connection
from django.db.models import Count, Q

from core.shared_public_cache import CONTENT_VALUE_TTL_SECONDS, shared_public_value
from core.ttl_cache import SharedTTLCache
from courses.models import (
    CohortSharedModule,
    SharedLesson,
    SharedLessonReadState,
    SharedModule,
)
from courses.services.module_numbering import module_number

#: Wide module columns (the README overview, its parsed parts and the JSON link
#: lists) that no rail row draws: the rail shows each module's title, slug and
#: lesson count.  Leaving them out of the rail query keeps a lesson render from
#: transferring and decoding every module's overview on each request.
RAIL_MODULE_DEFERRED_FIELDS = (
    "overview_markdown",
    "overview_rendered_html",
    "overview_intro_markdown",
    "overview_parts",
    "overview_sections",
    "workshop_recordings",
    "community_notes",
)

#: Lesson bodies a navigation row never draws (rail rows and previous/next
#: links use the title and slug only).
NAVIGATION_LESSON_DEFERRED_FIELDS = ("content_markdown", "rendered_html", "code_sources")


@dataclass
class RailModule:
    module: SharedModule
    number: int
    url: str
    lesson_count: int
    read_count: int = 0
    is_current: bool = False


@dataclass
class CourseRail:
    modules: list[RailModule] = field(default_factory=list)
    lesson_total: int = 0
    read_lesson_ids: frozenset[int] = frozenset()
    signed_in: bool = False

    def _current_index(self) -> int | None:
        return next((i for i, item in enumerate(self.modules) if item.is_current), None)

    @property
    def current(self) -> RailModule | None:
        index = self._current_index()
        return self.modules[index] if index is not None else None

    @property
    def previous(self) -> RailModule | None:
        index = self._current_index()
        return self.modules[index - 1] if index else None

    @property
    def next(self) -> RailModule | None:
        """The next rail row: module numbers follow the slug and may skip one."""

        index = self._current_index()
        if index is None or index + 1 >= len(self.modules):
            return None
        return self.modules[index + 1]


_CURRICULUM_MODULES_CACHE: SharedTTLCache[tuple[int, tuple[str, ...]], list] = SharedTTLCache(
    "courses.rail_curriculum_modules",
    ttl_seconds=300.0,
    invalidated_by_labels=frozenset(
        {"courses.sharedcurriculum", "courses.sharedmodule", "courses.sharedlesson"}
    ),
)


def curriculum_modules(curriculum_id: int) -> list:
    """The curriculum's published modules, in order, each with ``lesson_count``.

    The same for every reader, so the rail on module, lesson, homework and
    project pages reads them as a shared public value: it rides the page's
    prefetch (``core.shared_public_cache``) instead of costing a Redis round
    trip of its own on every render, as the default-cache TTL entry it
    replaces did (intake fa3ac061: production anonymous lesson misses carried
    7 Redis calls against the 6 the page's own values need).  A module,
    lesson or curriculum write bumps the courses family, which re-keys it.
    """

    def compute() -> list:
        published_lessons = Q(lessons__published=True, lessons__retired_at__isnull=True)
        return list(
            SharedModule.objects.filter(
                curriculum_id=curriculum_id,
                published=True,
                retired_at__isnull=True,
            )
            .defer(*RAIL_MODULE_DEFERRED_FIELDS)
            .annotate(lesson_count=Count("lessons", filter=published_lessons))
            .order_by("position", "id")
        )

    if not settings.ANONYMOUS_PAGE_CACHE_ENABLED:
        savepoints = getattr(connection, "savepoint_ids", None)
        scope = tuple(savepoints) if savepoints else ()
        return _CURRICULUM_MODULES_CACHE.get_or_compute((curriculum_id, scope), compute)

    return shared_public_value(
        "rail-curriculum-modules",
        compute,
        parts=(curriculum_id,),
        ttl=CONTENT_VALUE_TTL_SECONDS,
    )


def course_rail(user, module: SharedModule, *, modules: list | None = None) -> CourseRail:
    """Every published module of ``module``'s curriculum, with the reader's progress."""

    if module is None:
        return CourseRail()
    course_slug = module.curriculum.course.slug
    signed_in = bool(getattr(user, "is_authenticated", False))
    if modules is None:
        modules = curriculum_modules(module.curriculum_id)
    read_ids: frozenset[int] = frozenset()
    read_by_module: dict[int, int] = {}
    if signed_in:
        from courses.services.learner_state import learner_read_lessons, learner_value_active

        if learner_value_active():
            # The value maps every read lesson to its module, filtered to
            # published lessons when built; keep this curriculum's own.
            module_ids = {item.pk for item in modules}
            held = learner_read_lessons(user)
            pairs = [
                (lesson_id, module_id)
                for lesson_id, module_id in held.items()
                if module_id in module_ids
            ]
            read_ids = frozenset(lesson_id for lesson_id, _ in pairs)
            for _, module_id in pairs:
                read_by_module[module_id] = read_by_module.get(module_id, 0) + 1
        else:
            rows = SharedLessonReadState.objects.filter(
                user=user,
                shared_lesson__module__curriculum_id=module.curriculum_id,
                shared_lesson__published=True,
                shared_lesson__retired_at__isnull=True,
            ).values_list("shared_lesson_id", "shared_lesson__module_id")
            read_ids = frozenset(lesson_id for lesson_id, _ in rows)
            for _, module_id in rows:
                read_by_module[module_id] = read_by_module.get(module_id, 0) + 1
    items = [
        RailModule(
            module=item,
            # The course's own module number (the slug prefix), not the
            # place in this list: ML Zoomcamp has no 07 module folder, and
            # 08-deep-learning is "Module 8" in its homework and FAQ.
            number=module_number(item.slug, index) or index,
            # The shared module path is one flat shape under /courses/ (see
            # courses.urls "shared_module"); slugs never need quoting, so the
            # rail draws every row's link without a resolver round trip.
            url=f"/courses/{course_slug}/{item.slug}",
            lesson_count=item.lesson_count,
            read_count=read_by_module.get(item.pk, 0),
            is_current=item.pk == module.pk,
        )
        for index, item in enumerate(modules, start=1)
    ]
    return CourseRail(
        modules=items,
        lesson_total=sum(item.lesson_count for item in items),
        read_lesson_ids=read_ids,
        signed_in=signed_in,
    )


def read_lesson_ids(user, lessons) -> frozenset[int]:
    """The ids among ``lessons`` the signed-in reader has marked read."""

    if not getattr(user, "is_authenticated", False) or not lessons:
        return frozenset()
    from courses.services.learner_state import learner_read_lessons, learner_value_active

    if learner_value_active():
        wanted = {lesson.pk for lesson in lessons}
        held = learner_read_lessons(user)
        return frozenset(lid for lid in held if lid in wanted)
    return frozenset(
        SharedLessonReadState.objects.filter(
            user=user, shared_lesson__in=[lesson.pk for lesson in lessons]
        ).values_list("shared_lesson_id", flat=True)
    )


def rail_placement(course, module: SharedModule, delivery_cohort):
    """The cohort placement whose homework and attempts the rail shows.

    With ``delivery_cohort`` (a cohort's own pages), that cohort's placement
    (``None`` when it does not run this module); otherwise the newest visible
    cohort that sets homework for this module, so the cohort-free pages show
    what the module asks of a learner.  ``None`` when no cohort runs the
    module with homework.
    """

    module_id = module.pk
    cohort_id = delivery_cohort.pk if delivery_cohort is not None else None

    def build():
        placements = CohortSharedModule.objects.filter(
            shared_module_id=module_id, cohort__visible=True
        ).select_related("cohort", "terminal_homework")
        if cohort_id is not None:
            return placements.filter(cohort_id=cohort_id).first()
        return (
            placements.filter(terminal_homework__isnull=False)
            .order_by("-cohort__year", "-cohort__identifier")
            .first()
        )

    # Public ids only: which cohort runs the module is the same for everyone.
    return shared_public_value(
        "rail-placement", build, parts=(module_id, cohort_id), ttl=CONTENT_VALUE_TTL_SECONDS
    )


def lessons_of(module: SharedModule) -> list[SharedLesson]:
    module_id = module.pk
    return shared_public_value(
        "module-lessons",
        lambda: list(
            SharedLesson.objects.filter(
                module_id=module_id, published=True, retired_at__isnull=True
            )
            # The rail and the homework page draw titles, slugs and counts
            # only: never transfer every lesson body on those renders.
            .defer(*NAVIGATION_LESSON_DEFERRED_FIELDS)
            .order_by("position", "id")
        ),
        parts=(module_id,),
        ttl=CONTENT_VALUE_TTL_SECONDS,
    )
