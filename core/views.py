import json
import logging
import mimetypes
import re
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from django.conf import settings
from django.db import DatabaseError, OperationalError, connection
from django.db.migrations.executor import MigrationExecutor
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseNotAllowed,
    HttpResponsePermanentRedirect,
    JsonResponse,
)
from django.shortcuts import render
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.cache import add_never_cache_headers
from django.utils.safestring import mark_safe
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST, require_safe

from accounts.account_entry import AccountEntry
from accounts.navigation import login_url_for_path, safe_next_path
from content import catalogue
from content.article_faq import render_article_faq_answer
from content.docs_reader import DOCS_ROOT_PATH, docs_page
from content.event_content import EventGroups, event_groups
from content.person_chip import PersonChip, person_chip
from content.podcast_content import ordered_podcasts
from content.podcast_hub import hub_episode
from content.tour_content import tour_page
from core.cache_policy import PUBLIC_SHORT_CACHE_CONTROL
from core.configuration import InvalidOperationalSetting
from core.home_content import (
    article_dateline,
    course_band,
    course_catalog,
    featured_course,
    wiki_topics,
)
from core.navigation import group_primary_navigation, public_primary_navigation
from core.newsletter import newsletter_outcome, queue_newsletter_subscription
from core.render_fingerprint import render_fingerprint
from core.shared_public_cache import (
    SHARED_PUBLIC_CACHE_TTL_SECONDS,
    shared_public_key,
    shared_public_value,
)
from core.site_settings import public_announcement
from core.site_stats import SITE_STATS
from core.sponsors import public_home_sponsors, public_sponsors, public_supporter_history
from core.ttl_cache import MonotonicTTLCache
from courses.services.member_home import member_home_context
from courses.services.testimonials import homepage_testimonials, tour_testimonials
from courses.views.family_primary_action import PROGRAM_ANCHOR
from deploy.development_target import DEVELOPMENT_HOSTNAME

DEVELOPMENT_ROBOTS_BODY = "User-agent: *\nAllow: /\n"
PRIVATE_ROBOTS_BODY = "User-agent: *\nDisallow: /\n"
# ``/unified/`` renders the same view as ``/``.  It is not editorial: it is the
# deployment's rendered-page probe (``deploy.smoke`` and ``ci.container_check``
# both need a full template render, which ``/health/live`` deliberately is not),
# so it stays a route and is kept out of the index instead.  Without this line it
# becomes a byte-identical duplicate competing with the homepage the moment
# ``NOINDEX`` flips at the apex swap.
_PRODUCTION_ROBOTS_DISALLOWS = (
    "Disallow: /accounts/\n"
    "Disallow: /admin/\n"
    "Disallow: /api/\n"
    "Disallow: /_site/\n"
    "Disallow: /drafts/\n"
    "Disallow: /config/\n"
    "Disallow: /scripts/\n"
    "Disallow: /styles/\n"
    "Disallow: /unified/\n"
    "Disallow: /courses/*/leaderboard/\n"
    # Paged and filtered gallery variants are noindex with a canonical to the
    # bare gallery; crawlers walking every ``?page=N`` were the top source of
    # slow origin misses (intake d981bebb).  The bare paths stay crawlable.
    "Disallow: /courses/projects?\n"
    "Disallow: /courses/*/projects?\n"
)
# DotBot (Moz) asked for the one legacy redirect /courses/2021-winter-ml-zoomcamp.html
# 58,814 times in 24 hours, about a third of every origin request (intake
# a76a3764).  A crawler obeys only the most specific group naming it, so its
# group repeats the shared rules, keeps it off the legacy ``/courses/*.html``
# redirects (each one is a 301 to a ``/courses/<slug>`` page it can crawl
# directly) and paces it with Crawl-delay, which DotBot honours.
DOTBOT_CRAWL_DELAY_SECONDS = 10
PRODUCTION_ROBOTS_BODY = (
    "User-agent: *\n"
    + _PRODUCTION_ROBOTS_DISALLOWS
    + "\n"
    + "User-agent: dotbot\n"
    + f"Crawl-delay: {DOTBOT_CRAWL_DELAY_SECONDS}\n"
    + _PRODUCTION_ROBOTS_DISALLOWS
    + "Disallow: /courses/*.html\n"
    + "\n"
    + "Sitemap: https://datatalks.club/sitemap.xml\n"
    + "Sitemap: https://datatalks.club/sitemaps/wiki.xml\n"
)
ROBOTS_CONTENT_TYPE = "text/plain; charset=utf-8"
ROBOTS_CACHE_CONTROL = "public, max-age=3600, s-maxage=3600, stale-while-revalidate=82800"
ROBOTS_ALLOWED_METHODS = ("GET", "HEAD")

# A successful migration verdict is stable for this immutable web process: the
# deployment runs migrations before starting Gunicorn. Database connectivity
# is still checked on every readiness request, while the migration graph is
# read once per process instead of once per probe.
_MIGRATIONS_VERIFIED = False


def management_slash_redirect(request: HttpRequest) -> HttpResponse:
    """Canonicalize only safe slashless management requests in one hop."""

    if request.method not in {"GET", "HEAD"}:
        return HttpResponseNotAllowed(("GET", "HEAD"))
    query = request.META.get("QUERY_STRING", "")
    destination = f"{request.path}/"
    if query:
        destination = f"{destination}?{query}"
    return HttpResponsePermanentRedirect(destination)


#: An episode older than this many days no longer deserves the heading "Latest".
PODCAST_STALE_AFTER_DAYS = 30


def podcast_is_stale(published: date | None, today: date) -> bool:
    """Whether the shown episode was published more than 30 days before ``today``.

    An episode with no known date is not called stale: nothing says it is old.
    """

    if published is None:
        return False
    return today - published > timedelta(days=PODCAST_STALE_AFTER_DAYS)


HOME_STAGES: tuple[dict[str, str], ...] = (
    {
        "heading": "Pick an area to learn",
        "description": (
            "You want to learn a new area of data or AI, and tutorials alone haven't been enough."
        ),
    },
    {
        "heading": "Practice each lesson",
        "description": (
            "You do the homework for each lesson, and people in Slack help when you get stuck."
        ),
    },
    {
        "heading": "Finish with a working project",
        "description": (
            "You finish with a working project you can show, and you can pick the next course."
        ),
    },
)


#: Static member-home destinations, without the resolver.  The same shapes
#: the named routes serve (``courses/...`` under ``/courses``, the account
#: dismissal under ``/accounts``): plain strings so the signed-in home's
#: per-card and per-form links render without a ``{% url %}`` pass each.
#: ``test_home_static_paths_match_the_urlconf`` pins every one to its route.
DISMISS_HOME_PATH = "/accounts/home/dismiss/"
MEMBER_HOME_COURSE_LIST_PATH = "/courses"
MEMBER_HOME_EVENTS_PATH = "/events"
RESEND_CONFIRMATION_PATH = "/courses/register/resend-confirmation/"


def _registration_campaign_path(campaign_slug: str) -> str:
    return f"/courses/register/{campaign_slug}/"


def _continue_self_paced_path(cohort_id: int) -> str:
    return f"/courses/self-paced/continue/{cohort_id}/"


def _self_paced_rollover_path(registration_id: int) -> str:
    return f"/courses/self-paced/registration/{registration_id}/"


def _attach_member_home_paths(context: dict) -> None:
    """Precompute the member home's per-render links as plain strings.

    The member context itself is cached per member, but the template renders
    on every signed-in ``GET /``: resolving the same few routes again for
    every finished card (next edition, continue self-paced), every
    self-paced row (rollover) and every form (dismiss, resend, catalogue,
    events) is pure resolver overhead on an unchanged path.  The cards are
    this request's own objects (or shared-cached copies the context builder
    hands out per request), so annotating them never leaks into another
    request.
    """

    context["dismiss_home_url"] = DISMISS_HOME_PATH
    context["member_home_course_list_url"] = MEMBER_HOME_COURSE_LIST_PATH
    context["member_home_events_url"] = MEMBER_HOME_EVENTS_PATH
    context["registration_resend_url"] = RESEND_CONFIRMATION_PATH
    for card in context.get("finished_cards") or ():
        campaign = getattr(card, "next_edition_campaign", None)
        slug = getattr(campaign, "slug", "")
        card.next_edition_url = _registration_campaign_path(slug) if slug else ""
        cohort = getattr(card, "cohort", None)
        card.continue_self_paced_url = (
            _continue_self_paced_path(cohort.pk)
            if getattr(card, "offers_self_paced", False) and cohort is not None
            else ""
        )
    for card in context.get("your_courses_cards") or ():
        self_paced = getattr(card, "self_paced", None)
        registration_id = getattr(self_paced, "registration_id", None)
        card.self_paced_rollover_url = (
            _self_paced_rollover_path(registration_id) if registration_id else ""
        )


def _build_anon_home_bundle(*, events: EventGroups | None = None) -> dict[str, Any]:
    """Assemble the public homepage data bundle for shared public caching."""

    if events is None:
        events = event_groups()
    catalog = course_catalog()
    # An empty catalogue is a normal state, not a failure: content arrives by
    # ingest, and a database that has not been ingested yet still has a homepage.
    # The template drops the panel whose record is missing.
    article = catalogue.home_article()
    podcast = next(iter(ordered_podcasts()), None)
    # The tiles draw the event picture's top in HTML (`public/_event_art.html`)
    # from fields every event record already carries.
    # The featured panel is the cohort an editor flagged ``featured``, or nothing at
    # all when none is flagged; the template renders no hero in that case.
    #
    # Both calls to action open the family's page, the same `/courses/<family>` route
    # every catalogue card uses: "Register free" at its top, "View the syllabus" at the
    # page's own "Program and schedule" list.  The syllabus link used to open the
    # cohort's own page, a different page from the one registration opens.
    featured_entry = featured_course(catalog)
    featured_syllabus_path = (
        f"{featured_entry.family_path}{PROGRAM_ANCHOR}" if featured_entry is not None else ""
    )
    podcast_card = hub_episode(podcast) if podcast else None
    return {
        "upcoming_events": events.upcoming[:4],
        "recent_events": events.recent[:1],
        "featured_syllabus_path": featured_syllabus_path,
        "featured_catalog_entry": featured_entry,
        "featured_cohort_format": featured_entry.delivery_format if featured_entry else "",
        "featured_cohort_summary": featured_entry.promo_summary if featured_entry else "",
        "featured_build_items": featured_entry.build_items if featured_entry else (),
        "catalog_courses": course_band(catalog, featured_entry),
        "member_stories": homepage_testimonials(),
        "article": article,
        "article_dateline": article_dateline(article) if article else "",
        "podcast": podcast_card,
        "wiki_topics": wiki_topics(),
        "counts": catalogue.collection_counts(),
        "sponsors": public_home_sponsors(),
    }


def _render_anon_home_sections(*, events: EventGroups | None = None) -> str:
    # Render without a request so the cached fragment cannot see user, session,
    # or CSRF data. The shell and sign-up form still render for every request.
    bundle = _build_anon_home_bundle(events=events)
    podcast = bundle["podcast"]
    return render_to_string(
        "core/home.html#public_sections",
        {
            **bundle,
            "podcast_is_stale": bool(
                podcast and podcast_is_stale(podcast.date, timezone.localdate())
            ),
            "home_stages": HOME_STAGES,
            "site_stats": SITE_STATS,
        },
    )


_ANON_HOME_SECTIONS_CACHE: MonotonicTTLCache[tuple[int, str], str] = MonotonicTTLCache(
    ttl_seconds=300.0
)


def anonymous_home_sections() -> str:
    """Return the rendered public homepage sections, reusing a generation-verified local copy."""

    from django.core.cache import caches

    from core.request_phases import note_shared_value

    parts = (render_fingerprint(),)
    bucket = timezone.localdate().isoformat()
    if getattr(settings, "ANONYMOUS_PAGE_CACHE_ENABLED", False) and not getattr(
        settings, "SHARED_PUBLIC_FAMILY_AUDIT", False
    ):
        resolved_key = shared_public_key(
            "home-anon-sections",
            parts=parts,
            bucket=bucket,
            builder=_render_anon_home_sections,
        )
        if resolved_key is not None:
            local_key = (id(caches["anonymous_pages"]), resolved_key)
            if _ANON_HOME_SECTIONS_CACHE.holds(local_key):
                note_shared_value(hit=True)
                return _ANON_HOME_SECTIONS_CACHE.get_or_compute(
                    local_key, _render_anon_home_sections
                )
            sections = shared_public_value(
                "home-anon-sections",
                _render_anon_home_sections,
                parts=parts,
                bucket=bucket,
                ttl=SHARED_PUBLIC_CACHE_TTL_SECONDS,
            )
            _ANON_HOME_SECTIONS_CACHE.clear()
            return _ANON_HOME_SECTIONS_CACHE.get_or_compute(local_key, lambda: sections)
    return shared_public_value(
        "home-anon-sections",
        _render_anon_home_sections,
        parts=parts,
        bucket=bucket,
        ttl=SHARED_PUBLIC_CACHE_TTL_SECONDS,
    )


@require_safe
def home(request: HttpRequest):
    if request.user.is_authenticated:
        # The member home (`_docs/design/specs/signed-in-home.md`).  No
        # redirect: `/` branches on authentication in one view, and the
        # authenticated branch never touches the CDN's anonymous cache
        # (`core.middleware.ResponsePolicyMiddleware` already forces
        # `Cache-Control: private, no-store` on every credential-bearing
        # request, `/` included).
        context = member_home_context(request)
        _attach_member_home_paths(context)
        return render(request, "core/member_home.html", context)
    events_unavailable = False
    try:
        sections = anonymous_home_sections()
    except OperationalError:
        # The anonymous homepage is also the container's rendered liveness probe.
        events_unavailable = True
        sections = _render_anon_home_sections(events=EventGroups(upcoming=(), recent=()))
    response = render(
        request,
        "core/home.html",
        {
            "public_sections": mark_safe(sections),
            "canonical_url": "https://datatalks.club/",
            "hide_academy_cta": True,
            "hide_tour_cta": True,
        },
    )
    if events_unavailable:
        add_never_cache_headers(response)
    return response


@require_safe
def sponsors(request: HttpRequest) -> HttpResponse:
    return render(
        request,
        "core/sponsors.html",
        {
            "canonical_url": "https://datatalks.club/sponsors",
            "sponsors": public_sponsors(),
            "past_supporters": public_supporter_history(),
        },
    )


@require_safe
def community_badge(request: HttpRequest) -> HttpResponse:
    """The "I'm learning at DataTalks.Club" badge members can put on their site.

    Wearing it is voluntary and the pasted snippets carry no rel attribute, so
    the link counts for whoever follows it; nothing is required in return.
    """
    return render(
        request,
        "core/community_badge.html",
        {"canonical_url": "https://datatalks.club/badge", **community_badge_urls()},
    )


def community_badge_urls() -> dict[str, str]:
    """The badge files and link target, shared by /badge and /welcome."""

    return {
        "badge_svg_url": "https://datatalks.club/images/badges/dtc-community-member.svg",
        "badge_png_url": "https://datatalks.club/images/badges/dtc-community-member.png",
        "badge_home_url": "https://datatalks.club/",
    }


@require_safe
def tour(request: HttpRequest) -> HttpResponse:
    """The About page, distinct from the homepage.

    The homepage is the live front door -- the newest cohort, this week's
    events, the latest article and podcast. The About page answers a different
    question: "what actually is this, and is it for me?" It was published as
    the tour, which is the name the view, the template, the editorial record
    still carry (the old ``/tour`` address no longer exists).

    The editorial copy and the member stories are published database records (the
    page record via ``content.tour_content``, stories through the narrow
    ``tour_testimonials`` query); with nothing published the page renders
    its catalogue-backed skeleton and no invented claims.  Every figure the
    template states about the catalogue is a catalogue count, never a
    written-in number, and every catalogue-backed card is gated on that
    count, so an empty database renders the page with its claims dropped
    rather than a promise it cannot back.
    """

    events = event_groups()
    catalog = course_catalog()
    # The events index's own date rail, so the tour's rows read like that page's:
    # `display_date` and `display_clock` are already on every event record.
    upcoming = events.upcoming[:3]
    return render(
        request,
        "core/tour.html",
        {
            "canonical_url": "https://datatalks.club/about",
            "hide_tour_cta": True,
            "catalog_courses": catalog,
            "course_family_count": len(catalog),
            "upcoming_events": upcoming,
            "counts": catalogue.collection_counts(),
            "docs_available": docs_page(DOCS_ROOT_PATH) is not None,
            "founder": _founder_chip(),
            "tour_content": tour_page(),
            "tour_stories": tour_testimonials(),
        },
    )


FOUNDER_SLUG = "alexeygrigorev"


def _founder_chip() -> PersonChip | None:
    """The founder as the people records credit him, for the founder story card.

    The card is the homepage's member-story card, whose person row draws a
    real portrait from the people collection. A database without the
    founder's record renders the shared striped stand-in instead.
    """

    person = catalogue.people_by_slug().get(FOUNDER_SLUG)
    return person_chip(person) if person else None


def _development_seo_response(body: str, content_type: str) -> HttpResponse:
    if not settings.NOINDEX:
        raise Http404
    return HttpResponse(body, content_type=content_type)


def robots(request: HttpRequest) -> HttpResponse:
    if request.method not in ROBOTS_ALLOWED_METHODS:
        not_allowed_response = HttpResponseNotAllowed(ROBOTS_ALLOWED_METHODS)
        not_allowed_response["Cache-Control"] = "no-store, max-age=0"
        return not_allowed_response
    if settings.NOINDEX:
        # Crawlers need access to the development response to see its noindex header.
        body = (
            DEVELOPMENT_ROBOTS_BODY
            if settings.ENVIRONMENT == "development"
            or request.get_host().partition(":")[0].lower() == DEVELOPMENT_HOSTNAME
            else PRIVATE_ROBOTS_BODY
        )
        return _development_seo_response(body, ROBOTS_CONTENT_TYPE)
    response = HttpResponse(PRODUCTION_ROBOTS_BODY, content_type=ROBOTS_CONTENT_TYPE)
    # Crawlers fetch robots.txt hundreds of times a day (565 origin requests
    # on 8 Dec 2026).  It changes only with a deploy, so browsers and the edge
    # may keep it for an hour (intake a76a3764).
    response["Cache-Control"] = ROBOTS_CACHE_CONTROL
    return response


@require_safe
def sitemap(request: HttpRequest) -> HttpResponse:
    del request
    from content.public_views import production_sitemap

    body = production_sitemap()
    return HttpResponse(body, content_type="application/xml; charset=utf-8")


def indexnow_key(request: HttpRequest, key: str) -> HttpResponse:
    """Serve the official IndexNow verification key file at ``/<key>.txt``."""

    if request.method not in ROBOTS_ALLOWED_METHODS:
        not_allowed_response = HttpResponseNotAllowed(ROBOTS_ALLOWED_METHODS)
        not_allowed_response["Cache-Control"] = "no-store, max-age=0"
        return not_allowed_response
    from core.indexnow import configured_key, key_matches

    expected = configured_key()
    if not expected or not key_matches(key, expected):
        raise Http404
    response = HttpResponse(expected, content_type=ROBOTS_CONTENT_TYPE)
    response["Cache-Control"] = "public, max-age=300"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@require_GET
def liveness(request: HttpRequest) -> JsonResponse:
    del request
    return JsonResponse(settings.RUNTIME_IDENTITY.payload())


def _configuration_status() -> tuple[str, list[str]]:
    missing = [
        name for name in settings.REQUIRED_BOOTSTRAP_SETTINGS if not getattr(settings, name, None)
    ]
    return ("ok", []) if not missing else ("error", missing)


def _database_status() -> tuple[str, str | None]:
    try:
        connection.ensure_connection()
    except Exception:
        return "error", "database unavailable"
    return "ok", None


def _migration_status() -> tuple[str, str | None]:
    global _MIGRATIONS_VERIFIED
    if _MIGRATIONS_VERIFIED:
        return "ok", None
    try:
        executor = MigrationExecutor(connection)
        targets = executor.loader.graph.leaf_nodes()
        if executor.migration_plan(targets):
            return "error", "unapplied migrations"
    except Exception:
        return "error", "migration state unavailable"
    _MIGRATIONS_VERIFIED = True
    return "ok", None


_EVENT_COMPLETENESS_TTL_SECONDS = 300
_event_completeness_cache: tuple[float, dict[str, Any]] | None = None


def _event_completeness() -> dict[str, Any]:
    """Report events missing a type, speaker, description or picture.

    Reported, not gating: production still holds such events awaiting a
    backfill, and failing readiness on them would take the site down instead of
    surfacing them.  The database triggers (``event_registrants`` 0005) are what
    refuse new ones once enabled.  Cached for five minutes: probes are frequent.
    """

    global _event_completeness_cache
    now = time.monotonic()
    if _event_completeness_cache and now - _event_completeness_cache[0] < (
        _EVENT_COMPLETENESS_TTL_SECONDS
    ):
        return _event_completeness_cache[1]
    from events.publication import completeness_summary

    try:
        summary = completeness_summary(limit=20)
    except Exception:
        return {"status": "error", "message": "event completeness unavailable"}
    report: dict[str, Any] = {"status": "ok" if not summary["incomplete"] else "violations"}
    if summary["incomplete"]:
        report.update(summary)
    _event_completeness_cache = (now, report)
    return report


@require_GET
def readiness(request: HttpRequest) -> JsonResponse:
    del request
    config_status, missing = _configuration_status()
    database_status, database_error = _database_status()
    migration_status, migration_error = (
        _migration_status() if database_status == "ok" else ("error", "database unavailable")
    )

    checks: dict[str, dict[str, Any]] = {
        "configuration": {"status": config_status},
        "database": {"status": database_status},
        "migrations": {"status": migration_status},
    }
    if missing:
        checks["configuration"]["missing"] = missing
    if database_error:
        checks["database"]["message"] = database_error
    if migration_error:
        checks["migrations"]["message"] = migration_error

    ready = all(check["status"] == "ok" for check in checks.values())
    if database_status == "ok" and migration_status == "ok":
        checks["event_completeness"] = _event_completeness()
    payload: dict[str, Any] = settings.RUNTIME_IDENTITY.payload(
        status="ready" if ready else "not_ready"
    )
    payload["checks"] = checks
    return JsonResponse(payload, status=200 if ready else 503)


def _wants_json_response(request: HttpRequest) -> bool:
    if request.content_type == "application/json":
        return True
    accept = request.headers.get("Accept", "")
    return "application/json" in accept


def _newsletter_context() -> dict[str, Any]:
    """The /newsletter page: its synced ``newsletter_page`` row (the copy)."""

    record = catalogue.newsletter_page()
    if record is None:
        raise Http404("The newsletter page is unavailable.")
    page = {
        **record,
        "issue_parts": tuple(record.get("issue_parts") or ()),
        "faq": tuple(
            {
                "question": entry["question"],
                "answer_html": render_article_faq_answer(entry["answer"]),
            }
            for entry in record.get("faq") or ()
        ),
    }
    return {
        "canonical_url": "https://datatalks.club/newsletter",
        "seo_title": "Newsletter — DataTalks.Club",
        "seo_description": f"{record.get('lead', '')} {record.get('proof', '')}".strip(),
        "newsletter": page,
    }


@csrf_exempt
def newsletter(request: HttpRequest) -> HttpResponse:
    if request.method not in {"GET", "HEAD", "POST"}:
        response = HttpResponseNotAllowed(("GET", "HEAD", "POST"))
        response["Cache-Control"] = "private, no-store, max-age=0"
        return response

    if request.method in {"GET", "HEAD"}:
        return render(request, "core/newsletter.html", _newsletter_context())

    wants_json = _wants_json_response(request)
    if request.content_type == "application/json":
        try:
            payload = json.loads(request.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return JsonResponse(
                {
                    "ok": False,
                    "status": "invalid_email",
                    "message": "Please enter a valid email address.",
                },
                status=400,
            )
        if not isinstance(payload, dict):
            return JsonResponse(
                {
                    "ok": False,
                    "status": "invalid_email",
                    "message": "Please enter a valid email address.",
                },
                status=400,
            )
        raw_email = payload.get("email")
        raw_company = payload.get("company")
        raw_page = payload.get("page")
        email = raw_email if isinstance(raw_email, str) else ""
        company = raw_company if isinstance(raw_company, str) else ""
        page = raw_page if isinstance(raw_page, str) else request.build_absolute_uri()
    else:
        email = str(request.POST.get("email") or "")
        company = str(request.POST.get("company") or "")
        page = str(request.POST.get("page") or request.build_absolute_uri())

    questionnaire = _newsletter_questionnaire(request, email=email, company=company, page=page)
    if questionnaire is not None:
        if wants_json:
            return JsonResponse(
                {
                    "ok": True,
                    "status": "questionnaire",
                    "message": "One more step: tell us a little about yourself.",
                    "redirect": questionnaire["Location"],
                }
            )
        return questionnaire

    result = queue_newsletter_subscription(email, company=company, page=page)
    if wants_json:
        body: dict[str, Any] = {"ok": result.ok, "status": result.status, "message": result.message}
        if result.status_token:
            body["status_token"] = result.status_token
        return JsonResponse(body, status=result.http_status)

    context = _newsletter_context()
    context["newsletter_result"] = result
    context["submitted_email"] = "" if result.ok else email
    return render(request, "core/newsletter.html", context, status=result.http_status)


def _newsletter_direct_allowed(user: Any, normalized_email: str) -> bool:
    """Whether ``POST /newsletter`` may queue directly without the onboarding confirm click.

    Double opt-in (Alexey, 2026-12-11): only a signed-in member with saved
    answers whose own address has already been proven by a real email
    confirmation link from datatalks.club may skip onboarding; everyone else
    (including social OAuth signups who never clicked one of our links, or a
    member typing a different email) goes through ``onboarding`` so an
    ``onboarding-verify`` link proves the address first.
    """

    from onboarding import services as onboarding_services

    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if normalized_email != (getattr(user, "email", "") or "").strip().lower():
        return False
    state = onboarding_services.member_state(user)
    if not state.can_reuse:
        return False
    return bool(
        getattr(user, "newsletter_subscribed", False)
        or state.email_signup_confirmed(user)
        or state.address_confirmed
    )


def _newsletter_questionnaire(
    request: HttpRequest, *, email: str, company: str, page: str
) -> HttpResponse | None:
    """The onboarding entrance for a valid address that still needs confirmation.

    Issue #670 + double opt-in: a visitor, a member without saved answers, or
    a social member whose address has not been confirmed by one of our links
    answers the entrance questionnaire and confirms the address before the
    signup is queued; the confirmation completes through the same queued Relay
    call (``onboarding.handlers.newsletter``).  ``None`` keeps the direct
    queue: a confirmed member subscribing their own address, the honeypot, and
    an invalid address (the form shows its own error).
    """

    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email

    from onboarding import entry as onboarding_entry

    if company.strip():
        return None
    normalized_email = email.strip().lower()
    try:
        validate_email(normalized_email)
    except ValidationError:
        return None
    if _newsletter_direct_allowed(request.user, normalized_email):
        return None
    return onboarding_entry.begin(
        request,
        "newsletter",
        context={},
        answers={"page": page.strip()[:2048]},
        email=email.strip(),
    )


@csrf_exempt
@require_POST
def newsletter_status(request: HttpRequest) -> JsonResponse:
    """Relay's outcome for a queued newsletter signup, from the cache only.

    The signup page posts the signed token its ``POST /newsletter`` answer
    carried; the worker leaves the outcome under it once Relay answered
    (intake 3503a4c2).  No database statement, no outbound call.
    """

    try:
        payload = json.loads(request.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        payload = None
    token = payload.get("status_token") if isinstance(payload, dict) else None
    outcome = newsletter_outcome(token) if isinstance(token, str) and len(token) < 512 else None
    if outcome is None:
        response = JsonResponse({"status": "pending"})
    else:
        response = JsonResponse(
            {"ok": outcome.ok, "status": outcome.status, "message": outcome.message}
        )
    response["Cache-Control"] = "private, no-store, max-age=0"
    return response


RELEASE_ASSET_MISS_CACHE_CONTROL = "no-store"

_HASHED_STATIC_NAME = re.compile(r"^(?P<stem>.+)\.[0-9a-f]{12}(?P<suffix>\.[A-Za-z0-9]+)$")


def _current_release_asset(path: str) -> HttpResponse | None:
    """This release's copy of a hashed asset this image does not have, or ``None``.

    WhiteNoise serves every hashed file the image carries, including earlier
    releases' files (``core/static_archive.py``), so a hashed name reaches
    this handler only when it is newer than this replica -- during a rolling
    deploy a page rendered by the new replica asks the old one for its
    stylesheet -- or older than the carried archive.  Answering with this
    release's file of the same name keeps the page styled instead of bare;
    ``no-store`` keeps the edge and the browser from holding bytes that do
    not match the hash (intake 9da950e8).
    """

    match = _HASHED_STATIC_NAME.match(path[len(settings.STATIC_URL) :])
    if match is None:
        return None
    original = f"{match['stem']}{match['suffix']}"
    try:
        from django.contrib.staticfiles.storage import staticfiles_storage

        current = getattr(staticfiles_storage, "hashed_files", {}).get(original)
    except Exception:
        return None
    if not isinstance(current, str):
        return None
    root = Path(settings.STATIC_ROOT).resolve()
    candidate = (root / current).resolve()
    if not candidate.is_relative_to(root) or not candidate.is_file():
        return None
    content_type = mimetypes.guess_type(original)[0] or "application/octet-stream"
    response = HttpResponse(candidate.read_bytes(), content_type=content_type)
    response["Cache-Control"] = RELEASE_ASSET_MISS_CACHE_CONTROL
    response["X-Static-Substitute"] = "current-release"
    return response


_FAST_404_PLAIN_PREFIXES = (
    "/.well-known/",
    "/.git/",
    "/.env",
    "/static/",
    "/wp-admin",
    "/wp-content",
    "/wp-includes",
)
_FAST_404_PLAIN_EXTENSIONS = (
    ".php",
    ".json",
    ".xml",
    ".js",
    ".css",
    ".map",
    ".webp",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".ico",
    ".svg",
    ".woff",
    ".woff2",
    ".webmanifest",
    ".ipynb",
    ".env",
    ".save",
    ".bak",
    ".sql",
    ".zip",
    ".tar",
    ".gz",
    ".txt",
)


def page_not_found(request: HttpRequest, exception: Exception | None = None) -> HttpResponse:
    """Fast, edge-cacheable 404 handler without full request context processors.

    API misses return a tiny JSON 404; non-HTML probes and missing assets return
    a tiny plain-text 404; browser-shaped paths render ``404.html`` directly with
    only the cached primary navigation and release metadata, avoiding DB queries,
    session reads, and auth/account context processors.

    Clean anonymous 404s carry ``PUBLIC_SHORT_CACHE_CONTROL`` so the edge can
    cache them; ``ResponsePolicyMiddleware`` still overrides credentialed,
    query-bearing, unsafe-method, or private-prefix requests to ``no-store``.
    """

    del exception
    path = request.path_info
    lowered = path.lower()
    if lowered == "/api" or lowered.startswith("/api/"):
        return JsonResponse({"error": "Not found."}, status=404)
    if lowered.startswith(settings.STATIC_URL.lower()):
        substitute = _current_release_asset(path)
        if substitute is not None:
            return substitute
    if lowered.startswith(_FAST_404_PLAIN_PREFIXES) or lowered.endswith(_FAST_404_PLAIN_EXTENSIONS):
        response = HttpResponse(
            "Not found.\n", status=404, content_type="text/plain; charset=utf-8"
        )
        # A missing hashed release asset is usually a new release's file asked
        # of a replica that still runs the previous image during a rolling
        # deploy.  The edge must not keep that miss: the next request reaches
        # an updated replica.  The narrow edge refresh never invalidates
        # /static/, so nothing would clear a cached miss (intake 29d35506).
        response["Cache-Control"] = (
            RELEASE_ASSET_MISS_CACHE_CONTROL
            if lowered.startswith(settings.STATIC_URL.lower())
            else PUBLIC_SHORT_CACHE_CONTROL
        )
        return response

    if _anonymous_404_cacheable(request):
        body = _cached_anonymous_404_body(request)
        if body is not None:
            response = HttpResponse(body, status=404, content_type="text/html; charset=utf-8")
            response["Cache-Control"] = PUBLIC_SHORT_CACHE_CONTROL
            return response
    return _render_404(request)


#: The anonymous 404 page is the same for every path except the sign-in and
#: create-account links, whose ``next=`` carries the path.  It is rendered
#: once per process (per release, at most every ``_ANONYMOUS_404_TTL_SECONDS``)
#: for a sentinel path and each request swaps its own ``next=`` in, so a
#: crawler walking thousands of missing URLs costs a string replace instead of
#: a template render (intake 9da950e8: leaderboard enumeration).  The key
#: already changes with the release, navigation and announcement, so the TTL
#: only bounds anything else the template reads.  At 60 s each of the eight
#: production processes saw well under one 404 a minute, so nearly every 404
#: rendered the template again (median cpu_ms 10-16 instead of a few).
_ANONYMOUS_404_SENTINEL_PATH = "/dtc-404-sentinel-path"
_ANONYMOUS_404_TTL_SECONDS = 900.0
#: (key, rendered at, body, sentinel next query); replaced whole, never mutated,
#: so the two gunicorn threads never see a half-built entry.  The key holds the
#: release and the navigation and announcement the body was rendered with.
_anonymous_404_memo: tuple[tuple[Any, ...], float, str, str] | None = None


def warm_not_found() -> None:
    """Pay a fresh worker's first-404 costs before it serves (intake 9da950e8).

    An unmatched path walks every URL pattern, and each pattern compiles its
    regex on first use; the anonymous 404 body is memoised per process.  With
    a deploy every 10-20 minutes most production 404s otherwise landed on a
    process doing one or both for the first time (median cpu_ms 20-50).
    """

    from io import BytesIO

    from django.core.handlers.wsgi import WSGIRequest
    from django.urls import Resolver404, resolve

    path = "/dtc-warmup/missing/page"
    try:
        resolve(path)
    except Resolver404:
        pass
    request = WSGIRequest(
        {
            "REQUEST_METHOD": "GET",
            "PATH_INFO": path,
            "SCRIPT_NAME": "",
            "QUERY_STRING": "",
            "SERVER_NAME": "datatalks.club",
            "SERVER_PORT": "443",
            "HTTP_HOST": next(
                (h.lstrip(".") for h in settings.ALLOWED_HOSTS if h.lstrip(".") not in {"*", ""}),
                "localhost",
            ),
            "wsgi.url_scheme": "https",
            "wsgi.input": BytesIO(b""),
        }
    )
    try:
        page_not_found(request)
    except Exception as error:  # Best effort: a warmup miss never stops a worker boot.
        logging.getLogger(__name__).warning(
            "not_found_warmup_failed exception_type=%s", type(error).__name__
        )


def _anonymous_404_cacheable(request: HttpRequest) -> bool:
    from core.middleware import _is_credential_bearing_request, _is_private_surface

    return (
        request.method in {"GET", "HEAD"}
        and not request.META.get("QUERY_STRING")
        and not request.COOKIES
        and not _is_private_surface(request)
        and not _is_credential_bearing_request(request)
    )


def _next_query(path: str) -> str:
    return login_url_for_path(path).split("?", 1)[1]


def _cached_anonymous_404_body(request: HttpRequest) -> str | None:
    global _anonymous_404_memo
    try:
        chrome: tuple[Any, ...] = (public_primary_navigation(), public_announcement())
    except (DatabaseError, InvalidOperationalSetting):
        return None
    key = (settings.VERSION, settings.SOURCE_SHA, *chrome)
    now = time.monotonic()
    memo = _anonymous_404_memo
    if memo is None or memo[0] != key or now - memo[1] > _ANONYMOUS_404_TTL_SECONDS:
        import copy

        sentinel = copy.copy(request)
        sentinel.path = sentinel.path_info = _ANONYMOUS_404_SENTINEL_PATH
        body = _render_404(sentinel).content.decode("utf-8")
        marker = _next_query(_ANONYMOUS_404_SENTINEL_PATH)
        if marker not in body:
            return None
        memo = (key, now, body, marker)
        _anonymous_404_memo = memo
    return memo[2].replace(memo[3], _next_query(safe_next_path(request)))


def _render_404(request: HttpRequest) -> HttpResponse:
    body = render_to_string("404.html", _error_page_context(request))
    response = HttpResponse(body, status=404, content_type="text/html; charset=utf-8")
    response["Cache-Control"] = PUBLIC_SHORT_CACHE_CONTROL
    return response


#: The 429 page, as the anonymous 404 above: one render per process, release
#: and chrome for a sentinel path, each request swapping its own ``next=`` in.
#: It answers a client that is already over a rate limit, so it must cost a
#: string replace, never a template render per refusal.
_too_many_requests_memo: tuple[tuple[Any, ...], float, str, str] | None = None


def too_many_requests_body(request: HttpRequest) -> str | None:
    """The site-shell 429 page for a browser, or ``None`` to answer in plain text.

    ``core.anonymous_rate_limit`` refuses a request before sessions, auth and
    the context processors have anything to say, so the page is drawn the way
    the 404 is: the cached navigation and release metadata only.
    """

    global _too_many_requests_memo
    try:
        chrome: tuple[Any, ...] = (public_primary_navigation(), public_announcement())
    except (DatabaseError, InvalidOperationalSetting):
        return None
    key = (settings.VERSION, settings.SOURCE_SHA, *chrome)
    now = time.monotonic()
    memo = _too_many_requests_memo
    if memo is None or memo[0] != key or now - memo[1] > _ANONYMOUS_404_TTL_SECONDS:
        import copy

        sentinel = copy.copy(request)
        sentinel.path = sentinel.path_info = _ANONYMOUS_404_SENTINEL_PATH
        body = render_to_string("429.html", _error_page_context(sentinel))
        marker = _next_query(_ANONYMOUS_404_SENTINEL_PATH)
        if marker not in body:
            return None
        memo = (key, now, body, marker)
        _too_many_requests_memo = memo
    return memo[2].replace(memo[3], _next_query(safe_next_path(request)))


def _error_page_context(request: HttpRequest) -> dict[str, Any]:
    """What the shared shell needs on an error page, without context processors."""

    try:
        primary_navigation = public_primary_navigation()
    except DatabaseError:
        primary_navigation = ()
    try:
        site_announcement = public_announcement()
    except (DatabaseError, InvalidOperationalSetting):
        site_announcement = None
    primary_navigation_groups, primary_navigation_loose = group_primary_navigation(
        primary_navigation, ""
    )
    return {
        "brand_name": settings.SITE_NAME,
        "VERSION": settings.VERSION,
        "version_source_url": (
            f"https://github.com/DataTalksClub/website/commit/{settings.SOURCE_SHA}"
            if settings.SOURCE_SHA
            else "https://github.com/DataTalksClub/website"
        ),
        "app_version": settings.APP_VERSION,
        "primary_navigation_current": "",
        "primary_navigation": primary_navigation,
        "primary_navigation_groups": primary_navigation_groups,
        "primary_navigation_loose": primary_navigation_loose,
        # The footer's Downloads link, as core.context_processors draws it.
        "downloads_catalog_enabled": bool(getattr(settings, "DOWNLOADS_CATALOG_ENABLED", False)),
        "site_announcement": site_announcement,
        "account_login_url": login_url_for_path(safe_next_path(request)),
        "account_entry": AccountEntry(request),
    }
