from __future__ import annotations

import json
from functools import lru_cache
from time import monotonic
from typing import Any

from django.conf import settings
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
from django.urls import reverse
from django.utils.cache import patch_vary_headers
from django.views.decorators.csrf import csrf_exempt, csrf_protect
from django.views.decorators.http import require_safe

from core.breadcrumbs import Trail, trail
from core.cache_policy import PUBLIC_SHORT_CACHE_CONTROL
from core.page_cache import CONTENT_FAMILY, KNOWLEDGE_BASE_FAMILY, cache_generation
from core.sensitive_query import has_sensitive_query_key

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
    docs_sync_stamp,
)
from .docs_reader import (
    docs_page as published_docs_page,
)
from .faq_data import (
    faq_asset_content_type,
    faq_asset_path,
    faq_course_for_family_slug,
    faq_courses,
    faq_questions,
    rendered_faq_module,
)
from .faq_data import (
    faq_course as faq_course_data,
)
from .faq_search import FAQ_SEARCH_QUERY_MAX_CHARS, faq_search
from .legacy_redirects import docs_retired_target
from .topic_reading import citing_articles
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
    from content.public_prefetch import prefetch_public_stamps

    prefetch_public_stamps()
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
    document: dict[str, Any],
    heading_id: str,
    rendered_body: str,
    headings: tuple[dict[str, Any], ...],
) -> dict[str, Any]:
    previous, following = docs_sequential_navigation(document)
    public_path = str(document["public_path"])
    navigation = docs_navigation_tree()
    guide_previous, guide_following = docs_guide_sequence(navigation, public_path)
    guides = citing_articles(public_path)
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
        "docs_guides": guides,
        "docs_body_version": (
            docs_sync_stamp(),
            tuple((article["public_path"], article["title"]) for article in guides),
        ),
        "docs_previous": previous,
        "docs_next": following,
        "docs_guide_previous": guide_previous,
        "docs_guide_next": guide_following,
        # The shared reading row (`core/_reading_nav.html`) takes plain
        # strings: an `{% include %}` argument cannot traverse a missing
        # neighbor the way `{{ }}` can, so the titles and paths travel beside
        # the neighbor dicts, empty when there is no neighbor.
        "docs_guide_previous_title": guide_previous["title"] if guide_previous else "",
        "docs_guide_previous_url": (guide_previous["public_path"] if guide_previous else ""),
        "docs_guide_next_title": guide_following["title"] if guide_following else "",
        "docs_guide_next_url": guide_following["public_path"] if guide_following else "",
        "primary_navigation_current": "docs",
    }


def _read_docs_detail(public_path: str) -> dict[str, Any]:
    from content.public_prefetch import prefetch_public_stamps

    prefetch_public_stamps()
    document = published_docs_page(public_path)
    if document is None:
        raise Http404("Documentation page is unavailable.")
    rendered, headings = _stored_html(document)
    heading_id, rendered_body = docs_body_without_primary_heading(rendered)
    return {
        **_docs_detail_context(document, heading_id, rendered_body, headings),
        "seo_title": docs_meta_title(document),
        "seo_description": docs_meta_description(document, rendered_body),
    }


@lru_cache(maxsize=128)
def _cached_docs_detail(public_path: str, generation: str, minute: int) -> dict[str, Any]:
    # Keep one process-local copy of the public context. A sync changes
    # the generation, and the minute bounds entries even if a writer
    # bypasses signals or a read races standby replay.
    return _read_docs_detail(public_path)


@require_safe
def docs_page(request: HttpRequest, doc_path: str) -> HttpResponse:
    public_path = f"/docs/{doc_path.lstrip('/')}"
    if not public_path.endswith("/"):
        public_path += "/"
    generation = (
        cache_generation((KNOWLEDGE_BASE_FAMILY, CONTENT_FAMILY))
        if settings.ANONYMOUS_PAGE_CACHE_ENABLED
        else None
    )
    try:
        context = (
            _cached_docs_detail(public_path, generation, int(monotonic() // 60))
            if generation is not None
            else _read_docs_detail(public_path)
        )
    except Http404:
        retired = docs_retired_target(doc_path)
        if retired is not None:
            return HttpResponsePermanentRedirect(retired)
        raise
    return _render(
        request,
        "review/docs_detail_cached.html",
        path=context["docs"]["public_path"],
        title=context["seo_title"],
        description=context["seo_description"],
        context=context,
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


def _faq_breadcrumb_data(course: dict[str, Any], module: dict[str, Any] | None = None) -> str:
    """The page's breadcrumb trail.

    The FAQPage node is written by the FAQ block (core/_faq.html, via
    `faq_structured_data`) from the same questions the page draws.
    """

    elements = [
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
            "item": _canonical(course["public_path"]),
        },
    ]
    if module is not None:
        elements.append(
            {
                "@type": "ListItem",
                "position": 4,
                "name": module["name"],
                "item": _canonical(module["path"]),
            }
        )
    graph = [
        {
            "@type": "BreadcrumbList",
            "itemListElement": elements,
        },
    ]
    return json.dumps(
        {"@context": "https://schema.org", "@graph": graph}, ensure_ascii=False
    ).replace("<", "\\u003c")


def _course_faq_card(course: dict[str, Any]) -> dict[str, Any]:
    """The course record the FAQ templates draw their header from."""

    return {
        "slug": course["slug"],
        "public_path": course["public_path"],
        "name": course["name"],
        "section_count": course["section_count"],
        "question_count": course["question_count"],
    }


def _course_faq_trail(course: dict[str, Any], module: dict[str, Any] | None = None) -> Trail:
    """The trail the course FAQ's two pages draw through their shared header.

    The visible trail stops at the parent; the published JSON-LD names the
    page it describes, so the trail carries the page's own level too.
    """

    levels = [("FAQ", "/faq/"), (str(course["name"]), str(course["public_path"]))]
    if module is not None:
        levels.append((str(module["name"]), str(module["path"])))
    return trail(*levels)


@require_safe
def course_faq(request: HttpRequest, course_slug: str) -> HttpResponse:
    """One course's FAQ home: its search row and one link per module.

    A `?q=` request replaces the module list with the course's search
    results on the same path rather than a separate route (the docs hub's
    contract).  A results page is one reader's own query, so the template
    marks it noindex.
    """

    course = faq_course_for_family_slug(course_slug)
    if course is None:
        raise Http404("Course FAQ is unavailable.")
    query = request.GET.get("q", "").strip()[:FAQ_SEARCH_QUERY_MAX_CHARS]
    results = faq_search(course["slug"], query) if query else ()
    sections = course["sections"]
    return _render(
        request,
        "review/course_faq.html",
        path=course["public_path"],
        title=f"{course['name']} FAQ — DataTalks.Club",
        description=f"Answers to common questions about {course['name']}.",
        context={
            "faq_course": _course_faq_card(course),
            "course_family_slug": course_slug,
            "faq_sections": sections,
            "faq_query": query,
            "faq_results": results,
            "faq_question_index": {
                section["id"]: [question["id"] for question in section["questions"]]
                for section in sections
            },
            "primary_navigation_current": "faq",
            "breadcrumb_trail": _course_faq_trail(course),
            "structured_data": _faq_breadcrumb_data(course),
        },
    )


@require_safe
def course_faq_module(request: HttpRequest, course_slug: str, section_id: str) -> HttpResponse:
    """One module of a course's FAQ: the questions of one FAQ section.

    Every question keeps the ten-character id and `#id` link it always had,
    and the page keeps the old `#section-<id>` anchor, so no link to it
    breaks.
    """

    from content.public_prefetch import prefetch_public_stamps

    prefetch_public_stamps()
    course = faq_course_for_family_slug(course_slug)
    if course is None:
        raise Http404("Course FAQ is unavailable.")
    module = rendered_faq_module(course["slug"], section_id)
    if module is None:
        raise Http404("FAQ module is unavailable.")
    sections = course["sections"]
    position = next(
        (index for index, section in enumerate(sections) if section["id"] == section_id),
        None,
    )
    siblings = (
        (sections[position - 1] if position and position > 0 else None),
        (sections[position + 1] if position is not None and position + 1 < len(sections) else None),
    )

    def _sibling_link(section: dict[str, Any] | None) -> dict[str, Any] | None:
        if section is None:
            return None
        return {"name": section["name"], "path": section["path"]}

    return _render(
        request,
        "review/course_faq_module.html",
        path=module["path"],
        title=f"{module['name']} — {course['name']} FAQ — DataTalks.Club",
        description=(
            f"{module['question_count']} answers to {course['name']} learners' "
            f"questions about {module['name']}."
        ),
        context={
            "faq_course": _course_faq_card(course),
            "faq_module": module,
            "faq_previous": _sibling_link(siblings[0]),
            "faq_next": _sibling_link(siblings[1]),
            "course_family_slug": course_slug,
            "primary_navigation_current": "faq",
            "breadcrumb_trail": _course_faq_trail(course, module),
            "structured_data": _faq_breadcrumb_data(course, module),
        },
    )


def course_faq_slash_redirect(
    request: HttpRequest, course_slug: str, section_id: str | None = None
) -> HttpResponse:
    """The slashed spelling of a course FAQ page redirects to its canonical."""

    target = f"/courses/{course_slug}/faq"
    if section_id is not None:
        target = f"{target}/{section_id}"
    return _faq_redirect(request, target)


def _faq_redirect(request: HttpRequest, target: str) -> HttpResponse:
    """One permanent hop of a retired or slashed FAQ address to its canonical.

    The same bounded contract as the site's other public redirects
    (`content.public_views.permanent_public_redirect`): unsafe methods are
    rejected before any redirect work, a credential-shaped query key is
    refused rather than copied into a publicly cacheable `Location`, and the
    hop itself is publicly cacheable for five minutes.
    """

    if request.method not in {"GET", "HEAD"}:
        return _no_store_plain(HttpResponseNotAllowed(("GET", "HEAD")))
    if has_sensitive_query_key(request):
        return _no_store_plain(
            HttpResponse("Invalid request.", status=400, content_type="text/plain")
        )
    query = request.META.get("QUERY_STRING", "")
    response = HttpResponsePermanentRedirect(f"{target}?{query}" if query else target)
    response["Cache-Control"] = PUBLIC_SHORT_CACHE_CONTROL
    return response


def _no_store_plain(response: HttpResponse) -> HttpResponse:
    response["Cache-Control"] = "no-store, max-age=0"
    return response


def faq_course(request: HttpRequest, course_slug: str) -> HttpResponse:
    """The retired per-course FAQ address: one hop to the course's FAQ home.

    Old links named `/faq/<course>.html`.  The questions now live on the
    course's FAQ modules, so every old address 301s to the FAQ home, whose
    own script forwards a surviving `#<question id>` or `#section-<id>`
    fragment to the module page that holds it.
    """

    course = faq_course_data(course_slug)
    if course is None:
        raise Http404("FAQ course is unavailable.")
    return _faq_redirect(request, course["public_path"])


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
        refused = HttpResponseNotAllowed(("GET", "HEAD"))
        refused["Cache-Control"] = "no-store, max-age=0"
        return refused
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


WELCOME_PUBLIC_PATH = "/welcome"
WELCOME_TITLE = "Welcome to DataTalks.Club"
WELCOME_DESCRIPTION = (
    "You're part of the DataTalks.Club community. Read the rules every member "
    "follows, then show that you're a member on your website, GitHub or LinkedIn."
)


@require_safe
def welcome(request: HttpRequest) -> HttpResponse:
    """``/welcome``: the community rules and membership lines for a new member.

    Where the post-signup profile step lands when nothing else is waiting, and
    what the signup follow-up emails link to (intake 10fa7906).  The rules are
    the shared ``review/_community_rules.html`` that /slack draws; the page
    holds no account data, so every visitor gets the same response.
    """

    from core.views import community_badge_urls

    return _render(
        request,
        "review/welcome.html",
        path=WELCOME_PUBLIC_PATH,
        title=WELCOME_TITLE,
        description=WELCOME_DESCRIPTION,
        context={"slack_url": reverse("community-slack-entry"), **community_badge_urls()},
    )
