"""The versioned route-cache registry and the shareable-response boundary.

Spec 02's route-cache contract: one code-owned registry classifies every
resolved Django view, unlisted views are private/disabled, and only eligible
clean ``GET``/``HEAD`` responses of registered public routes may keep
shareable caching.  The runtime half is ``core.middleware``'s final veto, so a
future cacheable view cannot reintroduce a public directive the registry never
reviewed.

``/static/`` has no Django view — WhiteNoise answers it before URL resolution —
so the fingerprinted-static class stays owned by the edge policy, not this
registry.  This module classifies routes; the apex response policy owns the shared
TTL for anonymous public pages and images.
"""

from __future__ import annotations

from urllib.parse import parse_qsl

ROUTE_CACHE_POLICY_VERSION = 1

# The short shared TTL a view sets on a public redirect or generated image
# (OG cards, event banners, QR codes, academy PDFs). The middleware still
# vetoes it on any request the registry does not classify as shareable.
PUBLIC_SHORT_CACHE_CONTROL = "public, max-age=300"

# Credential-bearing requests bypass both cache layers. CloudFront keys the
# public representation by normalized Accept-Encoding, and the origin page
# cache stores the uncompressed representation.
PUBLIC_CACHE_VARY_FIELDS = frozenset({"accept-encoding", "authorization", "cookie"})


def cache_control_directives(value: str) -> frozenset[str]:
    return frozenset(part.partition("=")[0].strip().lower() for part in value.split(","))


def cache_vary_fields(value: str) -> frozenset[str]:
    return frozenset(field.strip().lower() for field in value.split(",") if field.strip())


# Route classes, named after spec 02's "Route cache and canonical contract" table.
STABLE_RELEASE_ASSET = "stable_release_asset"
EDITORIAL_DETAIL = "editorial_detail"
PUBLIC_HUB_FEED = "public_hub_feed_sitemap"
PUBLIC_CATALOG_DETAIL = "public_catalog_detail"
PERMANENT_REDIRECT = "code_owned_permanent_redirect"
PUBLIC_NOT_FOUND = "public_not_found"
PRIVATE_DYNAMIC = "private_dynamic"
OPERATIONAL = "operational"

#: Classes whose clean responses may keep the cache directives their view set.
#: Search surfaces are expressed through the query allowlist below: the wiki
#: results page rides the classified ``wiki_search`` view, and ``q`` is in no
#: grammar, so a search request is never shared.  ``PUBLIC_NOT_FOUND`` has no
#: view members: a 404 response is classified by status so unknown paths and
#: unknown detail slugs share the reviewed clean-404 class.
SHAREABLE_CACHE_CLASSES = frozenset(
    {
        STABLE_RELEASE_ASSET,
        EDITORIAL_DETAIL,
        PUBLIC_HUB_FEED,
        PUBLIC_CATALOG_DETAIL,
        PERMANENT_REDIRECT,
        PUBLIC_NOT_FOUND,
    }
)

#: Per-view query grammars for shareable views — the reviewed selectors only.
#: A shareable view absent from this mapping admits no query at all (its
#: canonical path is the whole contract).  ``PERMANENT_REDIRECT`` views need no
#: entry: their class carries the redirect query contract (ordinary keys are
#: preserved by the redirect itself, credential-shaped keys are refused
#: upstream by the sensitive-query veto).
#: The project gallery's facet filter parameters; equal to
#: ``courses.services.project_gallery_facets.FACET_PARAMS`` (a test pins it).
GALLERY_FACET_PARAMS = (
    "cloud",
    "domain",
    "app_type",
    "practice",
    "orchestrator",
    "warehouse",
    "bi_tool",
    "ml_task",
    "ml_framework",
    "serving",
    "experiment_tracking",
    "monitoring",
    "vector_store",
    "retrieval",
    "llm_provider",
    "llm_evaluation",
    "ai_tools",
    "web_stack",
    "agent_config",
    "languages",
    "asset_class",
    "sma_task",
)
QUERY_ALLOWLISTS: dict[str, frozenset[str]] = {
    "content.public_views.collection_hub": frozenset({"page"}),
    # `filter=past` is the events hub's single registered selector; the view
    # itself rejects every other combination.
    "content.public_views.events": frozenset({"filter"}),
    "content.public_views.events_past": frozenset({"page"}),
    # `?t=` cues the episode/transcript player at that second (timestamp links on
    # every transcript page); it changes only the player's start offset, so it is
    # the one reviewed query selector on the podcast pages.  Any other query
    # stays uncacheable (the canonical path is the whole contract otherwise).
    "content.public_views.podcast_detail": frozenset({"t"}),
    "content.public_views.podcast_transcript": frozenset({"t"}),
    # The project gallery shares its pagination and its bounded filters
    # (intake 949f18e6): ``course`` (a visible course, else 404), ``cohort``
    # (one of its visible cohorts, else 404), ``project`` (one of that
    # cohort's projects) and ``sort`` (four values).  A value the view does not accept
    # as-is makes the response private (``site_project_gallery.
    # _keep_unbounded_filters_private``), so an unknown value never becomes a
    # stored page and the key space stays bounded by the catalogue.
    # Facet filters (project-facets-v1) are bounded by the vocabulary in
    # ``courses.services.project_facets``; an unknown or out-of-scope value
    # makes the response private (``site_project_gallery._facet_selection``).
    "courses.views.site_project_gallery.site_project_gallery_view": frozenset(
        {"page", "course", "cohort", "project", "repos", *GALLERY_FACET_PARAMS}
    ),
    # One assignment's submission list pages (intake 8885c3d4): the origin's
    # anonymous page cache only; the route stays private at the edge.  An
    # out-of-range or malformed page makes the response private.
    "courses.views.site_project_gallery.project_gallery_view": frozenset({"page"}),
    # The Agent Evaluation Tool Finder keeps its ticked criteria in the query
    # so an article can link to a pre-set state.  The page script reads them;
    # the view renders the same list for every state and makes any value
    # outside the page's own vocabulary private, so the key space is bounded.
    "core.agent_eval_finder.agent_eval_tool_finder": frozenset(
        {"deployment", "interface", "criteria"}
    ),
}

#: Every resolved Django view, classified.  Views join the registry at review
#: time — a new view without an entry fails ``test_every_resolved_view_is_
#: classified`` — and the private/dynamic block is the explicit, reviewed
#: complement of the shareable classes above, not a default.
ROUTE_CACHE_CLASSES: dict[str, str] = {
    # The directory updates on content sync, independently of website releases.
    "content.other_projects.directory": PRIVATE_DYNAMIC,
    "website.legacy_courses_host.retired_courses_destination": PRIVATE_DYNAMIC,
    "slack_access.studio_views.review": PRIVATE_DYNAMIC,
    "slack_access.studio_views.review_action": PRIVATE_DYNAMIC,
    "slack_access.studio_views.linkedin_review_action": PRIVATE_DYNAMIC,
    "slack_access.studio_views.moderation": PRIVATE_DYNAMIC,
    "slack_access.studio_views.moderation_action": PRIVATE_DYNAMIC,
    "slack_access.studio_views.report": PRIVATE_DYNAMIC,
    "slack_access.studio_views.destination": PRIVATE_DYNAMIC,
    "slack_access.studio_views.destination_rotate": PRIVATE_DYNAMIC,
    "slack_access.reconciliation_views.review": PRIVATE_DYNAMIC,
    "slack_access.reconciliation_views.confirm": PRIVATE_DYNAMIC,
    "slack_access.invite_recovery_views.preview": PRIVATE_DYNAMIC,
    "slack_access.invite_recovery_views.apply": PRIVATE_DYNAMIC,
    "slack_access.reconciliation_api.collection": PRIVATE_DYNAMIC,
    "slack_access.invite_recovery_api.collection": PRIVATE_DYNAMIC,
    "slack_access.admin_api.application_list": PRIVATE_DYNAMIC,
    "slack_access.admin_api.application_review": PRIVATE_DYNAMIC,
    "slack_access.admin_api.application_approve_batch": PRIVATE_DYNAMIC,
    "slack_access.admin_api.linkedin_review": PRIVATE_DYNAMIC,
    "slack_access.admin_api.linkedin_verify_batch": PRIVATE_DYNAMIC,
    "slack_access.admin_api.join_report": PRIVATE_DYNAMIC,
    "management_api.urls.slack_destination": PRIVATE_DYNAMIC,
    "slack_access.admin_api.branch_preview": PRIVATE_DYNAMIC,
    "slack_access.admin_api.branch_suspend": PRIVATE_DYNAMIC,
    "slack_access.admin_api.slack_status": PRIVATE_DYNAMIC,
    "slack_access.studio_views.member_status": PRIVATE_DYNAMIC,
    "slack_access.join_studio_views.report": PRIVATE_DYNAMIC,
    "slack_access.join_studio_views.outcome": PRIVATE_DYNAMIC,
    "slack_access.join_admin_api.member_join_report": PRIVATE_DYNAMIC,
    "slack_access.join_admin_api.member_join_outcome": PRIVATE_DYNAMIC,
    "slack_access.join_views.direct_addition": PRIVATE_DYNAMIC,
    "slack_access.join_views.member_joined": PRIVATE_DYNAMIC,
    "slack_access.join_admin_api.appeal_list": PRIVATE_DYNAMIC,
    "slack_access.join_admin_api.appeal_decide": PRIVATE_DYNAMIC,
    "slack_access.appeal_views.appeals": PRIVATE_DYNAMIC,
    "slack_access.appeal_views.decide": PRIVATE_DYNAMIC,
    "slack_access.views.appeal": PRIVATE_DYNAMIC,
    "slack_access.views.application": PRIVATE_DYNAMIC,
    "slack_access.views.vouch": PRIVATE_DYNAMIC,
    "slack_access.views.member_invite": PRIVATE_DYNAMIC,
    "slack_access.views.redeem": PRIVATE_DYNAMIC,
    # The join pages (#670): the chooser and the per-method pages render the
    # link's own invitation or partner context and the applicant's request
    # state, so they stay private; only a signed-in POST changes anything.
    "slack_access.join_methods.join": PRIVATE_DYNAMIC,
    "slack_access.join_methods.join_vouch": PRIVATE_DYNAMIC,
    "slack_access.join_methods.join_linkedin": PRIVATE_DYNAMIC,
    "slack_access.join_code_views.join_code": PRIVATE_DYNAMIC,
    # Staff Studio management for the reusable join codes: an active Studio
    # session plus the explicit reviewer permission, never public.
    "slack_access.studio_join_codes.code_list": PRIVATE_DYNAMIC,
    "slack_access.studio_join_codes.code_enable": PRIVATE_DYNAMIC,
    "slack_access.studio_join_codes.code_disable": PRIVATE_DYNAMIC,
    # The join pages' slashless twins: a code-owned 301 that preserves the
    # link's own query (invitation or partner context).
    "onboarding.views.slack_entry": PRIVATE_DYNAMIC,
    "onboarding.views.start": PRIVATE_DYNAMIC,
    "onboarding.views.sent": PRIVATE_DYNAMIC,
    "onboarding.views.confirm": PRIVATE_DYNAMIC,
    "onboarding.views.done": PRIVATE_DYNAMIC,
    # The directory and the pending-results page are read on every request so
    # that a survey opening, closing or publishing its results shows at once.
    "surveys.views.directory": PRIVATE_DYNAMIC,
    "surveys.views.take": PRIVATE_DYNAMIC,
    "surveys.views.thanks": PRIVATE_DYNAMIC,
    "surveys.views.continue_response": PRIVATE_DYNAMIC,
    "surveys.views.edit": PRIVATE_DYNAMIC,
    "surveys.views.edit_account_response": PRIVATE_DYNAMIC,
    "surveys.views.results": PRIVATE_DYNAMIC,
    "surveys.views.confirm": PRIVATE_DYNAMIC,
    # The certificate link in the respondent's own email carries a private token.
    "surveys.views.certificate": PRIVATE_DYNAMIC,
    "surveys.views.request_certificate": PRIVATE_DYNAMIC,
    "surveys.views.tree_page": PRIVATE_DYNAMIC,
    # A respondent's tree picture or PDF: the same bytes for everyone, no query.
    "surveys.views.tree_file": EDITORIAL_DETAIL,
    "surveys.studio_views.survey_list": PRIVATE_DYNAMIC,
    "surveys.studio_views.survey_detail": PRIVATE_DYNAMIC,
    "surveys.studio_views.survey_preview": PRIVATE_DYNAMIC,
    "surveys.studio_views.survey_action": PRIVATE_DYNAMIC,
    # The partner link writes the visitor's session; Studio pages are staff-only.
    "partners.views.partner_link": PRIVATE_DYNAMIC,
    "partners.studio_views.code_list": PRIVATE_DYNAMIC,
    "partners.studio_views.code_detail": PRIVATE_DYNAMIC,
    "partners.studio_views.code_disable": PRIVATE_DYNAMIC,
    # Academy: the pages are editorial and indexable.  The view itself marks
    # its two ``noindex`` pages private (the confirmation page carries its
    # token in the query), and any query string -- campaign parameters, the QR
    # form's ``?session=`` -- has no grammar here, so it is never shared.  The
    # forms post with fetch and set no cookie.
    "academy.views.overview_pdf": EDITORIAL_DETAIL,
    "academy.views.page": EDITORIAL_DETAIL,
    "academy.views.calendar": PRIVATE_DYNAMIC,
    "academy.views.sitemap": PUBLIC_HUB_FEED,
    "academy.views.layoff_proof": PRIVATE_DYNAMIC,
    # The forms' JSON endpoints and the emailed syllabus link (signed token).
    "academy.api.signup": PRIVATE_DYNAMIC,
    "academy.api.confirm": PRIVATE_DYNAMIC,
    "academy.api.pageview": PRIVATE_DYNAMIC,
    "academy.api.syllabus": PRIVATE_DYNAMIC,
    "event_livestream.host_views.host_stream": PRIVATE_DYNAMIC,
    "management_api.launch_views.launch_read": PRIVATE_DYNAMIC,
    "management_api.launch_views.launch_write": PRIVATE_DYNAMIC,
    "management_api.launch_views.launch_send": PRIVATE_DYNAMIC,
    "studio.launch_views.launch_read": PRIVATE_DYNAMIC,
    "studio.launch_views.launch_write": PRIVATE_DYNAMIC,
    "studio.launch_views.launch_send": PRIVATE_DYNAMIC,
    "community_base.device_login.views.device_start": PRIVATE_DYNAMIC,
    "community_base.device_login.views.device_token": PRIVATE_DYNAMIC,
    "community_base.device_login.views.device_approve": PRIVATE_DYNAMIC,
    "community_base.device_login.views.device_page": PRIVATE_DYNAMIC,
    "community_base.device_login.views.device_pending": PRIVATE_DYNAMIC,
    # -- Public: stable release assets (invalidate on activation; PUB-07 owns
    # the durable invalidation intent).
    "content.public_views.media": STABLE_RELEASE_ASSET,
    "content.public_views.media_variant": STABLE_RELEASE_ASSET,
    "content.public_views.event_banner_object": STABLE_RELEASE_ASSET,
    "content.public_views.wiki_asset": STABLE_RELEASE_ASSET,
    "content.review_views.docs_asset": STABLE_RELEASE_ASSET,
    "content.review_views.faq_asset": STABLE_RELEASE_ASSET,
    "courses.views.shared_course_assets.shared_course_asset": STABLE_RELEASE_ASSET,
    "courses.views.shared_course_assets.shared_course_asset_variant": STABLE_RELEASE_ASSET,
    # In-app social cards: the digest URL names immutable bytes (a year's
    # cache); the bare ``<subject>/social`` is a short-cached 302 to it.
    "content.social_images.views.social_image": STABLE_RELEASE_ASSET,
    # -- Public: editorial detail (canonical path, no query).
    # A printable worksheet PDF: the same bytes for everyone, no query.
    "content.download_views.worksheet_pdf": EDITORIAL_DETAIL,
    "content.legal_views.impressum": EDITORIAL_DETAIL,
    "content.legal_views.privacy": EDITORIAL_DETAIL,
    "content.legal_views.terms": EDITORIAL_DETAIL,
    "content.public_views.article_detail": EDITORIAL_DETAIL,
    "content.public_views.book_detail": EDITORIAL_DETAIL,
    # A book's dated address: a 301 to the dateless canonical (redirect statuses
    # take the redirect contract), or the detail itself for a row whose synced
    # canonical is still the dated path.
    "content.public_views.book_dated_redirect": EDITORIAL_DETAIL,
    "content.public_views.person_detail": EDITORIAL_DETAIL,
    # An episode's canonical, or a 301 to it from another slug (redirect statuses
    # take the redirect contract).
    "content.public_views.podcast_detail": EDITORIAL_DETAIL,
    "content.public_views.podcast_transcript": EDITORIAL_DETAIL,
    "content.public_views.podcast_transcript_text": EDITORIAL_DETAIL,
    "content.public_views.wiki_detail": EDITORIAL_DETAIL,
    # Bare `/wiki/search` is the editorial Search topic; a `q` request is not
    # in any query grammar, so the results page it renders is never shared.
    "content.public_views.wiki_search": EDITORIAL_DETAIL,
    "content.public_views.wiki_graph": EDITORIAL_DETAIL,
    "content.public_views.wiki_special": EDITORIAL_DETAIL,
    "content.review_views.docs_home": EDITORIAL_DETAIL,
    "content.review_views.docs_page": EDITORIAL_DETAIL,
    "content.review_views.course_faq": EDITORIAL_DETAIL,
    "content.review_views.course_faq_module": EDITORIAL_DETAIL,
    "content.review_views.faq_course": PERMANENT_REDIRECT,
    "content.review_views.course_faq_slash_redirect": PERMANENT_REDIRECT,
    "content.review_views.faq_home": EDITORIAL_DETAIL,
    "content.review_views.slack": EDITORIAL_DETAIL,
    "content.review_views.welcome": EDITORIAL_DETAIL,
    "core.views.community_badge": EDITORIAL_DETAIL,
    "core.agent_eval_finder.agent_eval_tool_finder": EDITORIAL_DETAIL,
    "core.tools_views.parquet_viewer": EDITORIAL_DETAIL,
    # never_cache, and the recipient sees an owner-only share panel (f814dfab).
    "courses.views.certificate_page.certificate_page": PRIVATE_DYNAMIC,
    "core.mlops_scan.mlops_maturity_scan": EDITORIAL_DETAIL,
    "core.views.newsletter": EDITORIAL_DETAIL,
    "core.consulting.consulting": EDITORIAL_DETAIL,
    "core.views.sponsors": EDITORIAL_DETAIL,
    "core.views.tour": EDITORIAL_DETAIL,
    "courses.views.course.course_family_view": EDITORIAL_DETAIL,
    # Cohort-free course curriculum pages (module, lesson, module homework):
    # content-synced from course repos and purged on sync/deploy.
    "courses.views.shared_course.shared_lesson_view": EDITORIAL_DETAIL,
    "courses.views.shared_course.shared_module_view": EDITORIAL_DETAIL,
    "courses.views.module_homework.module_homework_view": EDITORIAL_DETAIL,
    # The Resources catalogue and a resource page: public and sitemap-listed; the
    # form carries no CSRF token and every POST reply marks itself private.
    "accounts.views.downloads.downloads_index": EDITORIAL_DETAIL,
    "accounts.views.downloads.download_detail": EDITORIAL_DETAIL,
    "accounts.views.downloads.download_providers_fragment": PUBLIC_CATALOG_DETAIL,
    # The gated PDF behind a one-time token in the query.
    "accounts.views.downloads.download_file": PRIVATE_DYNAMIC,
    # The registration section's provider buttons: the provider list and the
    # campaign's page, no CSRF token or viewer state (intake 59a84e14).
    "courses.views.registration.registration_providers_fragment_view": PUBLIC_CATALOG_DETAIL,
    # -- Public: hubs, feeds, sitemaps (registered selectors only, via
    # QUERY_ALLOWLISTS).
    "community_base.catalog.views.guide": PUBLIC_HUB_FEED,
    "community_base.catalog.views.llms": PUBLIC_HUB_FEED,
    "community_base.catalog.views.view": PUBLIC_HUB_FEED,
    "content.feeds.site_feed": PUBLIC_HUB_FEED,
    "content.public_views.collection_hub": PUBLIC_HUB_FEED,
    "content.public_views.event_banner": PUBLIC_HUB_FEED,
    "content.public_views.event_detail": PUBLIC_HUB_FEED,
    "content.public_views.event_detail_without_slug": PUBLIC_HUB_FEED,
    "content.public_views.event_registration_count": PUBLIC_HUB_FEED,
    "content.public_views.event_series_detail": PUBLIC_HUB_FEED,
    "content.public_views.events": PUBLIC_HUB_FEED,
    "content.public_views.events_past": PUBLIC_HUB_FEED,
    "content.public_views.podcast_episode_picture": PUBLIC_HUB_FEED,
    "content.social_images.views.social_redirect": PUBLIC_HUB_FEED,
    "content.public_views.person_social_image": PUBLIC_HUB_FEED,
    "content.public_views.podcast_hub": PUBLIC_HUB_FEED,
    "content.public_views.section_sitemap": PUBLIC_HUB_FEED,
    "content.public_views.wiki_feed": PUBLIC_HUB_FEED,
    "content.public_views.wiki_graph_json": PUBLIC_HUB_FEED,
    "content.public_views.wiki_hub": PUBLIC_HUB_FEED,
    "content.public_views.wiki_robots": PUBLIC_HUB_FEED,
    "content.public_views.wiki_search_json": PUBLIC_HUB_FEED,
    "content.public_views.wiki_sitemap": PUBLIC_HUB_FEED,
    "content.review_views.faq_course_json": PUBLIC_HUB_FEED,
    "content.review_views.faq_courses_json": PUBLIC_HUB_FEED,
    "core.views.home": PUBLIC_HUB_FEED,
    "core.views.indexnow_key": PUBLIC_HUB_FEED,
    "core.views.robots": PUBLIC_HUB_FEED,
    "core.views.sitemap": PUBLIC_HUB_FEED,
    # -- Public: anonymous-stable catalogue/detail surfaces (cohort-specific
    # paths stay private: shared lessons are canonical at the cohort-free
    # path, and a session/enrollment context makes the response private).
    "courses.views.course.course_view": PUBLIC_CATALOG_DETAIL,
    "courses.views.course_list.course_list": PUBLIC_CATALOG_DETAIL,
    # `/courses/projects` and its `?page=N` pages: identical for every
    # anonymous reader (staff-only review notes need a session, which
    # bypasses every shared cache). The assignment-scoped gallery routes
    # (`project_gallery_view`) carry viewer state and stay private below.
    "courses.views.site_project_gallery.site_project_gallery_view": PUBLIC_CATALOG_DETAIL,
    "courses.views.wrapped.wrapped_view": PUBLIC_CATALOG_DETAIL,
    # -- Public: code-owned permanent redirects (query follows the redirect
    # contract).
    "cadmin.legacy_urls.redirect_to_studio": PERMANENT_REDIRECT,
    "content.public_views.editorial_detail_alias_redirect": PERMANENT_REDIRECT,
    # The retired Astro build's Open Graph and QR images, moved to /images/academy/.
    "academy.views.legacy_image": PERMANENT_REDIRECT,
    # The slashless spelling of a published Academy page, one hop to its canonical.
    "academy.views.page_slash_redirect": PERMANENT_REDIRECT,
    # A session's cited ``slides/`` address, one hop to its deck (or the page).
    "academy.views.session_slides_redirect": PERMANENT_REDIRECT,
    "content.public_views.legacy_events_redirect": PERMANENT_REDIRECT,
    "content.public_views.event_series_slash_redirect": PERMANENT_REDIRECT,
    "content.public_views.permanent_public_redirect": PERMANENT_REDIRECT,
    "content.public_views.podcast_episode_short_redirect": PERMANENT_REDIRECT,
    "content.public_views.podcast_legacy_redirect": PERMANENT_REDIRECT,
    "content.public_views.podwiki_redirect": PERMANENT_REDIRECT,
    "core.views.management_slash_redirect": PERMANENT_REDIRECT,
    "courses.views.course_aliases.legacy_course_redirect": PERMANENT_REDIRECT,
    "courses.views.course_aliases.legacy_cmp_redirect": PERMANENT_REDIRECT,
    # The old ``/register/<campaign>`` links: a clean one is a shared 301 to
    # the course page; a tracked (``?src``/``?ref``) one is private.
    "courses.views.registration.legacy_registration_view": PERMANENT_REDIRECT,
    # Trailing-slash spellings of rendered detail pages: each resolves the record the
    # canonical serves and 301s to that canonical once, so the Location carries only the
    # stable public path plus the raw (credential-free) query.
    "content.public_views.event_detail_slash_alias": PERMANENT_REDIRECT,
    "content.public_views.wiki_slash_alias": PERMANENT_REDIRECT,
    "courses.views.course_aliases.course_page_slash_redirect": PERMANENT_REDIRECT,
    "courses.views.course_aliases.shared_lesson_slash_redirect": PERMANENT_REDIRECT,
    # The slashed spelling of one project evaluation form and of its add-review
    # action: a clean GET/HEAD is the usual one-hop 301; the action's 308 (a
    # stale tab's POST) is an unsafe-method response and so is never shared.
    "courses.views.course_aliases.project_review_slash_redirect": PERMANENT_REDIRECT,
    "courses.views.course_aliases.project_review_add_slash_redirect": PERMANENT_REDIRECT,
    # A course's old gallery paths (/courses/<course>/projects and
    # .../projects/all): a GET/HEAD one-hop 301 to /courses/projects?course=
    # that resolves only a visible course and emits stable slug/query values,
    # so the Location carries no viewer state.
    "courses.views.site_project_gallery.family_projects_redirect": PERMANENT_REDIRECT,
    "django.views.generic.base.RedirectView": PERMANENT_REDIRECT,
    # -- Operational: health, webhooks, jobs/mail ingress, token trackers.
    "api.openapi.spec.openapi_json_view": OPERATIONAL,
    "api.views.course_repository_webhooks.github_course_repository_webhook": OPERATIONAL,
    "api.views.health.health_view": OPERATIONAL,
    "community_base.content_sync.webhooks.github_webhook": OPERATIONAL,
    "content_sync.ci_trigger.content_sync": OPERATIONAL,
    "core.jobs_ingress.run_job": OPERATIONAL,
    "core.mail_canary.mail_canary_health": OPERATIONAL,
    "community_base.mail.callback_ingress.receive_callback": OPERATIONAL,
    "community_base.mail.views.tracking_click": OPERATIONAL,
    "community_base.mail.views.tracking_open": OPERATIONAL,
    # -- Private/dynamic: everything else, listed explicitly.  Registration,
    # capability-bearing URLs (unsubscribe tokens), participant/live Q&A,
    # cohort-scoped learner surfaces, accounts, Studio, admin, and APIs.
    "accounts.api.compatibility_account_identity": PRIVATE_DYNAMIC,
    "accounts.api.current_account_identity": PRIVATE_DYNAMIC,
    "accounts.views.account_settings.account_settings": PRIVATE_DYNAMIC,
    "community_base.coursework.certificate_reissue_views.name_correction_view": PRIVATE_DYNAMIC,
    "community_base.coursework.certificate_reissue_views.retry_certificate_reissue_view": (
        PRIVATE_DYNAMIC
    ),
    "accounts.views.account_toggles.toggle_dark_mode": PRIVATE_DYNAMIC,
    "accounts.views.account_toggles.update_account_toggle": PRIVATE_DYNAMIC,
    "accounts.views.continuity.explicit_reauthentication": PRIVATE_DYNAMIC,
    "accounts.views.course_interest.course_interest_confirm": PRIVATE_DYNAMIC,
    "accounts.views.course_interest.course_interest_subscribe": PRIVATE_DYNAMIC,
    "accounts.views.disabled.disabled": PRIVATE_DYNAMIC,
    "accounts.views.email_preferences.account_email_preferences": PRIVATE_DYNAMIC,
    "accounts.views.home_dismissals.dismiss_home_item": PRIVATE_DYNAMIC,
    "accounts.views.impersonation.admin_impersonation_exit": PRIVATE_DYNAMIC,
    "accounts.views.impersonation.stop_impersonating": PRIVATE_DYNAMIC,
    "accounts.views.login.SiteLoginView": PRIVATE_DYNAMIC,
    "accounts.views.signed_in.login_popup_done": PRIVATE_DYNAMIC,
    "accounts.views.social_connections.disconnect_social_account": PRIVATE_DYNAMIC,
    "accounts.views.social_connections.social_connections_moved": PRIVATE_DYNAMIC,
    "accounts.views.timezone.update_timezone_preference": PRIVATE_DYNAMIC,
    "accounts.views.verification_sent.SiteConfirmEmailView": PRIVATE_DYNAMIC,
    "accounts.views.verification_sent.verification_sent": PRIVATE_DYNAMIC,
    "accounts.views.welcome.welcome": PRIVATE_DYNAMIC,
    "accounts.views.welcome.profile_review": PRIVATE_DYNAMIC,
    "accounts.views.newsletter.newsletter_confirm": PRIVATE_DYNAMIC,
    # A queued newsletter signup's Relay outcome for its own signed token.
    "core.views.newsletter_status": PRIVATE_DYNAMIC,
    "allauth.account.views.AccountInactiveView": PRIVATE_DYNAMIC,
    "allauth.account.views.ConfirmEmailView": PRIVATE_DYNAMIC,
    "allauth.account.views.ConfirmLoginCodeView": PRIVATE_DYNAMIC,
    "allauth.account.views.EmailView": PRIVATE_DYNAMIC,
    "allauth.account.views.LoginView": PRIVATE_DYNAMIC,
    "allauth.account.views.LogoutView": PRIVATE_DYNAMIC,
    "allauth.account.views.PasswordChangeView": PRIVATE_DYNAMIC,
    "allauth.account.views.PasswordResetDoneView": PRIVATE_DYNAMIC,
    "allauth.account.views.PasswordResetFromKeyDoneView": PRIVATE_DYNAMIC,
    "allauth.account.views.PasswordResetFromKeyView": PRIVATE_DYNAMIC,
    "allauth.account.views.PasswordResetView": PRIVATE_DYNAMIC,
    "allauth.account.views.PasswordSetView": PRIVATE_DYNAMIC,
    "allauth.account.views.ReauthenticateView": PRIVATE_DYNAMIC,
    "allauth.account.views.SignupView": PRIVATE_DYNAMIC,
    "allauth.account.views.email_verification_sent": PRIVATE_DYNAMIC,
    "allauth.socialaccount.providers.google.views.LoginByTokenView": PRIVATE_DYNAMIC,
    "allauth.socialaccount.providers.oauth2.views.view": PRIVATE_DYNAMIC,
    "allauth.socialaccount.views.ConnectionsView": PRIVATE_DYNAMIC,
    "allauth.socialaccount.views.LoginCancelledView": PRIVATE_DYNAMIC,
    "allauth.socialaccount.views.LoginErrorView": PRIVATE_DYNAMIC,
    "allauth.socialaccount.views.SignupView": PRIVATE_DYNAMIC,
    "api.views.course_exports.course_criteria_yaml_view": PRIVATE_DYNAMIC,
    # Staff writes and reads for the project gallery and repository status.
    "api.views.project_gallery_admin.project_gallery_empty_audit_view": PRIVATE_DYNAMIC,
    "api.views.project_gallery_admin.project_gallery_titles_view": PRIVATE_DYNAMIC,
    "api.views.project_gallery_admin.project_submission_link_view": PRIVATE_DYNAMIC,
    "api.views.project_gallery_admin.project_submission_status_view": PRIVATE_DYNAMIC,
    "management_api.project_repo_views.project_repo_list": PRIVATE_DYNAMIC,
    "management_api.project_repo_views.project_repo_update": PRIVATE_DYNAMIC,
    "management_api.privacy_views.erasure_inspect": PRIVATE_DYNAMIC,
    "management_api.privacy_views.erasure_export": PRIVATE_DYNAMIC,
    "management_api.privacy_views.erasure_apply": PRIVATE_DYNAMIC,
    "management_api.privacy_views.erasure_delivery": PRIVATE_DYNAMIC,
    "accounts.views.erasure_download.landing": PRIVATE_DYNAMIC,
    "accounts.views.erasure_download.action": PRIVATE_DYNAMIC,
    "api.views.course_package_mail.course_package_mail_preview_view": PRIVATE_DYNAMIC,
    "api.views.course_package_mail.course_package_mail_test_send_view": PRIVATE_DYNAMIC,
    # Staff-token reset of an allowlisted test account (POST).
    "api.views.account_reset.reset_test_user_view": PRIVATE_DYNAMIC,
    "api.views.courses.course_detail_view": PRIVATE_DYNAMIC,
    "api.views.courses.courses_list_view": PRIVATE_DYNAMIC,
    "api.views.enrollment_certificates.bulk_update_enrollment_certificates_view": PRIVATE_DYNAMIC,
    "api.views.enrollment_graduates.graduates_data_view": PRIVATE_DYNAMIC,
    "api.views.homework_exports.homework_data_view": PRIVATE_DYNAMIC,
    "api.views.homeworks.homework_detail_by_slug_view": PRIVATE_DYNAMIC,
    "api.views.homeworks.homework_detail_view": PRIVATE_DYNAMIC,
    "api.views.homeworks.homework_score_by_slug_view": PRIVATE_DYNAMIC,
    "api.views.homeworks.homework_score_view": PRIVATE_DYNAMIC,
    "api.views.homeworks.homeworks_view": PRIVATE_DYNAMIC,
    "api.views.leaderboard_exports.leaderboard_data_view": PRIVATE_DYNAMIC,
    "api.views.project_exports.project_data_view": PRIVATE_DYNAMIC,
    "api.views.projects.project_assign_reviews_by_slug_view": PRIVATE_DYNAMIC,
    "api.views.projects.project_assign_reviews_view": PRIVATE_DYNAMIC,
    "api.views.projects.project_detail_by_slug_view": PRIVATE_DYNAMIC,
    "api.views.projects.project_detail_view": PRIVATE_DYNAMIC,
    "api.views.projects.project_score_by_slug_view": PRIVATE_DYNAMIC,
    "api.views.projects.project_score_view": PRIVATE_DYNAMIC,
    "api.views.projects.projects_view": PRIVATE_DYNAMIC,
    "api.views.questions.question_detail_view": PRIVATE_DYNAMIC,
    "api.views.questions.questions_view": PRIVATE_DYNAMIC,
    "api.views.registration_campaigns.registration_campaign_detail_view": PRIVATE_DYNAMIC,
    "api.views.registration_campaigns.registration_campaign_registrations_view": PRIVATE_DYNAMIC,
    "api.views.registration_campaigns.registration_campaign_move_to_waitlist_view": PRIVATE_DYNAMIC,
    "api.views.registration_campaigns.registration_campaigns_view": PRIVATE_DYNAMIC,
    "community_base.content_sync.studio.history": PRIVATE_DYNAMIC,
    "community_base.content_sync.studio.source_edit": PRIVATE_DYNAMIC,
    "community_base.content_sync.studio.source_sync": PRIVATE_DYNAMIC,
    "community_base.content_sync.studio.sources_list": PRIVATE_DYNAMIC,
    "community_base.content_sync.studio.worker": PRIVATE_DYNAMIC,
    "community_base.studio.impersonation.start": PRIVATE_DYNAMIC,
    "community_base.studio.impersonation.stop": PRIVATE_DYNAMIC,
    "community_base.studio.user_views.note_create": PRIVATE_DYNAMIC,
    "community_base.studio.user_views.note_delete": PRIVATE_DYNAMIC,
    "community_base.studio.user_views.note_edit": PRIVATE_DYNAMIC,
    "community_base.studio.user_views.user_detail": PRIVATE_DYNAMIC,
    "community_base.studio.user_views.user_export": PRIVATE_DYNAMIC,
    "community_base.studio.user_views.user_list": PRIVATE_DYNAMIC,
    "community_base.studio.user_views.user_tag_add": PRIVATE_DYNAMIC,
    "community_base.studio.user_views.user_tag_remove": PRIVATE_DYNAMIC,
    "community_base.studio.views.dashboard": PRIVATE_DYNAMIC,
    "community_base.studio.views.global_search": PRIVATE_DYNAMIC,
    # The wiki hub's live search: one JSON answer per typed term, never shared.
    "content.public_views.wiki_search_live": PRIVATE_DYNAMIC,
    "community_base.mail.catalog_studio.template_detail": PRIVATE_DYNAMIC,
    "community_base.mail.catalog_studio.template_list": PRIVATE_DYNAMIC,
    "community_base.mail.studio.deliveries_list": PRIVATE_DYNAMIC,
    "community_base.mail.studio.delivery_detail": PRIVATE_DYNAMIC,
    # t4442u route shadow: /studio/mail/mail/ resolves here first; same staff
    # surface as the package list view it mirrors, never shared.
    "studio.mail_views.deliveries_list": PRIVATE_DYNAMIC,
    "community_base.mail.views.public_unsubscribe": PRIVATE_DYNAMIC,
    "core.views.liveness": PRIVATE_DYNAMIC,
    "core.views.readiness": PRIVATE_DYNAMIC,
    "courses.admin.course.genmedia_approval_preview": PRIVATE_DYNAMIC,
    "courses.views.course_calendar.course_calendar_view": PRIVATE_DYNAMIC,
    "courses.views.course_enrollment.enrollment_view": PRIVATE_DYNAMIC,
    "courses.views.course_enrollment.update_enrollment_toggle": PRIVATE_DYNAMIC,
    "courses.views.course_leaderboard.leaderboard_complaint_view": PRIVATE_DYNAMIC,
    "courses.views.course_leaderboard.leaderboard_score_breakdown_view": PRIVATE_DYNAMIC,
    "courses.views.course_leaderboard.leaderboard_view": PRIVATE_DYNAMIC,
    # A signed-in learner's own POST toggle.
    "courses.views.course_leaderboard.toggle_leaderboard_public_profile_view": PRIVATE_DYNAMIC,
    "courses.views.referrals.referral_page_view": PRIVATE_DYNAMIC,
    "courses.views.referrals.referral_leaderboard_view": PRIVATE_DYNAMIC,
    "courses.views.referrals.referral_reward_download_view": PRIVATE_DYNAMIC,
    "courses.views.dashboard.dashboard_view": PRIVATE_DYNAMIC,
    "courses.views.homework.homework_view": PRIVATE_DYNAMIC,
    "courses.views.module_homework.save_embedded_answer": PRIVATE_DYNAMIC,
    "courses.views.homework_solution.homework_solution": PRIVATE_DYNAMIC,
    "courses.views.homework_statistics.homework_statistics": PRIVATE_DYNAMIC,
    "courses.views.homework_submissions.homework_submissions": PRIVATE_DYNAMIC,
    "courses.views.module.module_view": PRIVATE_DYNAMIC,
    "courses.views.module.update_unit_read_state": PRIVATE_DYNAMIC,
    "courses.views.project.project_view": PRIVATE_DYNAMIC,
    "courses.views.project_eval.projects_eval_view": PRIVATE_DYNAMIC,
    "courses.views.project_eval_actions.projects_eval_add": PRIVATE_DYNAMIC,
    "courses.views.project_eval_actions.projects_eval_delete": PRIVATE_DYNAMIC,
    "courses.views.project_eval_submit.projects_eval_submit": PRIVATE_DYNAMIC,
    "courses.views.project_results.project_results": PRIVATE_DYNAMIC,
    "courses.views.project_criteria.project_criteria": PRIVATE_DYNAMIC,
    "courses.views.project_criteria.project_guide": PRIVATE_DYNAMIC,
    "courses.views.project_statistics.project_statistics": PRIVATE_DYNAMIC,
    "courses.views.project_submissions.project_submissions": PRIVATE_DYNAMIC,
    "courses.views.site_project_gallery.project_gallery_view": PRIVATE_DYNAMIC,
    "courses.mcp_catalog.mcp_catalog": PRIVATE_DYNAMIC,
    "courses.views.registration.registration_campaign_view": PRIVATE_DYNAMIC,
    "courses.views.registration.registration_csrf_token_view": PRIVATE_DYNAMIC,
    "courses.views.registration.registration_pending_confirm_view": PRIVATE_DYNAMIC,
    "courses.views.self_paced.self_paced_stay_view": PRIVATE_DYNAMIC,
    "courses.views.self_paced.self_paced_rollover_view": PRIVATE_DYNAMIC,
    "courses.views.self_paced.continue_self_paced_view": PRIVATE_DYNAMIC,
    "courses.views.registration_confirmation.registration_confirm_view": (PRIVATE_DYNAMIC),
    "courses.views.registration_confirmation."
    "registration_confirmation_resend_view": PRIVATE_DYNAMIC,
    "courses.views.registration_confirmation."
    "registration_confirmation_fix_email_view": PRIVATE_DYNAMIC,
    "courses.views.registration_claim.registration_claim_view": PRIVATE_DYNAMIC,
    "courses.views.registration_claim.registration_claim_confirm_view": PRIVATE_DYNAMIC,
    "courses.views.unit.unit_view": PRIVATE_DYNAMIC,
    "courses.views.wrapped.user_wrapped_view": PRIVATE_DYNAMIC,
    "courses.views.wrapped.wrapped_share_create_view": PRIVATE_DYNAMIC,
    "courses.views.wrapped.wrapped_share_revoke_view": PRIVATE_DYNAMIC,
    "courses.views.wrapped.wrapped_share_click_view": PRIVATE_DYNAMIC,
    # A share link is public to whoever holds it but revocable, so a response
    # must never be stored: revoking has to take effect on the next request.
    "courses.views.wrapped.shared_wrapped_view": PRIVATE_DYNAMIC,
    "courses.views.wrapped.shared_wrapped_card_view": PRIVATE_DYNAMIC,
    "django.contrib.admin.options.add_view": PRIVATE_DYNAMIC,
    "django.contrib.admin.options.change_view": PRIVATE_DYNAMIC,
    "django.contrib.admin.options.changelist_view": PRIVATE_DYNAMIC,
    "django.contrib.admin.options.delete_view": PRIVATE_DYNAMIC,
    "django.contrib.admin.options.history_view": PRIVATE_DYNAMIC,
    "django.contrib.admin.sites.app_index": PRIVATE_DYNAMIC,
    "django.contrib.admin.sites.autocomplete_view": PRIVATE_DYNAMIC,
    "django.contrib.admin.sites.catch_all_view": PRIVATE_DYNAMIC,
    "django.contrib.admin.sites.i18n_javascript": PRIVATE_DYNAMIC,
    "django.contrib.admin.sites.login": PRIVATE_DYNAMIC,
    "django.contrib.admin.sites.logout": PRIVATE_DYNAMIC,
    "django.contrib.admin.sites.password_change_done": PRIVATE_DYNAMIC,
    "django.contrib.auth.views.LogoutView": PRIVATE_DYNAMIC,
    "django.contrib.contenttypes.views.shortcut": PRIVATE_DYNAMIC,
    "event_qna.studio_views.event_qna_cohost": PRIVATE_DYNAMIC,
    "event_qna.studio_views.event_qna_cohost_revoke": PRIVATE_DYNAMIC,
    "event_qna.studio_views.event_qna_detail": PRIVATE_DYNAMIC,
    "event_qna.studio_views.event_qna_moderate": PRIVATE_DYNAMIC,
    "event_qna.studio_views.event_qna_retry": PRIVATE_DYNAMIC,
    "event_qna.studio_views.event_qna_update": PRIVATE_DYNAMIC,
    "event_qna.views.public_qna": PRIVATE_DYNAMIC,
    "event_qna.views.public_series_qna": PRIVATE_DYNAMIC,
    "event_qna.views.qna_cohost_gate": PRIVATE_DYNAMIC,
    "event_qna.views.qna_host": PRIVATE_DYNAMIC,
    "event_qna.views.qna_present": PRIVATE_DYNAMIC,
    "event_qna.views.qna_qr": PRIVATE_DYNAMIC,
    "event_qna.views.qna_question": PRIVATE_DYNAMIC,
    "content.public_views.event_register": PRIVATE_DYNAMIC,
    "content.public_views.event_register_resend": PRIVATE_DYNAMIC,
    "events.series_registration_views.register": PRIVATE_DYNAMIC,
    "events.series_registration_views.cancel": PRIVATE_DYNAMIC,
    "events.series_registration_views.skip": PRIVATE_DYNAMIC,
    "content.public_views.event_quick_account": PRIVATE_DYNAMIC,
    "content.public_views.event_registration_verify": PRIVATE_DYNAMIC,
    "content.public_views.event_sign_in_dialog": PRIVATE_DYNAMIC,
    # This browser's own registration card (intake 7e1c92f6).
    "content.public_views.event_registration_card": PRIVATE_DYNAMIC,
    "content.public_views.event_join": PRIVATE_DYNAMIC,
    "event_qna.views.qna_questions": PRIVATE_DYNAMIC,
    "event_qna.views.qna_vote": PRIVATE_DYNAMIC,
    "loginas.views.user_login": PRIVATE_DYNAMIC,
    "loginas.views.user_logout": PRIVATE_DYNAMIC,
    "management_api.event_views.event_attendance": PRIVATE_DYNAMIC,
    "management_api.event_views.event_registration_totals": PRIVATE_DYNAMIC,
    "management_api.event_views.event_banner": PRIVATE_DYNAMIC,
    "management_api.event_views.event_pictures": PRIVATE_DYNAMIC,
    "management_api.event_views.event_picture_download": PRIVATE_DYNAMIC,
    "management_api.event_views.event_cancel": PRIVATE_DYNAMIC,
    "management_api.event_views.event_complete": PRIVATE_DYNAMIC,
    "management_api.event_views.event_launch": PRIVATE_DYNAMIC,
    "management_api.event_views.event_message": PRIVATE_DYNAMIC,
    "management_api.event_views.event_publish": PRIVATE_DYNAMIC,
    "management_api.event_views.event_registrants": PRIVATE_DYNAMIC,
    "management_api.event_views.event_reminders": PRIVATE_DYNAMIC,
    "management_api.event_views.series_attach": PRIVATE_DYNAMIC,
    "management_api.event_views.series_detach": PRIVATE_DYNAMIC,
    "management_api.event_views.speaker_update": PRIVATE_DYNAMIC,
    "management_api.peer_review_views.course_peer_review_assignments": PRIVATE_DYNAMIC,
    "management_api.peer_review_views.course_peer_reviews": PRIVATE_DYNAMIC,
    "management_api.course_sponsor_views.course_sponsors": PRIVATE_DYNAMIC,
    "management_api.course_sponsor_views.course_sponsors_set": PRIVATE_DYNAMIC,
    "management_api.testimonial_views.testimonial_set": PRIVATE_DYNAMIC,
    "management_api.project_enrichment_views.project_enrichment": PRIVATE_DYNAMIC,
    "management_api.project_enrichment_views.project_enrichment_set": PRIVATE_DYNAMIC,
    "management_api.project_enrichment_views.project_enrichment_import": PRIVATE_DYNAMIC,
    "management_api.project_enrichment_views.project_enrichment_missing": PRIVATE_DYNAMIC,
    "management_api.project_enrichment_views.project_facets_import": PRIVATE_DYNAMIC,
    "management_api.project_enrichment_views.project_facets_clear": PRIVATE_DYNAMIC,
    "management_api.project_enrichment_views.project_facets_vocabulary": PRIVATE_DYNAMIC,
    "management_api.project_enrichment_views.project_facets_queue": PRIVATE_DYNAMIC,
    "management_api.urls.project_facets_item": PRIVATE_DYNAMIC,
    "studio.project_enrichment_views.project_enrichment": PRIVATE_DYNAMIC,
    "studio.project_enrichment_views.project_enrichment_set": PRIVATE_DYNAMIC,
    "studio.project_enrichment_views.project_enrichment_import": PRIVATE_DYNAMIC,
    "studio.project_enrichment_views.project_enrichment_missing": PRIVATE_DYNAMIC,
    "studio.project_enrichment_views.project_facets_import": PRIVATE_DYNAMIC,
    "studio.project_enrichment_views.project_facets_clear": PRIVATE_DYNAMIC,
    "studio.project_enrichment_views.project_facets_vocabulary": PRIVATE_DYNAMIC,
    "studio.project_enrichment_views.project_facets_queue": PRIVATE_DYNAMIC,
    "studio.project_enrichment_views.project_facets": PRIVATE_DYNAMIC,
    "studio.project_enrichment_views.project_facets_set": PRIVATE_DYNAMIC,
    "management_api.urls.course_certificate_template": PRIVATE_DYNAMIC,
    "management_api.urls.credential_collection": PRIVATE_DYNAMIC,
    "management_api.urls.event_item": PRIVATE_DYNAMIC,
    "management_api.urls.event_qna_collection": PRIVATE_DYNAMIC,
    "management_api.urls.event_series_collection": PRIVATE_DYNAMIC,
    "management_api.urls.event_series_item": PRIVATE_DYNAMIC,
    "management_api.urls.events_collection": PRIVATE_DYNAMIC,
    "management_api.urls.operational_settings_collection": PRIVATE_DYNAMIC,
    "management_api.urls.site_navigation_collection": PRIVATE_DYNAMIC,
    "management_api.urls.site_settings_collection": PRIVATE_DYNAMIC,
    "management_api.urls.speakers_collection": PRIVATE_DYNAMIC,
    "management_api.urls.sponsor_collection": PRIVATE_DYNAMIC,
    "management_api.urls.sponsor_item": PRIVATE_DYNAMIC,
    "management_api.views.admin_health": PRIVATE_DYNAMIC,
    "management_api.views.credential_revoke": PRIVATE_DYNAMIC,
    "management_api.views.credential_rotate": PRIVATE_DYNAMIC,
    "management_api.views.event_identity_detail": PRIVATE_DYNAMIC,
    "management_api.views.event_identity_list": PRIVATE_DYNAMIC,
    "management_api.views.event_qna_cohost_create": PRIVATE_DYNAMIC,
    "management_api.views.event_qna_cohost_revoke": PRIVATE_DYNAMIC,
    "management_api.views.event_qna_moderate": PRIVATE_DYNAMIC,
    "management_api.views.event_qna_retry": PRIVATE_DYNAMIC,
    "management_api.views.oauth_provider_list": PRIVATE_DYNAMIC,
    "management_api.views.oauth_provider_update": PRIVATE_DYNAMIC,
    "management_api.views.sponsor_archive": PRIVATE_DYNAMIC,
    "management_api.views.sponsor_export": PRIVATE_DYNAMIC,
    "management_api.views.sponsor_reactivate": PRIVATE_DYNAMIC,
    "studio.event_views.event_attendance": PRIVATE_DYNAMIC,
    "studio.event_views.event_banner": PRIVATE_DYNAMIC,
    "studio.event_views.event_pictures": PRIVATE_DYNAMIC,
    "studio.event_views.event_picture_download": PRIVATE_DYNAMIC,
    "studio.event_views.event_cancel": PRIVATE_DYNAMIC,
    "studio.event_views.event_complete": PRIVATE_DYNAMIC,
    "studio.event_views.event_create": PRIVATE_DYNAMIC,
    "studio.event_views.event_detail": PRIVATE_DYNAMIC,
    "studio.event_views.event_list": PRIVATE_DYNAMIC,
    "studio.event_views.event_message": PRIVATE_DYNAMIC,
    "studio.event_views.event_publish": PRIVATE_DYNAMIC,
    "studio.event_views.event_registrants": PRIVATE_DYNAMIC,
    "studio.event_views.event_reminders": PRIVATE_DYNAMIC,
    "studio.event_views.event_update": PRIVATE_DYNAMIC,
    "studio.event_views.speaker_create": PRIVATE_DYNAMIC,
    "studio.event_views.speaker_list": PRIVATE_DYNAMIC,
    "studio.event_views.speaker_update": PRIVATE_DYNAMIC,
    "studio.event_views.series_attach": PRIVATE_DYNAMIC,
    "studio.event_views.series_create": PRIVATE_DYNAMIC,
    "studio.event_views.series_detail": PRIVATE_DYNAMIC,
    "studio.event_views.series_detach": PRIVATE_DYNAMIC,
    "studio.event_views.series_list": PRIVATE_DYNAMIC,
    "studio.event_views.series_update": PRIVATE_DYNAMIC,
    "studio.certificate_views.course_certificate_template": PRIVATE_DYNAMIC,
    "studio.certificate_views.course_certificate_template_write": PRIVATE_DYNAMIC,
    "management_api.urls.certificate_list": PRIVATE_DYNAMIC,
    "management_api.urls.cohort_certificate_preview": PRIVATE_DYNAMIC,
    "management_api.urls.cohort_certificate_issue": PRIVATE_DYNAMIC,
    "studio.certificate_views.certificates_page": PRIVATE_DYNAMIC,
    "studio.certificate_views.cohort_certificate_preview": PRIVATE_DYNAMIC,
    "studio.certificate_views.cohort_certificate_issue": PRIVATE_DYNAMIC,
    "studio.peer_review_views.course_peer_review_assignments": PRIVATE_DYNAMIC,
    "studio.peer_review_views.course_peer_reviews": PRIVATE_DYNAMIC,
    "studio.course_sponsor_views.course_sponsors": PRIVATE_DYNAMIC,
    "studio.course_sponsor_views.course_sponsors_set": PRIVATE_DYNAMIC,
    "studio.testimonial_views.testimonial_set": PRIVATE_DYNAMIC,
    "management_api.urls.course_catalog": PRIVATE_DYNAMIC,
    "management_api.catalog_views.course_catalog_list": PRIVATE_DYNAMIC,
    "studio.catalog_views.course_registration_totals": PRIVATE_DYNAMIC,
    "management_api.catalog_views.course_registration_totals": PRIVATE_DYNAMIC,
    "management_api.catalog_views.academy_report": PRIVATE_DYNAMIC,
    # Management credential downloads of a podcast episode's artwork.
    "management_api.podcast_views.episode_picture_download": PRIVATE_DYNAMIC,
    "management_api.podcast_views.episode_draft_picture_download": PRIVATE_DYNAMIC,
    "management_api.resource_views.resource_detail": PRIVATE_DYNAMIC,
    "management_api.resource_views.resource_list": PRIVATE_DYNAMIC,
    "studio.catalog_views.course_catalog_list": PRIVATE_DYNAMIC,
    "studio.catalog_views.course_catalog": PRIVATE_DYNAMIC,
    "studio.catalog_views.course_catalog_update": PRIVATE_DYNAMIC,
    "management_api.urls.cohort_project": PRIVATE_DYNAMIC,
    "studio.catalog_views.cohort_project": PRIVATE_DYNAMIC,
    "studio.catalog_views.cohort_project_update": PRIVATE_DYNAMIC,
    "management_api.urls.course_instructors": PRIVATE_DYNAMIC,
    "studio.instructor_views.course_instructors": PRIVATE_DYNAMIC,
    "studio.instructor_views.course_instructors_set": PRIVATE_DYNAMIC,
    "management_api.urls.course_self_paced": PRIVATE_DYNAMIC,
    "studio.self_paced_views.course_self_paced": PRIVATE_DYNAMIC,
    "studio.self_paced_views.course_self_paced_open": PRIVATE_DYNAMIC,
    "studio.views.audit_detail": PRIVATE_DYNAMIC,
    "studio.views.audit_export": PRIVATE_DYNAMIC,
    "studio.views.audit_list": PRIVATE_DYNAMIC,
    "studio.views.credential_list": PRIVATE_DYNAMIC,
    "studio.views.credential_revoke": PRIVATE_DYNAMIC,
    "studio.views.credential_rotate": PRIVATE_DYNAMIC,
    "studio.views.event_identity_detail": PRIVATE_DYNAMIC,
    "studio.views.event_identity_list": PRIVATE_DYNAMIC,
    "event_livestream.api_views.livestream_item": PRIVATE_DYNAMIC,
    "event_livestream.api_views.livestream_retry": PRIVATE_DYNAMIC,
    "event_livestream.api_views.rehearsal_collection": PRIVATE_DYNAMIC,
    "event_livestream.api_views.rehearsal_item": PRIVATE_DYNAMIC,
    "event_livestream.api_views.rehearsal_finish_view": PRIVATE_DYNAMIC,
    "event_livestream.api_views.rehearsal_cleanup_view": PRIVATE_DYNAMIC,
    "studio.views.event_launch": PRIVATE_DYNAMIC,
    "studio.views.event_livestream": PRIVATE_DYNAMIC,
    "studio.views.event_livestream_read": PRIVATE_DYNAMIC,
    "studio.views.event_livestream_retry": PRIVATE_DYNAMIC,
    "studio.views.home": PRIVATE_DYNAMIC,
    "studio.views.site_navigation": PRIVATE_DYNAMIC,
    "studio.views.site_settings": PRIVATE_DYNAMIC,
    "studio.views.sponsor_archive": PRIVATE_DYNAMIC,
    "studio.views.sponsor_detail": PRIVATE_DYNAMIC,
    "studio.views.sponsor_export": PRIVATE_DYNAMIC,
    "studio.views.sponsor_reactivate": PRIVATE_DYNAMIC,
    "studio.views.sponsors": PRIVATE_DYNAMIC,
    "studio_courses.urls.course_list_slash_redirect": PRIVATE_DYNAMIC,
    "studio_courses.views.campaigns.campaign_create": PRIVATE_DYNAMIC,
    "studio_courses.views.campaigns.campaign_edit": PRIVATE_DYNAMIC,
    "studio_courses.views.campaigns.campaign_registrations": PRIVATE_DYNAMIC,
    "studio_courses.views.course_admin.course_admin": PRIVATE_DYNAMIC,
    "studio_courses.views.course_admin.course_list": PRIVATE_DYNAMIC,
    "studio_courses.views.enrollment.enrollment_edit": PRIVATE_DYNAMIC,
    "studio_courses.views.enrollment.enrollments_list": PRIVATE_DYNAMIC,
    "studio_courses.views.enrollment.leaderboard_complaint_resolve": PRIVATE_DYNAMIC,
    "studio_courses.views.enrollment.leaderboard_complaints": PRIVATE_DYNAMIC,
    "studio_courses.views.homework.homework_clear_correct_answers": PRIVATE_DYNAMIC,
    "studio_courses.views.homework.homework_close": PRIVATE_DYNAMIC,
    "studio_courses.views.homework.homework_extend_deadline": PRIVATE_DYNAMIC,
    "studio_courses.views.homework.homework_notify_scores": PRIVATE_DYNAMIC,
    "studio_courses.views.homework.homework_open": PRIVATE_DYNAMIC,
    "studio_courses.views.homework.homework_rescore": PRIVATE_DYNAMIC,
    "studio_courses.views.homework.homework_save_answers": PRIVATE_DYNAMIC,
    "studio_courses.views.homework.homework_score": PRIVATE_DYNAMIC,
    "studio_courses.views.homework.homework_set_correct_answers": PRIVATE_DYNAMIC,
    "studio_courses.views.homework.homework_submission_edit": PRIVATE_DYNAMIC,
    "studio_courses.views.homework.homework_submissions": PRIVATE_DYNAMIC,
    "studio_courses.views.observability.cloudwatch_dashboard": PRIVATE_DYNAMIC,
    "studio_courses.views.project_criteria.project_criteria_settings": PRIVATE_DYNAMIC,
    "studio_courses.views.projects.project_assign_reviews": PRIVATE_DYNAMIC,
    "studio_courses.views.projects.project_extend_deadline": PRIVATE_DYNAMIC,
    "studio_courses.views.projects.project_score": PRIVATE_DYNAMIC,
    "studio_courses.views.projects.project_submission_edit": PRIVATE_DYNAMIC,
    "studio_courses.views.projects.project_submissions": PRIVATE_DYNAMIC,
    "studio_courses.views.signup_events.signup_events": PRIVATE_DYNAMIC,
    "unfold.admin.changelist_view": PRIVATE_DYNAMIC,
    "unfold.sites.index": PRIVATE_DYNAMIC,
    "unfold.sites.password_change": PRIVATE_DYNAMIC,
    "unfold.sites.search": PRIVATE_DYNAMIC,
}

#: Package announcement views.  The package mounts them only when the site
#: configures ``SERVICE_ANNOUNCEMENT_ADAPTER``, so the registry classifies
#: them under exactly the same condition: an entry for a route that does not
#: resolve fails the stale-entry guard, a missing entry for one that does
#: fails the completeness guard.
ANNOUNCEMENT_ROUTE_CLASSES: dict[str, str] = {
    "community_base.mail.announcement_views.announcement_list": PRIVATE_DYNAMIC,
    "community_base.mail.announcement_views.announcement_compose": PRIVATE_DYNAMIC,
    "community_base.mail.announcement_views.announcement_detail": PRIVATE_DYNAMIC,
}


def announcement_route_classes(*, adapter_configured: bool) -> dict[str, str]:
    """The announcement route classes that apply to this site's configuration."""

    return dict(ANNOUNCEMENT_ROUTE_CLASSES) if adapter_configured else {}


def _announcement_adapter_configured() -> bool:
    from django.conf import settings

    return bool(
        (getattr(settings, "COMMUNITY_BASE", None) or {}).get("SERVICE_ANNOUNCEMENT_ADAPTER")
    )


ROUTE_CACHE_CLASSES.update(
    announcement_route_classes(adapter_configured=_announcement_adapter_configured())
)

#: View paths registered by reviewed development-only URLconfs
#: (``core.tests.seo_fixture_urls``).  The registry-completeness test allows
#: exactly these to exist without appearing in the production resolver.
TEST_SURFACE_VIEWS: set[str] = set()


def register_test_surface_views(classes: dict[str, str]) -> None:
    """Register fixture views from a test-only URLconf into the registry.

    Production code must not call this; it exists so the mounted middleware
    matrix in ``core.tests`` exercises the real registry lookup instead of a
    mock, while the completeness test keeps these entries out of the
    production classification contract.
    """

    for view_path, cache_class in classes.items():
        if cache_class not in SHAREABLE_CACHE_CLASSES:
            raise ValueError(f"test-surface views must map to a shareable class: {view_path}")
        ROUTE_CACHE_CLASSES[view_path] = cache_class
        TEST_SURFACE_VIEWS.add(view_path)


def request_query_keys(raw_query_string: str) -> frozenset[str]:
    """Decode the raw query string's keys without ever raising.

    The raw environment string is parsed, never ``request.GET``, which raises
    on non-ASCII raw bytes.  Undecodable bytes become replacement characters,
    which can only make a key *fail* the allowlist — the fail-closed direction.
    """

    return frozenset(key for key, _value in parse_qsl(raw_query_string, keep_blank_values=True))
