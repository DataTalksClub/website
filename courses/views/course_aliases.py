import os
from collections.abc import Iterable
from dataclasses import dataclass, field
from urllib.parse import urlencode, urlsplit

from django.conf import settings
from django.db import connection
from django.http import Http404, HttpRequest, HttpResponse, HttpResponsePermanentRedirect
from django.urls import Resolver404, URLPattern, path, resolve, reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_safe

from content.public_views import permanent_public_redirect
from core import ttl_cache
from core.cache_policy import PUBLIC_SHORT_CACHE_CONTROL
from core.ttl_cache import MonotonicTTLCache, SharedTTLCache
from courses.models import (
    Cohort,
    Course,
    Enrollment,
    Homework,
    Project,
    SharedLesson,
    SharedModule,
)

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
    # The repository's name, cited by answer engines as /courses/data-engineering-zoomcamp/.
    "data-engineering-zoomcamp": "de-zoomcamp",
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
    """Every cohort, course, homework and project slug the legacy redirects consult.

    The aliases are answered from this two-tier map (process-local
    ``MonotonicTTLCache`` backed by ``SharedTTLCache``), so a repeat redirect
    runs no database statement on any worker.  ``cohorts`` maps ``Cohort.slug``
    to ``(course slug, cohort identifier)``; ``pairs`` holds those pairs;
    ``courses`` maps ``Course.slug`` to ``Course.visible``; ``cohort_visible``
    records whether both the cohort and its family are visible; ``homeworks``
    and ``projects`` hold each cohort's assignment slugs.
    """

    cohorts: dict[str, tuple[str, str]]
    pairs: frozenset[tuple[str, str]]
    courses: dict[str, bool]
    cohort_visible: dict[tuple[str, str], bool] = field(default_factory=dict)
    homeworks: dict[tuple[str, str], frozenset[str]] = field(default_factory=dict)
    projects: dict[tuple[str, str], frozenset[str]] = field(default_factory=dict)


#: A renamed slug redirects correctly within this many seconds in every worker
#: (at once when saved through Django: model writes clear both tiers).
SLUG_MAP_TTL_SECONDS = 600.0

_SLUG_MAP_LABELS = frozenset(
    {"courses.cohort", "courses.course", "courses.homework", "courses.project"}
)

_SLUG_MAP: MonotonicTTLCache[tuple[str, ...], _SlugMap] = MonotonicTTLCache(
    ttl_seconds=SLUG_MAP_TTL_SECONDS,
    invalidated_by_labels=_SLUG_MAP_LABELS,
)
_SHARED_SLUG_MAP: SharedTTLCache[tuple[str, ...], tuple[int, float, _SlugMap]] = SharedTTLCache(
    "courses.legacy_slug_map",
    ttl_seconds=SLUG_MAP_TTL_SECONDS,
    invalidated_by_labels=_SLUG_MAP_LABELS,
)

_LEGACY_ENROLLMENT_LABELS = frozenset({"courses.enrollment", "courses.cohort", "courses.course"})

_COHORT_ENROLLMENT_IDS: MonotonicTTLCache[
    tuple[tuple[str, str], tuple[str, ...]], frozenset[int]
] = MonotonicTTLCache(
    ttl_seconds=SLUG_MAP_TTL_SECONDS,
    invalidated_by_labels=_LEGACY_ENROLLMENT_LABELS,
)
_SHARED_COHORT_ENROLLMENT_IDS: SharedTTLCache[
    tuple[tuple[str, str], tuple[str, ...]], tuple[int, float, frozenset[int]]
] = SharedTTLCache(
    "courses.legacy_cohort_enrollment_ids",
    ttl_seconds=SLUG_MAP_TTL_SECONDS,
    invalidated_by_labels=_LEGACY_ENROLLMENT_LABELS,
)


def _savepoint_scope() -> tuple[str, ...]:
    savepoints = getattr(connection, "savepoint_ids", None)
    return tuple(savepoints) if savepoints else ()


def _two_tier_read[K, V](
    local_cache: MonotonicTTLCache[K, V],
    shared_cache: SharedTTLCache[K, tuple[int, float, V]],
    key: K,
    compute: object,
) -> V:
    """Read from process-local ``MonotonicTTLCache``, falling back to ``SharedTTLCache``.

    Stamps entries built in this process with ``ttl_cache._monotonic()`` so
    monotonic clock advances (including test clock patches) expire the shared
    entry on the building worker as well as the local copy, while other workers
    share the built value from Redis without hitting Postgres.
    """

    with local_cache._lock:
        local_entry = local_cache._entries.get(key)
    now_mono = ttl_cache._monotonic()
    if local_entry is not None and now_mono < local_entry[0]:
        return local_entry[1]

    pid = os.getpid()
    computed_fresh = False

    def _build_stamped() -> tuple[int, float, V]:
        nonlocal computed_fresh
        computed_fresh = True
        return (pid, ttl_cache._monotonic(), compute())  # type: ignore[operator]

    built_pid, built_mono, value = shared_cache.get_or_compute(key, _build_stamped)
    if not computed_fresh and built_pid == pid:
        age = now_mono - built_mono
        if age < 0 or age >= SLUG_MAP_TTL_SECONDS:
            value = compute()  # type: ignore[operator]
            now_mono = ttl_cache._monotonic()
            backend = shared_cache._backend()
            generation = backend.get(shared_cache._generation_key()) or ""
            backend.set(
                shared_cache._entry_key(key),
                (generation, repr(key), (pid, now_mono, value)),
                shared_cache.ttl_seconds,
            )
            built_mono = now_mono

    remaining = (
        SLUG_MAP_TTL_SECONDS - max(0.0, now_mono - built_mono)
        if built_pid == pid
        else SLUG_MAP_TTL_SECONDS
    )
    if remaining > 0:
        with local_cache._lock:
            local_cache._entries[key] = (now_mono + min(SLUG_MAP_TTL_SECONDS, remaining), value)
    return value


def _build_slug_map() -> _SlugMap:
    cohorts: dict[str, tuple[str, str]] = {}
    pairs: set[tuple[str, str]] = set()
    cohort_visible: dict[tuple[str, str], bool] = {}
    pair_by_cohort_id: dict[int, tuple[str, str]] = {}
    for (
        cohort_id,
        slug,
        course_slug,
        identifier,
        visible,
        course_visible,
    ) in Cohort.objects.values_list(
        "id", "slug", "course__slug", "identifier", "visible", "course__visible"
    ):
        pair = (str(course_slug or ""), str(identifier))
        pairs.add(pair)
        pair_by_cohort_id[int(cohort_id)] = pair
        cohort_visible[pair] = bool(visible and course_visible)
        if slug:
            cohorts.setdefault(str(slug), pair)
    courses = {
        str(slug): bool(visible) for slug, visible in Course.objects.values_list("slug", "visible")
    }
    hw_by_pair: dict[tuple[str, str], set[str]] = {}
    for cohort_id, hw_slug in Homework.objects.values_list("course_id", "slug"):
        mapped_pair = pair_by_cohort_id.get(int(cohort_id))
        if mapped_pair is not None and hw_slug:
            hw_by_pair.setdefault(mapped_pair, set()).add(str(hw_slug))
    proj_by_pair: dict[tuple[str, str], set[str]] = {}
    for cohort_id, proj_slug in Project.objects.values_list("course_id", "slug"):
        mapped_pair = pair_by_cohort_id.get(int(cohort_id))
        if mapped_pair is not None and proj_slug:
            proj_by_pair.setdefault(mapped_pair, set()).add(str(proj_slug))
    return _SlugMap(
        cohorts=cohorts,
        pairs=frozenset(pairs),
        courses=courses,
        cohort_visible=cohort_visible,
        homeworks={pair: frozenset(slugs) for pair, slugs in hw_by_pair.items()},
        projects={pair: frozenset(slugs) for pair, slugs in proj_by_pair.items()},
    )


def slug_map() -> _SlugMap:
    return _two_tier_read(_SLUG_MAP, _SHARED_SLUG_MAP, _savepoint_scope(), _build_slug_map)


def _cohort_enrollment_ids(pair: tuple[str, str]) -> frozenset[int]:
    return _two_tier_read(
        _COHORT_ENROLLMENT_IDS,
        _SHARED_COHORT_ENROLLMENT_IDS,
        (pair, _savepoint_scope()),
        lambda: frozenset(
            int(pk)
            for pk in Enrollment.objects.filter(
                course__course__slug=pair[0],
                course__identifier=pair[1],
            ).values_list("id", flat=True)
        ),
    )


def _cohort_by_slug(slug: str) -> tuple[str, str] | None:
    """``(course slug, identifier)`` of the cohort a legacy edition slug names."""

    known = slug_map().cohorts
    pair = known.get(slug)
    if pair is None and slug in LEGACY_COHORT_SLUG_ALIASES:
        pair = known.get(LEGACY_COHORT_SLUG_ALIASES[slug])
    return pair


def legacy_leaderboard_breakdown_redirect(
    request: HttpRequest,
    course_slug: str,
    enrollment_id: int,
) -> HttpResponse | None:
    """Redirect legacy ``/courses/<edition-slug>/leaderboard/<id>/`` GETs without per-hit SQL.

    Uses the two-tier ``slug_map()`` and per-cohort enrollment ID set so repeat
    anonymous hits (both 301 redirects to canonical
    ``/courses/<family>/<cohort>/leaderboard/<id>/`` and 404s for unknown slugs
    or enrollment IDs) execute zero database queries.
    """

    if request.method not in {"GET", "HEAD"}:
        return None
    pair = _cohort_by_slug(course_slug)
    if pair is None:
        raise Http404("No Enrollment matches the given query.")
    if not pair[0]:
        return None
    if int(enrollment_id) not in _cohort_enrollment_ids(pair):
        raise Http404("No Enrollment matches the given query.")
    destination = reverse(
        "cohort_leaderboard_score_breakdown",
        kwargs={
            "course_slug": pair[0],
            "cohort_identifier": pair[1],
            "enrollment_id": int(enrollment_id),
        },
    )
    query = request.META.get("QUERY_STRING", "")
    if query:
        destination = f"{destination}?{query}"
    if _on_the_legacy_courses_host(request):
        destination = settings.ACCOUNT_CANONICAL_ORIGIN.rstrip("/") + destination
    return HttpResponsePermanentRedirect(destination)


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

    smap = slug_map()
    course_visible = smap.courses.get(course_slug)
    if course_visible is None:
        raise Http404("No course matches the given query.")
    names_page = (course_slug, page_slug) in smap.pairs or (
        course_visible
        and SharedModule.objects.filter(
            curriculum__course__slug=course_slug, slug=page_slug, published=True
        ).exists()
    )
    if not names_page:
        raise Http404("No cohort or shared module matches the given query.")
    return permanent_public_redirect(
        request,
        target=reverse(
            "cohort", kwargs={"course_slug": course_slug, "cohort_identifier": page_slug}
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


def _require_cohort_project(course_slug: str, cohort_identifier: str, project_slug: str) -> None:
    """Refuse a hop unless the cohort and its project are real: no target is inferred."""
    smap = slug_map()
    pair = (course_slug, cohort_identifier)
    if pair not in smap.pairs:
        raise Http404("No course matches the given query.")
    if project_slug not in smap.projects.get(pair, frozenset()):
        raise Http404("No project matches the given query.")


@require_safe
def project_review_slash_redirect(
    request: HttpRequest,
    course_slug: str,
    cohort_identifier: str,
    project_slug: str,
    review_id: int,
) -> HttpResponse:
    """Answer ``.../project/<slug>/eval/<review id>/``, the slashed spelling of an evaluation form.

    The peer-evaluation list linked that spelling from 2026-12-13 to 2026-12-15 while
    ``cohort_projects_eval_submit`` is slashless, so history, open tabs and copied links carry
    it.  The review itself is not looked up: the canonical view answers it -- sign-in for an
    anonymous visitor, 404 for an unknown review -- exactly as it does at its own address, so
    the hop tells nothing about a review.
    """
    _require_cohort_project(course_slug, cohort_identifier, project_slug)
    return permanent_public_redirect(
        request,
        target=reverse(
            "cohort_projects_eval_submit",
            kwargs={
                "course_slug": course_slug,
                "cohort_identifier": cohort_identifier,
                "project_slug": project_slug,
                "review_id": review_id,
            },
        ),
    )


@require_http_methods(["GET", "HEAD", "POST"])
def project_review_add_slash_redirect(
    request: HttpRequest,
    course_slug: str,
    cohort_identifier: str,
    project_slug: str,
    submission_id: int,
) -> HttpResponse:
    """Answer ``.../eval/add/<submission id>/``, the slashed spelling of the add-review action.

    The submission list rendered its "Review" form with that action in the same days.  A form
    still open in a tab posts here, and a 301 would turn that POST into a GET and drop it, so
    a POST is answered with 308, which keeps the method and body (the token in the form still
    validates: it was issued by this host).  A GET or HEAD takes the one public permanent hop.
    """
    _require_cohort_project(course_slug, cohort_identifier, project_slug)
    target = reverse(
        "cohort_projects_eval_add",
        kwargs={
            "course_slug": course_slug,
            "cohort_identifier": cohort_identifier,
            "project_slug": project_slug,
            "submission_id": submission_id,
        },
    )
    if request.method == "POST":
        query = request.META.get("QUERY_STRING", "")
        response = HttpResponsePermanentRedirect(f"{target}?{query}" if query else target)
        response.status_code = 308
        return response
    return permanent_public_redirect(request, target=target)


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

    Try the canonical page spelling first, then the slashed operational routes
    such as ``register/<campaign>/``.
    """

    stripped = path.rstrip("/")
    for candidate in (f"/courses/{stripped}", f"/courses/{stripped}/"):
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
def legacy_cmp_redirect(
    request: HttpRequest, *, require_destination: bool = False, **route_kwargs: object
) -> HttpResponse:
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
    smap = slug_map()
    cohort_key: tuple[str, str] | None = None

    if course_slug is not None:
        course_slug_str = str(course_slug)
        if cohort_identifier is not None:
            canonical_family = LEGACY_COURSE_SLUG_ALIASES.get(course_slug_str, course_slug_str)
            pair = (canonical_family, str(cohort_identifier))
            if pair not in smap.pairs:
                raise Http404("No course matches the given query.")
            cohort_key = pair
            if course_slug_str != canonical_family:
                path_info = f"{canonical_family}/{path_info.split('/', 1)[1]}"
        else:
            cohort_key = smap.cohorts.get(course_slug_str)
            if cohort_key is None and course_slug_str in LEGACY_COHORT_SLUG_ALIASES:
                cohort_key = smap.cohorts.get(LEGACY_COHORT_SLUG_ALIASES[course_slug_str])
                if cohort_key is not None:
                    tail = path_info.split("/", 1)[1]
                    path_info = f"{cohort_key[0]}/{cohort_key[1]}/{tail}"
            if cohort_key is None:
                canonical_family = LEGACY_COURSE_SLUG_ALIASES.get(course_slug_str, course_slug_str)
                if canonical_family not in smap.courses:
                    raise Http404("No course matches the given query.")
                if course_slug_str != canonical_family:
                    tail = path_info.split("/", 1)[1]
                    path_info = f"{canonical_family}/{tail}"

    homework_slug = route_kwargs.get("homework_slug")
    project_slug = route_kwargs.get("project_slug")
    # A cohort's projects live on its course's one gallery, filtered to it.
    projects_of_cohort = cohort_key is not None and path_info.rstrip("/").endswith("/projects")

    if cohort_key is not None:
        if require_destination and not smap.cohort_visible.get(cohort_key, False):
            raise Http404("No course matches the given query.")
        if homework_slug is not None:
            hw_slug_str = str(homework_slug)
            cohort_homeworks = smap.homeworks.get(cohort_key, frozenset())
            if hw_slug_str not in cohort_homeworks:
                mapped_hw = LEGACY_HOMEWORK_SLUG_ALIASES.get((cohort_key[0], hw_slug_str))
                if mapped_hw and mapped_hw in cohort_homeworks:
                    path_info = _replace_segment_after(
                        path_info, "homework", hw_slug_str, mapped_hw
                    )
                elif cohort_homeworks or require_destination:
                    raise Http404("No homework matches the given query.")

        if project_slug is not None:
            proj_slug_str = str(project_slug)
            cohort_projects = smap.projects.get(cohort_key, frozenset())
            if proj_slug_str not in cohort_projects:
                mapped_proj = LEGACY_PROJECT_SLUG_ALIASES.get((cohort_key[0], proj_slug_str))
                if mapped_proj and mapped_proj in cohort_projects:
                    path_info = _replace_segment_after(
                        path_info, "project", proj_slug_str, mapped_proj
                    )
                elif cohort_projects or require_destination:
                    raise Http404("No project matches the given query.")

    target = _page_behind_courses_prefix(path_info)
    if target is None and not projects_of_cohort:
        raise Http404("No page matches the given query.")

    if (
        request.method in {"GET", "HEAD"}
        and cohort_key is not None
        and (projects_of_cohort or resolve(target).url_name == "family_projects")
    ):
        if not smap.cohort_visible.get(cohort_key, False):
            raise Http404("No course matches the given query.")
        gallery_query = urlencode({"course": cohort_key[0], "cohort": cohort_key[1]})
        target = f"{reverse('all_projects')}?{gallery_query}"

    if target is None:
        raise Http404("No page matches the given query.")
    if request.method in {"GET", "HEAD"} and cohort_key is not None:
        target = _canonical_homework_target_for_pair(cohort_key, target, smap)
    return _legacy_redirect(request, target)


def _canonical_homework_target_for_pair(
    cohort_key: tuple[str, str],
    target: str,
    smap: _SlugMap,
) -> str:
    """The canonical cohort homework URL for an edition-slug homework target.

    ``/courses/<slug>-<year>/homework/<slug>`` itself now moves permanently to
    ``/courses/<family>/<cohort>/homework/<slug>`` (intake 2a615bbd), so an old
    CMP link goes there in one hop rather than two.
    """

    match = resolve(target.split("?", 1)[0])
    if match.url_name not in {"homework", "homework_step"} or not cohort_key[0]:
        return target
    homework_slug = str(match.kwargs.get("homework_slug", ""))
    if homework_slug not in smap.homeworks.get(cohort_key, frozenset()):
        return target
    return reverse(
        "cohort_homework",
        kwargs={
            "course_slug": cohort_key[0],
            "cohort_identifier": cohort_key[1],
            "homework_slug": homework_slug,
        },
    )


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
