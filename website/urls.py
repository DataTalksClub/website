from community_base.content_sync import studio_urls as content_sync_studio_urls
from community_base.mail import studio_urls as mail_studio_urls
from community_base.studio import urls as package_studio_urls
from django.conf import settings
from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path, re_path

from accounts import api as account_api
from accounts.views import erasure_download
from accounts.views.continuity import explicit_reauthentication
from accounts.views.course_interest import course_interest_confirm, course_interest_subscribe
from accounts.views.downloads import (
    download_detail,
    download_file,
    download_providers_fragment,
    downloads_index,
)
from accounts.views.impersonation import admin_impersonation_exit
from cadmin.legacy_urls import legacy_course_list_redirect
from content import public_views, review_views
from content.feeds import site_feed
from content.phase1_301_redirects import PHASE1_301_REDIRECTS
from content_sync import ci_trigger as content_sync_ci_trigger
from core import agent_eval_finder, consulting, public_catalog
from core import mlops_scan as mlops_scan_views
from core import tools_views as parquet_tools_views
from core import views as core_views
from core.jobs_ingress import run_job
from core.mail_canary import mail_canary_health
from core.page_routes import page_routes, slashless_routes
from courses import urls as course_urls
from courses.mcp_catalog import mcp_catalog
from courses.services.courses_host_routing import APEX_LOOKUP_PREFIX
from courses.views import certificate_page as certificate_page_views
from courses.views import course_aliases, course_list, site_project_gallery
from courses.views import registration as registration_views
from courses.views.module_homework import save_embedded_answer
from courses.views.shared_course_assets import (
    shared_course_asset,
    shared_course_asset_variant,
)
from event_livestream.host_views import host_stream
from events import series_registration_views
from onboarding import views as onboarding_views
from slack_access import join_views as slack_join_views
from studio import mail_views as studio_mail_views
from studio import urls as studio_urls
from studio_courses import urls as studio_course_urls
from website.legacy_courses_host import retired_courses_destination

#: The media kit is published from its own repository, DataTalksClub/mediakit,
#: as a GitHub Pages project site.  A project site is served independently of
#: the legacy DataTalksClub/datatalksclub.github.io repository that shares the
#: hostname, so retiring the legacy site does not take this target down.
MEDIA_KIT_URL = "https://datatalksclub.github.io/mediakit/"

# BE-01: the built-in admin and loginas are a management authority outside the
# Studio capability boundary, so they mount only in explicit break-glass mode.
# The block keeps the admin paths' historical list position: the legacy course
# catch-all later in urlpatterns would otherwise shadow "/admin/" with a 404.
# The shadow logout route enforces POST/CSRF ahead of the package's unguarded
# /admin/logout/ exit.
break_glass_admin_patterns = (
    [
        path("admin/logout/", admin_impersonation_exit),
        path("admin/", include("loginas.urls")),
        path("admin/", admin.site.urls),
    ]
    if settings.ADMIN_BREAK_GLASS
    else []
)

course_patterns = [
    pattern
    for pattern in course_urls.urlpatterns
    if pattern.name != "course_list" and str(pattern.pattern) != "<slug:course_slug>/"
]
namespaced_course_patterns = [*course_patterns]
namespaced_course_patterns.append(
    path(
        "<slug:course_slug>/",
        course_aliases.legacy_course_redirect,
        name="course",
    )
)

urlpatterns = [
    path("privacy/export/", erasure_download.landing, name="erasure-download"),
    path(
        "privacy/export/check",
        erasure_download.action,
        {"operation": "inspect"},
        name="erasure-download-inspect",
    ),
    path(
        "privacy/export/file",
        erasure_download.action,
        {"operation": "download"},
        name="erasure-download-file",
    ),
    path(
        "privacy/export/restore",
        erasure_download.action,
        {"operation": "restore"},
        name="erasure-download-restore",
    ),
    # Routing, session authentication and Django dispatch all resolve this
    # exact autosave path. Avoid scanning the public catalogue on every edit.
    path(
        "api/homework-drafts/<int:homework_id>/questions/<slug:question_key>",
        save_embedded_answer,
        name="embedded_homework_answer",
    ),
    *public_catalog.urlpatterns,
    path(
        "go/slack-announcement-test-1",
        public_views.permanent_public_redirect,
        {
            "target": (
                "https://aishippinglabs.com/courses/aihero?utm_source=slack"
                "&utm_medium=announcement&utm_campaign=slack_slot_test_2027_01"
            ),
            "preserve_query": False,
        },
        name="slack-announcement-test-1",
    ),
    # Anyone without a Slack request starts on the onboarding questionnaire;
    # the request page itself stays slack_access's (issue #670).
    *page_routes("community/slack", onboarding_views.slack_entry, name="community-slack-entry"),
    path("", include("slack_access.urls")),
    path("onboarding/", include("onboarding.urls")),
    path("", include("academy.urls")),
    *(
        path(
            source_path.lstrip("/"),
            public_views.permanent_public_redirect,
            {"target": target_path},
            name=f"phase1-301-{idx}",
        )
        for idx, (source_path, target_path) in enumerate(PHASE1_301_REDIRECTS, start=1)
    ),
    path(
        "surveys/2025-2026/ml-mlops",
        public_views.permanent_public_redirect,
        {"target": "/courses"},
        name="surveys-2025-2026-ml-mlops-redirect",
    ),
    path(
        "surveys/2025-2026/ai-engineering",
        public_views.permanent_public_redirect,
        {"target": "/courses"},
        name="surveys-2025-2026-ai-engineering-redirect",
    ),
    path("", include("surveys.urls")),
    path("p/", include("partners.urls")),
    path("sitemaps/academy.xml", include("academy.sitemap_urls")),
    path("feed.xml", site_feed, name="site-feed"),
    path(
        "feed",
        public_views.permanent_public_redirect,
        {"target": "/feed.xml"},
        name="feed-redirect",
    ),
    path(
        "rss",
        public_views.permanent_public_redirect,
        {"target": "/feed.xml"},
        name="rss-redirect",
    ),
    path("robots.txt", core_views.robots, name="development-robots"),
    path("sitemap.xml", core_views.sitemap, name="development-sitemap"),
    path(
        "sitemap_index.xml",
        public_views.permanent_public_redirect,
        {"target": "/sitemap.xml"},
        name="sitemap-index-redirect",
    ),
    re_path(
        r"^(?P<key>[A-Za-z0-9-]{8,128})\.txt$",
        core_views.indexnow_key,
        name="indexnow-key",
    ),
    path(
        "sitemaps/<slug:section>.xml",
        public_views.section_sitemap,
        name="section-sitemap",
    ),
    path("", core_views.home, name="home"),
    path(f"{APEX_LOOKUP_PREFIX}/<path:old_path>", retired_courses_destination),
    # Public page of a course certificate; the path mirrors the certificate file's address
    # (courses/certificate_pages.py), so every certificate ever issued has one.
    path("certificates/", include("community_base.coursework.certificate_reissue_urls")),
    *page_routes(
        "certificates/<slug:course_slug>/<int:year>/<str:cert_id>",
        certificate_page_views.certificate_page,
        name="course_certificate_page",
    ),
    *page_routes("consulting", consulting.consulting, name="consulting"),
    path("newsletter", core_views.newsletter, name="newsletter"),
    path("newsletter/status", core_views.newsletter_status, name="newsletter-status"),
    path(
        "newsletter/",
        public_views.permanent_public_redirect,
        {"target": "/newsletter"},
        name="newsletter-slash-redirect",
    ),
    path(
        "newsletter.html",
        public_views.permanent_public_redirect,
        {"target": "/newsletter"},
        name="newsletter-html-redirect",
    ),
    *page_routes(
        "tools/mlops-maturity-scan",
        mlops_scan_views.mlops_maturity_scan,
        name="mlops-maturity-scan",
    ),
    # The optional Weekly signup beside a course's printable download
    # (accounts.services.course_interest); the PDF itself is content's route.
    # New confirmation emails link /resources/subscribe/confirm; links already
    # sent keep working at the old address.
    path(
        "resources/subscribe/confirm",
        course_interest_confirm,
        name="course_interest_confirm",
    ),
    path(
        "downloads/subscribe/confirm",
        course_interest_confirm,
        name="legacy_course_interest_confirm",
    ),
    path(
        "resources/<slug:slug>/subscribe",
        course_interest_subscribe,
        name="course_interest_subscribe",
    ),
    # The Resources catalogue (accounts.services.downloads_catalog), 404 while
    # DOWNLOADS_CATALOG_ENABLED is off.
    *page_routes("resources", downloads_index, name="resources"),
    *page_routes("resources/<slug:slug>", download_detail, name="download_detail"),
    path(
        "resources/<slug:slug>/providers",
        download_providers_fragment,
        name="download_providers_fragment",
    ),
    path("resources/<slug:slug>/file", download_file, name="download_file"),
    # Keep accepting existing signed file links without issuing new ones here.
    path("downloads/<slug:slug>/file", download_file, name="legacy_download_file"),
    path("sponsors", core_views.sponsors, name="sponsors"),
    path(
        "sponsors/",
        public_views.permanent_public_redirect,
        {"target": "/sponsors"},
        name="sponsors-slash-redirect",
    ),
    path("badge", core_views.community_badge, name="community-badge"),
    path(
        "badge/",
        public_views.permanent_public_redirect,
        {"target": "/badge"},
        name="community-badge-slash-redirect",
    ),
    *page_routes(
        "tools/agent-evaluation-tool-finder",
        agent_eval_finder.agent_eval_tool_finder,
        name="agent-eval-tool-finder",
    ),
    *page_routes("tools/parquet-viewer", parquet_tools_views.parquet_viewer, name="parquet-viewer"),
    path("about", core_views.tour, name="about"),
    path(
        "about/",
        public_views.permanent_public_redirect,
        {"target": "/about"},
        name="about-slash-redirect",
    ),
    # The media kit is not a page of this site. Keeping a second copy here
    # meant it drifted: it advertised a course start month the database
    # contradicted, listed an edition that does not exist, and omitted a
    # course entirely.
    path(
        "mediakit/",
        public_views.permanent_public_redirect,
        {"target": MEDIA_KIT_URL},
        name="media-kit",
    ),
    path(
        "mediakit",
        public_views.permanent_public_redirect,
        {"target": MEDIA_KIT_URL},
        name="media-kit-slash-redirect",
    ),
    path(
        "events/series/<slug:slug>/register",
        series_registration_views.register,
        name="event-series-register",
    ),
    path(
        "events/series/<slug:slug>/cancel",
        series_registration_views.cancel,
        name="event-series-cancel",
    ),
    path(
        "events/series/<slug:slug>/sessions/<int:public_id>/skip",
        series_registration_views.skip,
        name="event-series-skip",
    ),
    # Responsive WebP variants of managed shared-curriculum lesson images.
    # Mounted under /images/_course/* so CloudFront's /images/* static-asset
    # cache behavior caches them at the edge for every viewer.
    re_path(
        r"^images/_course/(?P<width>480|800|1200|1600)/"
        r"(?P<lesson_id>[0-9a-f-]{36})/(?P<checksum>[0-9a-f]{64})/"
        r"(?P<filename>[A-Za-z0-9][A-Za-z0-9._-]*)\.webp$",
        shared_course_asset_variant,
        name="shared-course-asset-variant",
    ),
    path("", include("content.public_urls")),
    # Managed shared-curriculum lesson assets (schema-2 imports).  The path is
    # content-addressed, so the row lookup plus the managed store are the only
    # authorities; see courses/views/shared_course_assets.py.
    re_path(
        r"^course-assets/lessons/"
        r"(?P<lesson_id>[0-9a-f-]{36})/(?P<checksum>[0-9a-f]{64})/"
        r"(?P<filename>[A-Za-z0-9][A-Za-z0-9._-]*)$",
        shared_course_asset,
        name="shared-course-asset",
    ),
    path("unified/", core_views.home, name="unified-home"),
    path("docs", review_views.docs_home, name="docs-home"),
    path("docs/", public_views.permanent_public_redirect, {"target": "/docs"}),
    path("docs/assets/<path:asset>", review_views.docs_asset, name="docs-asset"),
    path(
        "docs/courses/data-engineering-zoomcamp/resources/github/",
        public_views.permanent_public_redirect,
        {"target": "/docs/courses/data-engineering-zoomcamp/resources"},
    ),
    path("docs/<path:doc_path>", review_views.docs_page, name="docs-page"),
    path("faq", review_views.faq_home, name="faq-home"),
    path("faq/", public_views.permanent_public_redirect, {"target": "/faq"}),
    path("faq/json/courses.json", review_views.faq_courses_json, name="faq-courses-json"),
    path(
        "faq/json/<slug:course_slug>.json",
        review_views.faq_course_json,
        name="faq-course-json",
    ),
    path(
        "faq/images/<slug:course_slug>/<path:asset>",
        review_views.faq_asset,
        name="faq-image",
    ),
    path(
        "faq/assets/<slug:course_slug>/<path:asset>",
        review_views.faq_asset,
        name="faq-asset",
    ),
    path("faq/<slug:course_slug>.html", review_views.faq_course, name="faq-course"),
    path("faq/<slug:course_slug>/", review_views.faq_course, name="faq-course-slash"),
    path("slack", review_views.slack, name="slack"),
    path("welcome", review_views.welcome, name="welcome"),
    path(
        "welcome/",
        public_views.permanent_public_redirect,
        {"target": "/welcome"},
        name="welcome-slash-redirect",
    ),
    path("joinslack", public_views.permanent_public_redirect, {"target": "/slack"}),
    path("slack.html", public_views.permanent_public_redirect, {"target": "/slack"}),
    path("slack.html**", public_views.permanent_public_redirect, {"target": "/slack"}),
    path(
        "slack/",
        public_views.permanent_public_redirect,
        {"target": "/slack"},
        name="slack-slash-redirect",
    ),
    path(
        "slack/guidelines",
        public_views.permanent_public_redirect,
        {"target": "/docs/general/guidelines"},
    ),
    path(
        "slack/guidelines/",
        public_views.permanent_public_redirect,
        {"target": "/docs/general/guidelines"},
    ),
    path(
        "slack/guidelines.html",
        public_views.permanent_public_redirect,
        {"target": "/docs/general/guidelines"},
    ),
    # Relay renders these three paths into every message it sends, from its own
    # PUBLIC_BASE_URL. They are declared before the course aliases so a legacy
    # slug can never shadow a live unsubscribe link. Since D1.2cb the package
    # mail app is the only owner of the recipient-link routes and the signed
    # callback ingress (D1.2a mounted it; the retired email_app kept the paths
    # until this retirement).
    path("", include("community_base.mail.urls")),
    # Admin CLI device login: the verification page (/device) plus the
    # /api/auth/device start/poll/approve endpoints. Approval mints a
    # management credential (management_auth/device_login.py).
    path("", include("community_base.device_login.urls")),
    # Uptime probes (DTC readiness dev-web) poll /health/; it answered 404
    # behind the course-slug catch-all. Serve the readiness report there too.
    path("health/", core_views.readiness, name="health-index"),
    path("health/live", core_views.liveness, name="health-live"),
    path("health/ready", core_views.readiness, name="health-ready"),
    path("health/mail-canary", mail_canary_health, name="health-mail-canary"),
    # The Studio family answers at slashless paths; each slashed spelling is a
    # one-hop redirect (core.page_routes.slashless_routes).
    # Package studio mail routes (D1.2a) mount before the site
    # studio shell so their exact paths are owned by the package delivery and
    # catalog views. The deliveries list (t4442u) resolves to the route-scoped
    # shadow in studio.mail_views first: identical behavior, but only the
    # template's columns are fetched. The package pattern stays mounted so the
    # URL name keeps reversing to the same path.
    *page_routes(
        "studio/mail/mail",
        studio_mail_views.deliveries_list,
        name="community_base_mail_deliveries",
    ),
    *slashless_routes("studio/mail/", mail_studio_urls.urlpatterns),
    # Package content sync studio routes (D2.2a) mount before the site
    # studio shell; the package owns the exact studio/content-sync/* paths.
    *slashless_routes("studio/", content_sync_studio_urls.urlpatterns),
    path("", include((slashless_routes("studio/", studio_urls.urlpatterns), "studio"))),
    # D2.1b: package Studio search, impersonation and user views sit behind
    # the site home route so templates/studio/base.html still owns "".
    *slashless_routes("studio/", package_studio_urls.urlpatterns),
    studio_course_urls.canonical_root_pattern("studio/courses"),
    # The exact copied CMP shell still emits this route name for its staff menu.  Keep the
    # compatibility name pointed at Studio while the template provenance remains byte-for-byte.
    path(
        "studio/courses",
        studio_course_urls.ROUTE_DEFINITIONS[0][1],
        name="cadmin_course_list",
    ),
    path("studio/courses/", studio_course_urls.course_list_slash_redirect),
    path("studio/courses/", include(slashless_routes("", studio_course_urls.child_urlpatterns))),
    path("api/v1/admin/", include("website.admin_api_urls")),
    path("admin", core_views.management_slash_redirect, name="admin-slash-redirect"),
    *break_glass_admin_patterns,
    path("internal/jobs/", include(([path("run", run_job, name="run")], "cb_jobs"))),
    path(
        "accounts/continue/",
        explicit_reauthentication,
        name="account_explicit_reauthentication",
    ),
    path("host/streams/<uuid:card_id>/", host_stream, name="host-stream-control"),
    path("accounts/", include("accounts.urls")),
    path("accounts/", include("allauth.urls")),
    path("auth/logout/", auth_views.LogoutView.as_view(), name="logout"),
    path(
        "api/v1/account/identity/",
        account_api.current_account_identity,
        name="account-identity",
    ),
    path(
        "api/account/identity/",
        account_api.compatibility_account_identity,
        name="compatibility-account-identity",
    ),
    # Package content sync GitHub webhook (D2.2a), alongside the site's
    # own /api/webhooks/github route.
    # Automated editorial sync run by .github/workflows/content-sync.yml
    # (GitHub Actions OIDC; content_sync/ci_trigger.py).
    path("api/content-sync/ci/", content_sync_ci_trigger.content_sync, name="content-sync-ci"),
    path("api/content-sync/", include("community_base.content_sync.urls")),
    # Dapier Slack member-joined callback (#670); bearer service credential only.
    path("api/slack/member-joined", slack_join_views.member_joined, name="slack-member-joined"),
    path(
        "api/slack/direct-addition", slack_join_views.direct_addition, name="slack-direct-addition"
    ),
    path("api/mcp/courses/<slug:resource>", mcp_catalog, name="mcp-course-catalog"),
    path("api/", include("api.urls")),
    path(
        "cadmin",
        legacy_course_list_redirect,
        name="legacy-studio-courses-root",
    ),
    path("cadmin/", include("cadmin.legacy_urls")),
    path(
        "blog.html",
        public_views.permanent_public_redirect,
        {"target": "/blog"},
    ),
    path(
        "mlops-zoomcamp.html",
        public_views.permanent_public_redirect,
        {"target": "/courses/mlops-zoomcamp"},
    ),
    path(
        "llm-zoomcamp.html",
        public_views.permanent_public_redirect,
        {"target": "/courses/llm-zoomcamp"},
    ),
    path(
        "de-zoomcamp.html",
        public_views.permanent_public_redirect,
        {"target": "/courses/de-zoomcamp"},
    ),
    path(
        "ml-zoomcamp.html",
        public_views.permanent_public_redirect,
        {"target": "/courses/ml-zoomcamp"},
    ),
    *(
        path(
            f"register/{campaign_slug}",
            registration_views.legacy_registration_view,
            {"campaign_slug": campaign_slug},
            name=f"legacy-register-slashless-{campaign_slug}",
        )
        for campaign_slug in (
            "de-zoomcamp",
            "ml-zoomcamp",
            "mlops-zoomcamp",
            "llm-zoomcamp",
            "ai-dev-tools",
        )
    ),
    path("courses", course_list.course_list, name="course_list"),
    path(
        "courses.html",
        public_views.permanent_public_redirect,
        {"target": "/courses"},
    ),
    path(
        "courses/",
        public_views.permanent_public_redirect,
        {"target": "/courses"},
        name="course-list-slash-redirect",
    ),
    path(
        "courses/2021-winter-ml-zoomcamp.html",
        public_views.permanent_public_redirect,
        {"target": "/courses/ml-zoomcamp"},
    ),
    path(
        "courses/data-engineering-zoomcamp.html",
        public_views.permanent_public_redirect,
        {"target": "/courses/de-zoomcamp"},
    ),
    # The slashless repository name; the slashed spelling is the family alias in
    # ``courses.views.course_aliases.LEGACY_COURSE_SLUG_ALIASES``.
    path(
        "courses/data-engineering-zoomcamp",
        public_views.permanent_public_redirect,
        {"target": "/courses/de-zoomcamp"},
    ),
    path(
        "courses/machine-learning-zoomcamp",
        public_views.permanent_public_redirect,
        {"target": "/courses/ml-zoomcamp"},
    ),
    # Site-wide project gallery: every learner project across every course
    # family. Registered ahead of the family catch-all below (the same
    # technique "courses" itself uses above), so "/courses/projects" is never
    # mistaken for a course family literally named "projects".
    path(
        "courses/projects",
        site_project_gallery.site_project_gallery_view,
        name="all_projects",
    ),
    path(
        "courses/projects/",
        public_views.permanent_public_redirect,
        {"target": "/courses/projects"},
        name="all-projects-slash-redirect",
    ),
    # A course's FAQ lives under its family: the FAQ home lists the course's
    # modules (and answers `?q=` searches), and one page per module draws its
    # questions.  Registered ahead of the family catch-all below (the same
    # technique "courses" itself uses above), so a family is never mistaken
    # for a course literally named "faq".
    path(
        "courses/<slug:course_slug>/faq",
        review_views.course_faq,
        name="course_faq",
    ),
    path(
        "courses/<slug:course_slug>/faq/",
        review_views.course_faq_slash_redirect,
        {"section_id": None},
        name="course-faq-slash-redirect",
    ),
    path(
        "courses/<slug:course_slug>/faq/<slug:section_id>",
        review_views.course_faq_module,
        name="course_faq_module",
    ),
    path(
        "courses/<slug:course_slug>/faq/<slug:section_id>/",
        review_views.course_faq_slash_redirect,
        name="course-faq-module-slash-redirect",
    ),
    path(
        "courses/",
        include(course_patterns),
    ),
    path(
        "courses/",
        include((namespaced_course_patterns, "courses"), namespace="courses"),
    ),
    # Trailing-slash spellings of the cohort/shared-module and shared-lesson pages redirect to
    # their canonical in one hop.  They are declared after both course includes, not inside
    # ``courses.urls`` (whose route-group sort would rank these generic shapes ahead of literal
    # routes such as ``register/<campaign>/``), so they only ever see an otherwise unmatched path.
    path(
        "courses/<slug:course_slug>/<slug:page_slug>/",
        course_aliases.course_page_slash_redirect,
        name="course-page-slash-redirect",
    ),
    path(
        "courses/<slug:course_slug>/<slug:module_slug>/<slug:lesson_slug>/",
        course_aliases.shared_lesson_slash_redirect,
        name="shared-lesson-slash-redirect",
    ),
    # The slashed spellings of the two slashless project review addresses: one evaluation
    # form (``.../eval/<review id>``) and its add-review action (``.../eval/add/<submission
    # id>``).  From 2026-12-13 to 2026-12-15 the site itself linked and posted to the slashed
    # spelling, so open tabs, history and copied links carry it.  Declared here for the same
    # reason as the two above; the review form is answered for GET/HEAD only, the action also
    # replays a stale tab's POST with its method (308).
    path(
        "courses/<slug:course_slug>/<slug:cohort_identifier>/project/<slug:project_slug>/eval/add/<int:submission_id>/",
        course_aliases.project_review_add_slash_redirect,
        name="project-review-add-slash-redirect",
    ),
    path(
        "courses/<slug:course_slug>/<slug:cohort_identifier>/project/<slug:project_slug>/eval/<int:review_id>/",
        course_aliases.project_review_slash_redirect,
        name="project-review-slash-redirect",
    ),
    path(
        "<slug:course_slug>/",
        course_aliases.legacy_course_redirect,
        name="legacy-course",
    ),
    # The slashless spelling of four 2026 CMP cohort links that GitHub READMEs
    # use (``courses.datatalks.club/llm-zoomcamp-2026``).  Exact paths only: a
    # one-segment catch-all would capture every unknown root path.
    *(
        path(
            legacy_slug,
            course_aliases.legacy_course_redirect,
            {"course_slug": legacy_slug},
            name=f"legacy-course-slashless-{legacy_slug}",
        )
        for legacy_slug in course_aliases.SLASHLESS_LEGACY_COHORT_SLUGS
    ),
    # The course-management platform's root-level pages (``courses.datatalks.club`` paths):
    # exact shapes only, each from the adopted course URLconf, so no reserved prefix is captured.
    *course_aliases.legacy_cmp_url_patterns(course_urls.urlpatterns),
]

handler404 = "core.views.page_not_found"
