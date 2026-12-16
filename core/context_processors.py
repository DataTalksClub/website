import logging
from typing import Any

from django.conf import settings
from django.core.cache.backends.locmem import LocMemCache
from django.db import DatabaseError, router
from django.http import HttpRequest

from core.access_log_context import PAGE_CACHE_ENVIRON_KEY
from core.configuration import InvalidOperationalSetting
from core.models import SiteNavigationMenu
from core.navigation import (
    group_primary_navigation,
    navigation_shared_read,
    public_primary_navigation,
)
from core.page_cache import cache_generation
from core.robots import is_cohort_route, request_is_cohort_page
from core.sensitive_query import has_sensitive_query_key
from core.site_settings import announcement_shared_read, public_announcement
from core.site_stats import SITE_STATS
from core.source_policy import UMAMI_HOSTS, UMAMI_ORIGIN, UMAMI_WEBSITE_ID, umami_public_path
from core.ttl_cache import prefetch_shared_entries
from courses.models import Cohort, Course, RegistrationCampaign
from courses.services.registration_campaigns import campaign_family

logger = logging.getLogger(__name__)

EXPLICIT_PUBLIC_CANONICALS = {
    "/courses": "https://datatalks.club/courses",
    "/courses/projects": "https://datatalks.club/courses/projects",
}

PUBLIC_COURSE_COHORT_ROUTE_NAMES = frozenset(
    {
        "cohort",
        "cohort_calendar",
        "cohort_dashboard",
        "cohort_enrollment",
        "cohort_update_enrollment_toggle",
        "cohort_homework",
        "cohort_homework_statistics",
        "cohort_homework_submissions",
        "cohort_leaderboard",
        "cohort_leaderboard_score_breakdown",
        "cohort_leaderboard_complaint",
        "cohort_project",
        "cohort_project_list",
        "cohort_projects_eval",
        "cohort_project_results",
        "cohort_project_criteria",
        "cohort_project_guide",
        "cohort_project_section_criteria",
        "cohort_project_statistics",
        "cohort_project_submissions",
        "cohort_projects_eval_submit",
        "cohort_projects_eval_add",
        "cohort_projects_eval_delete",
        "cohort_module",
        "cohort_unit",
        "cohort_unit_read_state",
        "shared_module",
        "shared_lesson",
        "shared_module_homework",
        "course",
        "homework_submissions",
        "project",
        "project_list",
        "projects_eval",
        "project_results",
        "project_statistics",
        "project_submissions",
        "projects_eval_submit",
        "projects_eval_add",
        "projects_eval_delete",
    }
)

PRIMARY_NAVIGATION_PREFIXES = (
    ("events", ("/events",)),
    ("courses", ("/courses",)),
    ("academy", ("/academy",)),
    ("resources", ("/resources",)),
    ("blog", ("/blog",)),
    ("podcast", ("/podcast",)),
    ("wiki", ("/wiki",)),
    ("books", ("/books",)),
    ("docs", ("/docs",)),
    ("newsletter", ("/newsletter",)),
    ("faq", ("/faq",)),
    ("slack", ("/slack",)),
)


def _primary_navigation_current(path: str) -> str:
    for key, prefixes in PRIMARY_NAVIGATION_PREFIXES:
        if any(path == prefix or path.startswith(f"{prefix}/") for prefix in prefixes):
            return key
    return ""


def _show_email_confirm_banner(request: HttpRequest, resolver_match) -> bool:
    """Whether to render the site-wide email confirmation banner.

    Zero extra SQL queries: checks only fields already loaded on ``request.user``.
    Always ``False`` for anonymous requests (never touches anonymous page cache)
    and on ``/accounts/confirm-email/`` itself so it is never redundant.
    """

    user = getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if (
        resolver_match is not None and resolver_match.url_name == "account_email_verification_sent"
    ) or request.path.rstrip("/") == "/accounts/confirm-email":
        return False
    from accounts.services.newsletter_consent import user_needs_email_confirmation

    return user_needs_email_confirmation(user)


# The gallery's and homepage's HTML lookups already verified the global
# generation. Keep the public chrome on that version for sparse misses to the
# same worker.
_GALLERY_CHROME = LocMemCache("dtc-gallery-chrome", {"OPTIONS": {"MAX_ENTRIES": 16}})
_GALLERY_CHROME_TTL_SECONDS = 300
_MISS_CHROME_URL_NAMES = frozenset({"all_projects", "home"})


def seed_miss_chrome_cache(announcement: Any, primary_navigation: Any) -> None:
    """Seed the generation-keyed ``pcache=miss`` chrome cache during worker warmup."""

    generation = cache_generation(())
    if generation is not None:
        _GALLERY_CHROME.set(
            generation,
            (announcement, primary_navigation),
            _GALLERY_CHROME_TTL_SECONDS,
        )


def _public_chrome(shows_announcement: bool, *, use_local: bool = True):
    announcement = None
    # Both shared entries in one Redis round trip when neither is held by this
    # process any more (intake fa3ac061).
    shared_reads = [
        entry
        for entry in (
            announcement_shared_read(use_local=use_local) if shows_announcement else None,
            navigation_shared_read(use_local=use_local),
        )
        if entry is not None
    ]
    if len(shared_reads) > 1:
        prefetch_shared_entries(shared_reads)

    # A cold header cache refills from the alias this request reads from: the
    # standby on a safe request that has not written, else the primary.  The
    # cache key stays the shared "default" entry every other caller fills.
    def read_using() -> str:
        return router.db_for_read(SiteNavigationMenu)

    if shows_announcement:
        try:
            announcement = public_announcement(read_using=read_using, use_local=use_local)
        except (DatabaseError, InvalidOperationalSetting) as error:
            logger.warning(
                "Public site announcement is unavailable (%s).",
                type(error).__name__,
            )
    primary_navigation = public_primary_navigation(read_using=read_using, use_local=use_local)
    return announcement, primary_navigation


def site_context(request: HttpRequest) -> dict[str, Any]:
    resolver_match = request.resolver_match
    shows_announcement = resolver_match is None or resolver_match.namespace != "studio"
    gallery_generation = None
    if (
        shows_announcement
        and resolver_match is not None
        and resolver_match.url_name in _MISS_CHROME_URL_NAMES
        and request.META.get(PAGE_CACHE_ENVIRON_KEY) == "miss"
    ):
        gallery_generation = cache_generation(())
    if gallery_generation is None:
        announcement, primary_navigation = _public_chrome(shows_announcement)
    else:
        chrome = _GALLERY_CHROME.get(gallery_generation)
        if chrome is None:
            chrome = _public_chrome(shows_announcement, use_local=False)
            _GALLERY_CHROME.set(gallery_generation, chrome, _GALLERY_CHROME_TTL_SECONDS)
        announcement, primary_navigation = chrome
    primary_navigation_current = _primary_navigation_current(request.path)
    primary_navigation_groups, primary_navigation_loose = group_primary_navigation(
        primary_navigation, primary_navigation_current
    )
    canonical_url = getattr(
        request, "_resolved_canonical_url", None
    ) or EXPLICIT_PUBLIC_CANONICALS.get(request.path)
    if (
        canonical_url is None
        and resolver_match is not None
        and not resolver_match.namespace
        and resolver_match.url_name in PUBLIC_COURSE_COHORT_ROUTE_NAMES
    ):
        cohort = getattr(request, "_resolved_cohort", None)
        if cohort is None:
            course_slug = resolver_match.kwargs.get("course_slug")
            cohort_identifier = resolver_match.kwargs.get("cohort_identifier")
            if course_slug:
                if cohort_identifier is None:
                    cohort = Cohort.objects.filter(slug=course_slug).first()
                else:
                    cohort = (
                        Cohort.objects.filter(
                            course__slug=course_slug,
                            identifier=cohort_identifier,
                        )
                        .select_related("course")
                        .first()
                    )
        if cohort is not None:
            if is_cohort_route(resolver_match) or resolver_match.url_name not in {
                "cohort",
                "course",
            }:
                # A cohort's homework, project and leaderboard pages are their
                # own documents: self-canonical, never a cross-page canonical
                # onto the cohort root.  The same holds for every page under a
                # cohort root (intake 2e866577).
                canonical_url = f"https://datatalks.club{request.path}"
            else:
                canonical_url = f"https://datatalks.club{cohort.canonical_url_path}"
    if (
        canonical_url is None
        and resolver_match is not None
        and not resolver_match.namespace
        and resolver_match.url_name == "course_family"
    ):
        course_slug = resolver_match.kwargs.get("course_slug")
        if course_slug and (
            getattr(request, "_resolved_course_family_slug", None) == course_slug
            or Course.objects.filter(slug=course_slug).exists()
        ):
            canonical_url = f"https://datatalks.club/courses/{course_slug}"
    if (
        canonical_url is None
        and resolver_match is not None
        and not resolver_match.namespace
        and resolver_match.url_name == "registration_campaign"
    ):
        # A registration page is its course's registration: the canonical is
        # the course family page (the register path has no page of its own on
        # the canonical host), and a campaign that is no family's has none.
        campaign_slug = resolver_match.kwargs.get("campaign_slug")
        campaign = (
            RegistrationCampaign.objects.filter(slug=campaign_slug).first()
            if campaign_slug
            else None
        )
        family = campaign_family(campaign) if campaign is not None else None
        if family is not None:
            canonical_url = f"https://datatalks.club/courses/{family.slug}"
    return {
        "umami_script_url": (
            f"{UMAMI_ORIGIN}/script.js"
            if request.get_host() in UMAMI_HOSTS
            and not getattr(getattr(request, "user", None), "is_authenticated", False)
            and umami_public_path(request.path)
            and not has_sensitive_query_key(request)
            else ""
        ),
        "umami_website_id": UMAMI_WEBSITE_ID,
        "umami_page_path": request.path,
        "brand_name": settings.SITE_NAME,
        "VERSION": settings.VERSION,
        # The footer's version links to the exact commit when the build is a
        # sealed release, and to the repository for a local build.
        "version_source_url": (
            f"https://github.com/DataTalksClub/website/commit/{settings.SOURCE_SHA}"
            if settings.SOURCE_SHA
            else "https://github.com/DataTalksClub/website"
        ),
        "app_version": settings.APP_VERSION,
        "primary_navigation_current": primary_navigation_current,
        "primary_navigation": primary_navigation,
        "primary_navigation_groups": primary_navigation_groups,
        # The footer's Downloads link follows the catalogue's release flag.
        "downloads_catalog_enabled": bool(getattr(settings, "DOWNLOADS_CATALOG_ENABLED", False)),
        "primary_navigation_loose": primary_navigation_loose,
        "site_announcement": announcement,
        "show_email_confirm_banner": _show_email_confirm_banner(request, resolver_match),
        "site_stats": SITE_STATS,
        # Every shared-view canonical is an explicit mapping, never host/path inference.
        "canonical_url": canonical_url,
        # Cohort pages carry <meta name="robots" content="noindex, follow">
        # in core/content_page.html, so the edge copy stays noindex too.
        "cohort_noindex": request_is_cohort_page(request),
    }
