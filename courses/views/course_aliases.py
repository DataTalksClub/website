from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import urlsplit

from django.conf import settings
from django.http import Http404, HttpRequest, HttpResponse, HttpResponsePermanentRedirect
from django.urls import Resolver404, URLPattern, path, resolve, reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_safe

from content.public_views import permanent_public_redirect
from core.cache_policy import PUBLIC_SHORT_CACHE_CONTROL
from core.ttl_cache import MonotonicTTLCache
from courses.models import Cohort, Course, Homework, Project, SharedLesson, SharedModule
from courses.views.url_utils import canonical_cohort_url_kwargs

#: Exact finite legacy CMP cohort slugs whose canonical Cohort.slug differs on this site.
LEGACY_COHORT_SLUG_ALIASES: dict[str, str] = {
    "ai-dev-tools-2025": "ai-dev-tools-zoomcamp-2025",
    "ai-dev-tools-2026": "ai-dev-tools-zoomcamp-2026",
    "production-ai-agents-generative-media": "production-ai-agents-generative-media-2026",
}

#: Exact legacy CMP cohort slugs also answered without a trailing slash (README links).
SLASHLESS_LEGACY_COHORT_SLUGS: tuple[str, ...] = (
    "llm-zoomcamp-2026",
    "de-zoomcamp-2026",
    "ml-zoomcamp-2026",
    "ai-dev-tools-2026",
)

#: Exact finite legacy CMP course-family slugs whose canonical Course.slug differs on this site.
LEGACY_COURSE_SLUG_ALIASES: dict[str, str] = {
    "ai-dev-tools": "ai-dev-tools-zoomcamp",
}

#: Exact finite (course_family_slug, legacy_homework_slug) -> repository homework_slug aliases.
LEGACY_HOMEWORK_SLUG_ALIASES: dict[tuple[str, str], str] = {
    ("llm-zoomcamp", "hw1"): "homework-01",
    ("llm-zoomcamp", "hw2"): "homework-02",
    ("llm-zoomcamp", "hw3"): "homework-03",
    ("llm-zoomcamp", "hw4"): "homework-04",
    ("llm-zoomcamp", "hw5"): "homework-05",
}

#: Exact finite (course_family_slug, legacy_project_slug) -> repository project_slug aliases.
LEGACY_PROJECT_SLUG_ALIASES: dict[tuple[str, str], str] = {
    ("production-ai-agents-generative-media", "capstone"): "project-attempt-1",
    ("production-ai-agents-generative-media", "capstone2"): "project-attempt-2",
}


@dataclass(frozen=True)
class _SlugMap:
    """Every cohort and course slug the legacy redirects consult (intake 14588913).

    The aliases are answered from this in-process map, so a repeat redirect runs
    no database statement.  ``cohorts`` maps ``Cohort.slug`` to
    ``(course slug, cohort identifier)``; ``pairs`` holds those pairs;
    ``courses`` maps ``Course.slug`` to ``Course.visible``.
    """

    cohorts: dict[str, tuple[str, str]]
    pairs: frozenset[tuple[str, str]]
    courses: dict[str, bool]


#: A renamed slug redirects correctly within this many seconds in every worker
#: (at once in the worker that saved it: Cohort and Course writes clear it).
SLUG_MAP_TTL_SECONDS = 600.0

_SLUG_MAP: MonotonicTTLCache[str, _SlugMap] = MonotonicTTLCache(
    ttl_seconds=SLUG_MAP_TTL_SECONDS,
    invalidated_by_labels=frozenset({"courses.cohort", "courses.course"}),
)


def _build_slug_map() -> _SlugMap:
    cohorts: dict[str, tuple[str, str]] = {}
    pairs: set[tuple[str, str]] = set()
    for slug, course_slug, identifier in Cohort.objects.values_list(
        "slug", "course__slug", "identifier"
    ):
        pair = (str(course_slug), str(identifier))
        pairs.add(pair)
        if slug:
            cohorts.setdefault(str(slug), pair)
    courses = {
        str(slug): bool(visible) for slug, visible in Course.objects.values_list("slug", "visible")
    }
    return _SlugMap(cohorts=cohorts, pairs=frozenset(pairs), courses=courses)


def slug_map() -> _SlugMap:
    return _SLUG_MAP.get_or_compute("all", _build_slug_map)


def _cohort_by_slug(slug: str) -> tuple[str, str] | None:
    """``(course slug, identifier)`` of the cohort a legacy edition slug names."""

    known = slug_map().cohorts
    pair = known.get(slug)
    if pair is None and slug in LEGACY_COHORT_SLUG_ALIASES:
        pair = known.get(LEGACY_COHORT_SLUG_ALIASES[slug])
    return pair


def _load_cohort(pair: tuple[str, str]) -> Cohort | None:
    return (
        Cohort.objects.filter(course__slug=pair[0], identifier=pair[1])
        .select_related("course")
        .first()
    )


def _on_the_legacy_courses_host(request: HttpRequest) -> bool:
    """Whether this request reached the site through the old ``courses.`` hostname.

    ``CMP_BASE_URL`` names that host.  Once it is added as a domain of this site its old paths
    must lead *away* from it: a relative ``Location`` would keep the learner on the retired host.
    """

    legacy_host = urlsplit(getattr(settings, "CMP_BASE_URL", "")).netloc.lower()
    return bool(legacy_host) and request.get_host().lower() == legacy_host


def _permanent_redirect(request: HttpRequest, target: str) -> HttpResponse:
    query = request.META.get("QUERY_STRING", "")
    if query:
        target = f"{target}?{query}"
    if _on_the_legacy_courses_host(request):
        target = settings.ACCOUNT_CANONICAL_ORIGIN.rstrip("/") + target
    response = HttpResponsePermanentRedirect(target)
    # The same hop for everyone (intake 9da950e8): browsers and the edge may
    # keep it, as every other public permanent redirect does.  The response
    # policy still makes a query-bearing or credentialed request private.
    response["Cache-Control"] = PUBLIC_SHORT_CACHE_CONTROL
    return response


@require_safe
def legacy_course_redirect(request: HttpRequest, course_slug: str) -> HttpResponse:
    """Answer the one-segment course alias (trailing slash optional).

    The route this view serves is ``<slug:course_slug>/`` (plus the exact slashless
    ``SLASHLESS_LEGACY_COHORT_SLUGS``), so two different shapes reach it:

    * a legacy edition slug -- ``/courses/de-zoomcamp-2025/`` and the root
      ``/de-zoomcamp-2025/`` -- which is why the alias exists, and
    * a course *family* slug carrying a trailing slash, ``/courses/ml-zoomcamp/``,
      which is the slashed form of the canonical slashless family page.

    The family shape used to be looked up as a cohort slug and answered
    "No Cohort matches the given query", so every family page 404ed with a
    trailing slash.  Cohorts keep priority, which leaves the legacy edition
    redirect exactly as it was; the family fallback applies the same
    slashless-canonical convention as ``course-list-slash-redirect`` in
    ``website/urls.py`` one path segment down.
    """

    cohort = _cohort_by_slug(course_slug)
    if cohort is not None:
        return _permanent_redirect(
            request, reverse("course_family", kwargs={"course_slug": cohort[0]})
        )

    canonical_family = LEGACY_COURSE_SLUG_ALIASES.get(course_slug, course_slug)
    if slug_map().courses.get(canonical_family):
        return _permanent_redirect(
            request, reverse("course_family", kwargs={"course_slug": canonical_family})
        )

    raise Http404("No course matches the given query.")


@require_safe
def course_page_slash_redirect(
    request: HttpRequest, course_slug: str, page_slug: str
) -> HttpResponse:
    """Answer ``/courses/<family>/<segment>/``, the slashed spelling of a two-segment page.

    The canonical ``/courses/<family>/<segment>`` renders either a cohort of the family or
    a published shared module of a visible family
    (``shared_course.dispatch_two_segment_path``).  The slashed spelling redirects there in
    one hop only when the canonical names one of those; any other segment is a real 404 --
    no target is ever inferred.
    """

    course = Course.objects.filter(slug=course_slug).first()
    if course is None:
        raise Http404("No course matches the given query.")
    names_page = Cohort.objects.filter(course=course, identifier=page_slug).exists() or (
        course.visible
        and SharedModule.objects.filter(
            curriculum__course=course, slug=page_slug, published=True
        ).exists()
    )
    if not names_page:
        raise Http404("No cohort or shared module matches the given query.")
    return permanent_public_redirect(
        request,
        target=reverse(
            "cohort", kwargs={"course_slug": course.slug, "cohort_identifier": page_slug}
        ),
    )


@require_safe
def shared_lesson_slash_redirect(
    request: HttpRequest, course_slug: str, module_slug: str, lesson_slug: str
) -> HttpResponse:
    """Answer ``/courses/<family>/<module>/<lesson>/`` for a published shared lesson."""

    lesson_exists = SharedLesson.objects.filter(
        module__curriculum__course__slug=course_slug,
        module__curriculum__course__visible=True,
        module__slug=module_slug,
        slug=lesson_slug,
        published=True,
    ).exists()
    if not lesson_exists:
        raise Http404("No shared lesson matches the given query.")
    return permanent_public_redirect(
        request,
        target=reverse(
            "shared_lesson",
            kwargs={
                "course_slug": course_slug,
                "module_slug": module_slug,
                "lesson_slug": lesson_slug,
            },
        ),
    )


# -- The course-management platform's root-level URLs -------------------------------------------
#
# ``courses.datatalks.club`` served ``/<cohort>/leaderboard``, ``/<cohort>/homework/<slug>``,
# ``/register/<campaign>/`` and ``/wrapped/<year>/``.  This site mounts the same URLconf under
# ``/courses/``, so each old spelling has exactly one new address: the same path behind that
# prefix.  Links already sent to learners (homework reminders, registration confirmations, Wrapped
# pages) carry the old spellings, so each answers with one permanent hop -- and only when a real
# page serves the target.  The catch-all routes (``cohort``, ``shared_lesson``, ...) match almost
# any two or three segments, so "the target resolves" alone proves nothing; those are refused, and
# a path that names nothing here stays a 404, the same rule as the aliases above.
#
# A POST cannot ride a 301 (clients replay it as a GET), so a form posted to an old address --
# a homework or project submission started before the move -- is answered with 308, which keeps
# the method and body.  The view changes nothing itself, so it is exempt from CSRF: the token
# in such a form belongs to the old host and can never validate here.

#: Routes that accept nearly any path of their shape and so prove no page exists.
CATCH_ALL_ROUTES = frozenset(
    {
        "cohort",
        "course",
        "course_family",
        "course-page-slash-redirect",
        "shared_lesson",
        "shared_module",
        "shared-lesson-slash-redirect",
    }
)


def _legacy_redirect(request: HttpRequest, target: str) -> HttpResponse:
    query = request.META.get("QUERY_STRING", "")
    if query:
        separator = "&" if "?" in target else "?"
        target = f"{target}{separator}{query}"
    if _on_the_legacy_courses_host(request):
        target = settings.ACCOUNT_CANONICAL_ORIGIN.rstrip("/") + target
    if request.method in {"GET", "HEAD"}:
        response: HttpResponse = HttpResponsePermanentRedirect(target)
        # Same hop for everyone, as in ``_permanent_redirect`` (intake 14588913).
        response["Cache-Control"] = PUBLIC_SHORT_CACHE_CONTROL
        return response
    response = HttpResponse(status=308)
    response["Location"] = target
    return response


def _page_behind_courses_prefix(path: str) -> str | None:
    """``/courses`` + ``path`` in the slash spelling a real page answers to, else ``None``.

    ``path`` is tried as received first, then with the trailing slash flipped, because the
    adopted URLconf mixes both (``leaderboard`` has none, ``register/<campaign>/`` has one).
    """

    stripped = path.rstrip("/")
    for candidate in (f"/courses/{path}", f"/courses/{stripped}", f"/courses/{stripped}/"):
        try:
            match = resolve(candidate)
        except Resolver404:
            continue
        if match.url_name in CATCH_ALL_ROUTES:
            continue
        identifier = match.kwargs.get("cohort_identifier")
        if (
            identifier is not None
            and (str(match.kwargs.get("course_slug")), str(identifier)) not in slug_map().pairs
        ):
            continue
        return candidate
    return None


def _replace_segment_after(path: str, marker: str, old_value: str, new_value: str) -> str:
    parts = path.split("/")
    for idx in range(len(parts) - 1):
        if parts[idx] == marker and parts[idx + 1] == old_value:
            parts[idx + 1] = new_value
            break
    return "/".join(parts)


@csrf_exempt
@require_http_methods(["GET", "HEAD", "POST"])
def legacy_cmp_redirect(request: HttpRequest, **route_kwargs: object) -> HttpResponse:
    """Answer one of the exact CMP root URL shapes built by :func:`legacy_cmp_url_patterns`."""

    if (
        getattr(request.resolver_match, "url_name", None) == "legacy-registration_campaign"
        and "campaign_slug" in route_kwargs
    ):
        # ``/register/<campaign>/``: straight to the course page, tracking
        # included (intake 59a84e14); anything else keeps the hop below.
        from courses.views.registration import legacy_registration_redirect

        one_hop = legacy_registration_redirect(request, str(route_kwargs["campaign_slug"]))
        if one_hop is not None:
            return one_hop

    path_info = request.path_info.lstrip("/")
    course_slug = route_kwargs.get("course_slug")
    cohort_identifier = route_kwargs.get("cohort_identifier")
    # ``(course slug, identifier)`` from the slug map; the row itself is read
    # only when a homework, project or gallery target needs it (intake 14588913).
    cohort_key: tuple[str, str] | None = None

    if course_slug is not None:
        course_slug_str = str(course_slug)
        if cohort_identifier is not None:
            canonical_family = LEGACY_COURSE_SLUG_ALIASES.get(course_slug_str, course_slug_str)
            pair = (canonical_family, str(cohort_identifier))
            if pair not in slug_map().pairs:
                raise Http404("No course matches the given query.")
            cohort_key = pair
            if course_slug_str != canonical_family:
                path_info = f"{canonical_family}/{path_info.split('/', 1)[1]}"
        else:
            cohort_key = slug_map().cohorts.get(course_slug_str)
            if cohort_key is None and course_slug_str in LEGACY_COHORT_SLUG_ALIASES:
                cohort_key = slug_map().cohorts.get(LEGACY_COHORT_SLUG_ALIASES[course_slug_str])
                if cohort_key is not None:
                    tail = path_info.split("/", 1)[1]
                    path_info = f"{cohort_key[0]}/{cohort_key[1]}/{tail}"
            if cohort_key is None:
                canonical_family = LEGACY_COURSE_SLUG_ALIASES.get(course_slug_str, course_slug_str)
                if canonical_family not in slug_map().courses:
                    raise Http404("No course matches the given query.")
                if course_slug_str != canonical_family:
                    tail = path_info.split("/", 1)[1]
                    path_info = f"{canonical_family}/{tail}"

    homework_slug = route_kwargs.get("homework_slug")
    project_slug = route_kwargs.get("project_slug")
    # A cohort's projects live on its course's one gallery, filtered to it.
    projects_of_cohort = cohort_key is not None and path_info.rstrip("/").endswith("/projects")
    needs_row = cohort_key is not None and (
        homework_slug is not None or project_slug is not None or projects_of_cohort
    )
    cohort: Cohort | None = None
    if needs_row and cohort_key is not None:
        cohort = _load_cohort(cohort_key)
        if cohort is None:  # Removed since the map was read.
            raise Http404("No course matches the given query.")

    if cohort is not None:
        if homework_slug is not None:
            hw_slug_str = str(homework_slug)
            if not Homework.objects.filter(course=cohort, slug=hw_slug_str).exists():
                mapped_hw = LEGACY_HOMEWORK_SLUG_ALIASES.get((cohort.course.slug, hw_slug_str))
                if mapped_hw and Homework.objects.filter(course=cohort, slug=mapped_hw).exists():
                    path_info = _replace_segment_after(
                        path_info, "homework", hw_slug_str, mapped_hw
                    )
                elif Homework.objects.filter(course=cohort).exists():
                    raise Http404("No homework matches the given query.")

        if project_slug is not None:
            proj_slug_str = str(project_slug)
            if not Project.objects.filter(course=cohort, slug=proj_slug_str).exists():
                mapped_proj = LEGACY_PROJECT_SLUG_ALIASES.get((cohort.course.slug, proj_slug_str))
                if mapped_proj and Project.objects.filter(course=cohort, slug=mapped_proj).exists():
                    path_info = _replace_segment_after(
                        path_info, "project", proj_slug_str, mapped_proj
                    )
                elif Project.objects.filter(course=cohort).exists():
                    raise Http404("No project matches the given query.")

    target = _page_behind_courses_prefix(path_info)
    if target is None and not projects_of_cohort:
        raise Http404("No page matches the given query.")

    if (
        request.method in {"GET", "HEAD"}
        and cohort_key is not None
        and (projects_of_cohort or resolve(target).url_name == "family_projects")
    ):
        if cohort is None:
            cohort = _load_cohort(cohort_key)
        if cohort is None or not (cohort.visible and cohort.course.visible):
            raise Http404("No course matches the given query.")
        from courses.views.site_project_gallery import gallery_path

        target = gallery_path(cohort=cohort)

    if target is None:
        raise Http404("No page matches the given query.")
    if request.method in {"GET", "HEAD"} and cohort is not None:
        target = _canonical_homework_target(cohort, target)
    return _legacy_redirect(request, target)


def _canonical_homework_target(cohort: Cohort, target: str) -> str:
    """The canonical cohort homework URL for an edition-slug homework target.

    ``/courses/<slug>-<year>/homework/<slug>`` itself now moves permanently to
    ``/courses/<family>/<cohort>/homework/<slug>`` (intake 2a615bbd), so an old
    CMP link goes there in one hop rather than two.
    """

    match = resolve(target.split("?", 1)[0])
    if match.url_name not in {"homework", "homework_step"} or cohort.course_id is None:
        return target
    homework_slug = str(match.kwargs.get("homework_slug", ""))
    if not Homework.objects.filter(course=cohort, slug=homework_slug).exists():
        return target
    from courses.views.url_utils import cohort_url

    return cohort_url(cohort, "cohort_homework", homework_slug=homework_slug)


def legacy_cmp_url_patterns(course_patterns: Iterable[URLPattern]) -> list[URLPattern]:
    """The CMP root URLs, one exact pattern per real CMP page and nothing broader.

    Each pattern is the adopted course URLconf's own, mounted at the root instead of ``/courses/``:
    ``<slug>/leaderboard``, ``<slug>/<id>/homework/<slug>``, ``register/<campaign>/``,
    ``wrapped/<year>/`` and so on.  A free-form ``<slug>/<path>`` catch-all would capture reserved
    prefixes (``/studio/...``, ``/api/...``) and the test-only fixture paths the site must never
    mount, so only shapes with a literal page word after the course part are taken, and the
    catch-all routes (a bare cohort, module or lesson) are not.
    """

    patterns: list[URLPattern] = []
    for pattern in course_patterns:
        route = str(pattern.pattern)
        if (
            pattern.name is None
            or pattern.name in CATCH_ALL_ROUTES
            or pattern.name == "course_list"
        ):
            continue
        if not route.startswith(("register/", "wrapped/")):
            tail = route.removeprefix("<slug:course_slug>/")
            if tail == route:
                continue
            tail = tail.removeprefix("<slug:cohort_identifier>/")
            if not tail or tail.startswith("<"):
                continue
        patterns.append(path(route, legacy_cmp_redirect, name=f"legacy-{pattern.name}"))
    return patterns
