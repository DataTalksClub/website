from __future__ import annotations

import hashlib
import json
import threading
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.http import (
    FileResponse,
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseNotAllowed,
    HttpResponsePermanentRedirect,
    JsonResponse,
)
from django.shortcuts import render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.cache import patch_vary_headers
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.views.decorators.http import require_safe

from core.breadcrumbs import trail
from core.runtime_config import get_str_setting
from core.ttl_cache import MonotonicTTLCache

from . import catalogue
from .docs_presentation import (
    docs_body_without_primary_heading,
    docs_curriculum,
    docs_guide_sequence,
    docs_home_intro,
    docs_hub,
    docs_meta_description,
    docs_meta_title,
    docs_rail,
    docs_search_results,
    docs_sibling_family_pages,
)
from .docs_reader import (
    DOCS_ROOT_PATH,
    docs_asset_path,
    docs_breadcrumbs,
    docs_navigation_tree,
    docs_parent,
    docs_sequential_navigation,
)
from .docs_reader import (
    docs_page as published_docs_page,
)
from .faq_data import (
    family_slug_for_faq_course,
    faq_asset_content_type,
    faq_asset_path,
    faq_courses,
    faq_questions,
    faq_sync_stamp,
    rendered_faq_sections,
)
from .faq_data import (
    faq_course as faq_course_data,
)
from .legacy_redirects import docs_retired_target
from .topic_reading import articles_citing, topic_reading
from .tour_content import tour_page

#: Route, not content: the page's own address is owned by the URL configuration,
#: while everything the page says comes from its synced ``slack_page`` row.
SLACK_PUBLIC_PATH = "/slack"

# Older documentation links can still point directly at the archived site theme.
DOCS_ARCHIVE_ASSETS = frozenset(
    {
        "css/just-the-docs-dark.css",
        "css/just-the-docs-default.css",
        "css/just-the-docs-head-nav.css",
        "css/just-the-docs-light.css",
        "js/just-the-docs.js",
        "js/search-data.json",
    }
)


def _canonical(path: str) -> str:
    return f"https://datatalks.club{path}"


def _render(
    request: HttpRequest,
    template_name: str,
    *,
    path: str,
    title: str,
    description: str,
    context: dict[str, Any] | None = None,
) -> HttpResponse:
    page_context = {
        "canonical_url": _canonical(path),
        "seo_title": title,
        "seo_description": description,
        **(context or {}),
    }
    return render(request, template_name, page_context)


@require_safe
def docs_home(request: HttpRequest) -> HttpResponse:
    document = published_docs_page(DOCS_ROOT_PATH)
    if document is None:
        raise Http404("Documentation home is unavailable.")
    rendered, headings = _stored_html(document)
    navigation = docs_navigation_tree()
    heading_id, rendered_body = docs_body_without_primary_heading(rendered)
    # `q` is the search mode switch, the same contract the wiki hub uses: a query
    # replaces the catalogue with in-process search results on the same `/docs/`
    # path rather than a separate route.
    query = request.GET.get("q", "").strip()[:200]
    context: dict[str, Any] = {
        "docs": document,
        "docs_heading_id": heading_id,
        "docs_heading_title": headings[0]["title"] if headings else document["title"],
        "docs_html": rendered_body,
        "docs_intro": docs_home_intro(rendered_body),
        "docs_headings": headings,
        "docs_total_pages": len(navigation.documents),
        "docs_query": query,
        "primary_navigation_current": "docs",
    }
    if "q" in request.GET:
        context["docs_results"] = docs_search_results(query)
    else:
        context["docs_hub"] = docs_hub(navigation)
    return _render(
        request,
        "review/docs_home.html",
        path="/docs/",
        title="Documentation — DataTalks.Club",
        description=document.get("description")
        or "Guides for DataTalks.Club courses and community learning.",
        context=context,
    )


def _stored_html(document: dict[str, Any]) -> tuple[str, tuple[dict[str, Any], ...]]:
    """The page's rendered HTML and headings, both stored by the sync.

    The documentation pipeline (``content.docs_rendering``) runs once per sync,
    not once per request: the page carries the HTML it produced, and the heading
    metadata the table of contents reads travels in the page's record.
    """

    return str(document.get("body_html") or ""), tuple(document.get("headings") or ())


def _docs_detail_context(
    document: dict[str, Any], rendered: str, headings: tuple[dict[str, Any], ...]
) -> dict[str, Any]:
    previous, following = docs_sequential_navigation(document)
    public_path = str(document["public_path"])
    navigation = docs_navigation_tree()
    heading_id, rendered_body = docs_body_without_primary_heading(rendered)
    guide_previous, guide_following = docs_guide_sequence(navigation, public_path)
    # The page's own sections, for the "on this page" list: the h1 is the title
    # above the article, not one of the places inside it.
    sections = tuple(heading for heading in headings if int(heading["level"]) > 1)
    return {
        "docs": document,
        "docs_heading_id": heading_id,
        "docs_heading_title": headings[0]["title"] if headings else document["title"],
        "docs_html": rendered_body,
        "docs_headings": headings,
        "docs_sections": sections,
        "docs_total_pages": len(navigation.documents),
        # The read model answers in its own dict shape; the page draws the site's
        # one trail, so the levels are turned into a core.breadcrumbs.Trail here
        # rather than the template hand-writing nav/ol/li markup of its own.  The
        # document itself is the last level: a Docs page's h1 is the heading the
        # source file wrote, which is not always the navigation title.
        "docs_trail": trail(
            *(
                (str(item["title"]), str(item["public_path"]))
                for item in docs_breadcrumbs(document)
            ),
            (str(document["title"]), public_path),
        ),
        "docs_rail": docs_rail(navigation, public_path),
        "docs_siblings": docs_sibling_family_pages(navigation, public_path),
        "docs_curriculum": docs_curriculum(rendered_body)
        if public_path.endswith("/curriculum/")
        else None,
        "docs_parent": docs_parent(document),
        # The blog guides that link this page: the docs source cannot link back
        # to every article that sends readers here.
        "docs_guides": topic_reading(articles_citing(public_path)).articles,
        "docs_previous": previous,
        "docs_next": following,
        "docs_guide_previous": guide_previous,
        "docs_guide_next": guide_following,
        "primary_navigation_current": "docs",
    }


@require_safe
def docs_page(request: HttpRequest, doc_path: str) -> HttpResponse:
    public_path = f"/docs/{doc_path.lstrip('/')}"
    if not public_path.endswith("/"):
        public_path += "/"
    document = published_docs_page(public_path)
    if document is None:
        retired = docs_retired_target(doc_path)
        if retired is not None:
            return HttpResponsePermanentRedirect(retired)
        raise Http404("Documentation page is unavailable.")
    rendered, headings = _stored_html(document)
    _heading_id, rendered_body = docs_body_without_primary_heading(rendered)
    return _render(
        request,
        "review/docs_detail.html",
        path=document["public_path"],
        title=docs_meta_title(document),
        description=docs_meta_description(document, rendered_body),
        context=_docs_detail_context(document, rendered, headings),
    )


@require_safe
def docs_asset(request: HttpRequest, asset: str) -> FileResponse | HttpResponsePermanentRedirect:
    resolved = docs_asset_path(asset)
    if resolved is None:
        if asset in DOCS_ARCHIVE_ASSETS:
            return HttpResponsePermanentRedirect(
                f"https://datatalksclub.github.io/docs/assets/{asset}"
            )
        raise Http404("Documentation asset is unavailable.")
    path, content_type = resolved
    response = FileResponse(path.open("rb"), content_type=content_type)
    response["Cache-Control"] = "public, max-age=86400"
    return response


@require_safe
def faq_home(request: HttpRequest) -> HttpResponse:
    courses = faq_courses()
    return _render(
        request,
        "review/faq_home.html",
        path="/faq/",
        title="Frequently Asked Questions — DataTalks.Club",
        description="Answers to common questions about DataTalks.Club courses.",
        context={
            "faq_courses": courses,
            "primary_navigation_current": "faq",
        },
    )


def _faq_sections(course: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    return rendered_faq_sections(course["slug"])


def _faq_breadcrumb_data(course: dict[str, Any]) -> str:
    """The page's breadcrumb trail.

    The FAQPage node is written by the FAQ block (core/_faq.html, via
    `faq_structured_data`) from the same questions the page draws.
    """

    canonical = _canonical(course["public_path"])
    graph = [
        {
            "@type": "BreadcrumbList",
            "itemListElement": [
                {
                    "@type": "ListItem",
                    "position": 1,
                    "name": "Home",
                    "item": _canonical("/"),
                },
                {
                    "@type": "ListItem",
                    "position": 2,
                    "name": "FAQ",
                    "item": _canonical("/faq/"),
                },
                {
                    "@type": "ListItem",
                    "position": 3,
                    "name": course["name"],
                    "item": canonical,
                },
            ],
        },
    ]
    return json.dumps(
        {"@context": "https://schema.org", "@graph": graph}, ensure_ascii=False
    ).replace("<", "\\u003c")


_FAQ_DETAIL_BODY_CACHE_TTL_SECONDS = 60 * 60 * 24
_FAQ_DETAIL_LOCAL_CACHE_MAX_ENTRIES = 32
_FAQ_DETAIL_LOCAL_LOCK = threading.Lock()
_FAQ_DETAIL_LOCAL_CACHE: dict[tuple[tuple[int, str], str, str], dict[str, Any]] = {}
_FAQ_COURSE_FAMILY_URL_CACHE: MonotonicTTLCache[str, str] = MonotonicTTLCache(
    ttl_seconds=60.0,
    invalidated_by_labels=frozenset({"courses.course"}),
)


def _clear_faq_detail_local_cache() -> None:
    """Clear the per-process FAQ detail body cache (used by tests)."""

    with _FAQ_DETAIL_LOCAL_LOCK:
        _FAQ_DETAIL_LOCAL_CACHE.clear()


def _faq_detail_cache_key(
    stamp: tuple[int, str],
    course_slug: str,
    canonical_origin: str,
) -> str:
    # The body is rendered HTML, so it is only as fresh as the templates that
    # drew it: the release is part of the key, and a deploy that changes the
    # FAQ markup (core/_faq.html) never serves yesterday's body for a day.
    release = settings.RUNTIME_IDENTITY.source_sha or settings.RUNTIME_IDENTITY.version
    digest = hashlib.sha256(
        f"{stamp[0]}:{stamp[1]}:{canonical_origin}:{release}".encode()
    ).hexdigest()[:16]
    # The key names the sync stamp, not the renderer, so a change to how answers
    # render (v2: core.markdown_fences) bumps the version to retire stored bodies.
    return f"faq:detail-body:v2:{course_slug}:{digest}"


def _faq_detail_payload(
    stamp: tuple[int, str],
    course_slug: str,
    canonical_origin: str,
) -> dict[str, Any] | None:
    """Return cached course metadata and rendered body fragment for one FAQ course.

    Two tiers avoid re-rendering 400-question templates and re-parsing Markdown
    across Gunicorn workers:
    1. Per-process memory cache keyed by ``(stamp, course_slug, canonical_origin)``.
    2. Shared Django cache (Redis in production) so a cold worker after restart
       reads the pre-rendered body fragment directly instead of loading all FAQ
       JSONB rows and re-running Mistune + Bleach + 400 template iterations.
    """

    local_key = (stamp, course_slug, canonical_origin)
    with _FAQ_DETAIL_LOCAL_LOCK:
        local_hit = _FAQ_DETAIL_LOCAL_CACHE.get(local_key)
    if local_hit is not None:
        return local_hit

    cache_key = _faq_detail_cache_key(stamp, course_slug, canonical_origin)
    shared_hit = cache.get(cache_key)
    if (
        isinstance(shared_hit, dict)
        and isinstance(shared_hit.get("body_html"), str)
        and isinstance(shared_hit.get("course"), dict)
    ):
        with _FAQ_DETAIL_LOCAL_LOCK:
            if len(_FAQ_DETAIL_LOCAL_CACHE) >= _FAQ_DETAIL_LOCAL_CACHE_MAX_ENTRIES:
                _FAQ_DETAIL_LOCAL_CACHE.clear()
            _FAQ_DETAIL_LOCAL_CACHE[local_key] = shared_hit
        return shared_hit

    course = faq_course_data(course_slug)
    if course is None:
        return None

    sections = _faq_sections(course)
    questions = tuple(question for section in sections for question in section["questions"])
    body_html = render_to_string(
        "review/_faq_detail_body.html",
        {
            "faq_sections": sections,
            "faq_questions": questions,
            "faq_page_url": f"{canonical_origin}{course['public_path']}",
        },
    )
    payload: dict[str, Any] = {
        "course": {
            "slug": course["slug"],
            "public_path": course["public_path"],
            "name": course["name"],
            "section_count": course["section_count"],
            "question_count": course["question_count"],
        },
        "body_html": body_html,
    }
    cache.set(cache_key, payload, timeout=_FAQ_DETAIL_BODY_CACHE_TTL_SECONDS)
    with _FAQ_DETAIL_LOCAL_LOCK:
        if len(_FAQ_DETAIL_LOCAL_CACHE) >= _FAQ_DETAIL_LOCAL_CACHE_MAX_ENTRIES:
            _FAQ_DETAIL_LOCAL_CACHE.clear()
        _FAQ_DETAIL_LOCAL_CACHE[local_key] = payload
    return payload


def _faq_course_family_url(faq_course_slug: str) -> str:
    family_slug = family_slug_for_faq_course(faq_course_slug)

    def _lookup() -> str:
        from courses.models import Course

        return (
            reverse("course_family", kwargs={"course_slug": family_slug})
            if Course.objects.filter(slug=family_slug, visible=True).exists()
            else ""
        )

    return _FAQ_COURSE_FAMILY_URL_CACHE.get_or_compute(family_slug, _lookup)


@require_safe
def faq_course(request: HttpRequest, course_slug: str) -> HttpResponse:
    stamp = faq_sync_stamp()
    canonical_origin = get_str_setting("site.origin.canonical")
    payload = _faq_detail_payload(stamp, course_slug, canonical_origin)
    if payload is None:
        raise Http404("FAQ course is unavailable.")
    course = payload["course"]
    course_family_url = _faq_course_family_url(course["slug"])
    return _render(
        request,
        "review/faq_detail.html",
        path=course["public_path"],
        title=f"{course['name']} FAQ — DataTalks.Club",
        description=f"Answers to common questions about {course['name']}.",
        context={
            "faq_course": course,
            "course_family_url": course_family_url,
            "faq_body_html": payload["body_html"],
            "primary_navigation_current": "faq",
            "structured_data": _faq_breadcrumb_data(course),
        },
    )


@require_safe
def faq_courses_json(request: HttpRequest) -> JsonResponse:
    return JsonResponse(
        [
            {
                "course": course["slug"],
                "course_name": course["name"],
                "path": f"/json/{course['slug']}.json",
                "questions_count": course["question_count"],
            }
            for course in faq_courses()
        ],
        safe=False,
        json_dumps_params={"ensure_ascii": False},
    )


@require_safe
def faq_course_json(request: HttpRequest, course_slug: str) -> JsonResponse:
    course = faq_course_data(course_slug)
    if course is None:
        raise Http404("FAQ course is unavailable.")
    return JsonResponse(
        [
            {
                "id": question["id"],
                "course": question["course"],
                "section": question["section"],
                "question": question["question"],
                "answer": question["answer"],
            }
            for question in faq_questions(course)
        ],
        safe=False,
        json_dumps_params={"ensure_ascii": False},
    )


@require_safe
def faq_asset(request: HttpRequest, course_slug: str, asset: str) -> FileResponse:
    path = faq_asset_path(course_slug, asset)
    if path is None:
        raise Http404("FAQ asset is unavailable.")
    return FileResponse(path.open("rb"), content_type=faq_asset_content_type(path))


def _slack_join_post(request: HttpRequest) -> HttpResponse:
    """The Join Slack form's POST (intake 2955fb98): CSRF-checked and rate limited."""

    from onboarding.slack_join import submit
    from slack_access.rate_limits import business_rate

    @csrf_protect
    @business_rate
    def handle(request: HttpRequest) -> HttpResponse:
        outcome = submit(request)
        if isinstance(outcome, HttpResponse):
            return outcome
        return slack(request, join_form=outcome)

    return handle(request)


@csrf_exempt
def slack(request: HttpRequest, join_form: Any = None) -> HttpResponse:
    if request.method == "POST" and join_form is None and request.GET.get("join") == "1":
        return _slack_join_post(request)
    if request.method not in {"GET", "HEAD"} and join_form is None:
        response = HttpResponseNotAllowed(("GET", "HEAD"))
        response["Cache-Control"] = "no-store, max-age=0"
        return response
    record = catalogue.slack_page()
    if record is None:
        raise Http404("The Slack page is unavailable.")
    # The page's own shape is the row's own shape: the parser stores exactly
    # the fields this page renders, in the record the catalogue reads.
    # "Who's there" draws the community survey figures from the About page's
    # record, so the numbers live in one place.
    lead = str(record.get("lead") or "")
    title = str(record.get("title") or "")
    page: dict[str, Any] = {
        **record,
        "public_path": str(record.get("public_path") or SLACK_PUBLIC_PATH),
        "title": title,
        "lead": lead,
    }
    context: dict[str, Any] = {"slack": page, "tour_content": tour_page(), "hide_tour_cta": True}
    joining = request.GET.get("join") == "1"
    if joining:
        # The Join Slack state (intake 2955fb98): the same landing with one
        # personalised panel. Private to the viewer, never a shared response:
        # it may carry a CSRF token, account state and prefilled profile values.
        from onboarding.slack_join import join_panel

        context["join_panel"] = join_panel(request, form=join_form)
    response = _render(
        request,
        "review/slack.html",
        path=page["public_path"],
        title=title,
        description=lead,
        context=context,
    )
    if joining:
        response["Cache-Control"] = "private, no-store, max-age=0"
        response["Referrer-Policy"] = "same-origin"
        response["X-Robots-Tag"] = "noindex, nofollow"
        patch_vary_headers(response, ("Cookie",))
    return response
