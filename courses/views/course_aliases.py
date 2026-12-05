from collections.abc import Iterable
from urllib.parse import urlsplit

from django.conf import settings
from django.http import Http404, HttpRequest, HttpResponse, HttpResponsePermanentRedirect
from django.urls import Resolver404, URLPattern, path, resolve, reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_safe

from content.public_views import permanent_public_redirect
from courses.models import Cohort, Course, SharedLesson, SharedModule
from courses.views.url_utils import canonical_cohort_url_kwargs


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
    return HttpResponsePermanentRedirect(target)


@require_safe
def legacy_course_redirect(request: HttpRequest, course_slug: str) -> HttpResponse:
    """Answer the one-segment slashed course alias.

    The route this view serves is ``<slug:course_slug>/``, so two different
    shapes reach it:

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

    cohort = Cohort.objects.filter(slug=course_slug).first()
    if cohort is not None:
        return _permanent_redirect(
            request, reverse("cohort", kwargs=canonical_cohort_url_kwargs(cohort))
        )

    if Course.objects.filter(slug=course_slug, visible=True).exists():
        return _permanent_redirect(
            request, reverse("course_family", kwargs={"course_slug": course_slug})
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
        target = f"{target}?{query}"
    if _on_the_legacy_courses_host(request):
        target = settings.ACCOUNT_CANONICAL_ORIGIN.rstrip("/") + target
    if request.method in {"GET", "HEAD"}:
        return HttpResponsePermanentRedirect(target)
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
            and not Cohort.objects.filter(
                course__slug=match.kwargs.get("course_slug"), identifier=identifier
            ).exists()
        ):
            continue
        return candidate
    return None


@csrf_exempt
@require_http_methods(["GET", "HEAD", "POST"])
def legacy_cmp_redirect(request: HttpRequest, **route_kwargs: object) -> HttpResponse:
    """Answer one of the exact CMP root URL shapes built by :func:`legacy_cmp_url_patterns`."""

    course_slug = route_kwargs.get("course_slug")
    if course_slug is not None and not (
        Cohort.objects.filter(slug=course_slug).exists()
        or Course.objects.filter(slug=course_slug).exists()
    ):
        raise Http404("No course matches the given query.")
    target = _page_behind_courses_prefix(request.path_info.lstrip("/"))
    if target is None:
        raise Http404("No page matches the given query.")
    return _legacy_redirect(request, target)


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
