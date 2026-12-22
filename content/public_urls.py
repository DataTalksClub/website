from django.urls import path, re_path

from core.page_routes import page_routes
from event_qna import views as qna_views

from . import download_views, legal_views, other_projects, public_views
from .book_routes import DATED_BOOK_SLUG_PATTERN
from .podcast_routes import EPISODE_PATTERN, SEASON_PATTERN
from .social_images import views as social_views

#: In-app social (og:image) cards, ``content.social_images``: each subject's
#: ``<base>`` redirects to ``<base>/<digest>.png``.  They come first, so
#: ``/events/<id>/social`` is not read as an event slug and
#: ``/courses/<slug>/social`` not as a cohort.
_SOCIAL_SUBJECTS = (
    ("event", r"events/(?P<key>[1-9][0-9]*)"),
    ("podcast", r"podcast/(?P<key>[-a-zA-Z0-9_]+)"),
    ("course", r"courses/(?P<key>[-a-zA-Z0-9_]+)"),
    ("article", r"blog/(?P<key>[-a-zA-Z0-9_]+)"),
    ("series", r"series/(?P<key>[-a-zA-Z0-9_]+)"),
    ("page", r"social/(?P<key>[a-z]+)"),
)
social_urlpatterns = []
for _kind, _prefix in _SOCIAL_SUBJECTS:
    _base = _prefix if _kind == "page" else f"{_prefix}/social"
    social_urlpatterns += [
        re_path(
            rf"^{_base}$",
            social_views.social_redirect,
            {"kind": _kind},
            name=f"social-{_kind}",
        ),
        re_path(
            rf"^{_base}/(?P<digest>[0-9a-f]{{20}})\.png$",
            social_views.social_image,
            {"kind": _kind},
            name=f"social-{_kind}-image",
        ),
    ]
# ``/events/<id>/social.png`` named the banner-composited card for a few hours
# before the in-app cards; links that unfurled with it now reach the card.
social_urlpatterns.append(
    re_path(
        r"^events/(?P<key>[1-9][0-9]*)/social\.png$",
        social_views.social_redirect,
        {"kind": "event"},
        name="social-event-legacy-png",
    )
)

urlpatterns = [
    *social_urlpatterns,
    *page_routes("projects", other_projects.directory, name="other-projects"),
    path("terms", legal_views.terms, name="terms"),
    path("terms/", public_views.permanent_public_redirect, {"target": "/terms"}),
    path("privacy", legal_views.privacy, name="privacy"),
    path("privacy/", public_views.permanent_public_redirect, {"target": "/privacy"}),
    path("impressum", legal_views.impressum, name="impressum"),
    path(
        "impressum/",
        public_views.permanent_public_redirect,
        {"target": "/impressum"},
    ),
    path("blog", public_views.collection_hub, {"collection": "articles"}, name="articles"),
    path("articles", public_views.permanent_public_redirect, {"target": "/blog"}),
    path("articles/", public_views.permanent_public_redirect, {"target": "/blog"}),
    path("articles.html", public_views.permanent_public_redirect, {"target": "/blog"}),
    path("blog/", public_views.permanent_public_redirect, {"target": "/blog"}),
    path(
        "blog/ai-dev-tools-zoomcamp-2025-free-course-to-master-coding-assistants-agents-and-automation.html",
        public_views.permanent_public_redirect,
        {"target": "/blog/ai-dev-tools-zoomcamp.html"},
    ),
    path(
        "blog/guide-to-",
        public_views.permanent_public_redirect,
        {"target": "/blog/guide-to-free-online-courses-at-datatalks-club.html"},
    ),
    path(
        "blog/ai-engineering-with-alexey.html",
        public_views.permanent_public_redirect,
        {"target": "/academy/guides/ai-engineering-vs-agentic-engineering"},
    ),
    path("blog/<path:slug>.html", public_views.article_detail, name="public-article"),
    path(
        "blog/<path:slug>",
        public_views.editorial_detail_alias_redirect,
        {"collection": "article"},
    ),
    path("podcast", public_views.podcast_hub, name="podcast"),
    path("podcast.html", public_views.permanent_public_redirect, {"target": "/podcast"}),
    path("podcast/", public_views.permanent_public_redirect, {"target": "/podcast"}),
    # Explicit lost-backlink aliases; the retired flat and fused spellings below
    # resolve the rest through the catalogue.
    path(
        "podcast/s03e07-market-yourself.html",
        public_views.permanent_public_redirect,
        {"target": "/podcast/s03/e07-developer-personal-brand-learn-in-public"},
    ),
    path(
        "podcast/developer-personal-brand-learn-in-public.html",
        public_views.permanent_public_redirect,
        {"target": "/podcast/s03/e07-developer-personal-brand-learn-in-public"},
    ),
    path(
        "podcast/s04e01-from-swe-to-ml.html",
        public_views.permanent_public_redirect,
        {"target": "/podcast/s04/e01-from-software-engineer-to-machine-learning"},
    ),
    path(
        "podcast/from-software-engineer-to-machine-learning.html",
        public_views.permanent_public_redirect,
        {"target": "/podcast/s04/e01-from-software-engineer-to-machine-learning"},
    ),
    path(
        "podcast/s10e04-lessons-learned-about-data-&-ai-at-enterprises.html",
        public_views.permanent_public_redirect,
        {"target": "/podcast/s10/e04-scaling-enterprise-ai-mlops-data-first-strategy"},
    ),
    path(
        "podcast/s09e03-getting-data-engineering-job-(summary-and-q&a).html",
        public_views.permanent_public_redirect,
        {"target": "/podcast/s09/e03-get-data-engineering-job-prep-and-interview"},
    ),
    path(
        "podcast/s21e09-from-theme-parks-to-tesla-building-data-products-that-work.html",
        public_views.permanent_public_redirect,
        {"target": "/events/428/from-theme-parks-to-tesla-building-data-products-that-work"},
    ),
    # Podcast seasons and episodes (``content.podcast_routes``): ``/podcast/s18`` and
    # ``/podcast/s18/e09-<slug>``.  The season and episode numbers are the identity and
    # the slug is cosmetic, so the short ``/podcast/s18/e09`` form and any other slug
    # redirect permanently to the canonical.  The retired flat and fused episode
    # spellings below resolve through the same catalogue; the four explicit
    # aliases above stay for the two backlinks that predate the catalogue.
    re_path(
        rf"^podcast/{SEASON_PATTERN}/?$",
        public_views.podcast_hub,
        name="podcast-season",
    ),
    # Generated episode pictures (``content.podcast_pictures``), keyed by the
    # episode's source slug.  ``/podcast/<slug>/social`` is the in-app social
    # card now (``social_urlpatterns`` above), no longer the stored picture.
    re_path(
        r"^podcast/(?P<slug>[-a-zA-Z0-9_]+)/(?P<route>picture|poster)$",
        public_views.podcast_episode_picture,
        name="public-podcast-episode-picture",
    ),
    re_path(
        rf"^podcast/{SEASON_PATTERN}/{EPISODE_PATTERN}-(?P<slug>[-a-zA-Z0-9_]+)/?$",
        public_views.podcast_detail,
        name="public-podcast",
    ),
    re_path(
        rf"^podcast/{SEASON_PATTERN}/{EPISODE_PATTERN}(?:-(?P<slug>[-a-zA-Z0-9_]+))?/transcript/?$",
        public_views.podcast_transcript,
        name="public-podcast-transcript",
    ),
    re_path(
        rf"^podcast/{SEASON_PATTERN}/{EPISODE_PATTERN}-(?P<slug>[-a-zA-Z0-9_]+)/transcript\.txt$",
        public_views.podcast_transcript_text,
        name="public-podcast-transcript-text",
    ),
    re_path(
        rf"^podcast/{SEASON_PATTERN}/{EPISODE_PATTERN}/?$",
        public_views.podcast_episode_short_redirect,
        name="public-podcast-short-redirect",
    ),
    # Retired flat episode addresses the old static site served --
    # ``/podcast/<slug>.html``, the bare ``/podcast/<slug>``, and the fused
    # ``/podcast/sNNeNN-<slug>[.html]`` and ``/podcast/sNNeNN/<slug>``
    # spellings.  Each resolves through the episode catalogue and redirects
    # permanently to the canonical; a slug with no episode behind it is a
    # real 404.  They sit after every canonical podcast route, so no listed
    # hub, season, episode, transcript, or picture path can fall into them.
    re_path(
        r"^podcast/(?P<slug>[-a-zA-Z0-9_.]+)\.html$",
        public_views.podcast_legacy_redirect,
        name="public-podcast-legacy-html",
    ),
    re_path(
        r"^podcast/(?P<fused>s[0-9]{2,4}e[0-9]{2,4})/(?P<slug>[-a-zA-Z0-9_.]+)/?$",
        public_views.podcast_legacy_redirect,
        name="public-podcast-legacy-fused-path",
    ),
    re_path(
        r"^podcast/(?P<slug>[-a-zA-Z0-9_.]+)/?$",
        public_views.podcast_legacy_redirect,
        name="public-podcast-legacy-flat",
    ),
    path("books", public_views.collection_hub, {"collection": "books"}, name="books"),
    path("books.html", public_views.permanent_public_redirect, {"target": "/books"}),
    path("books/", public_views.permanent_public_redirect, {"target": "/books"}),
    # A book answers at its dateless address (content.book_routes).  The dated address
    # every book was first published under -- with ``.html``, bare, or with a trailing
    # slash -- is a permanent redirect resolved from the book's source slug, so it
    # precedes the detail route and the alias catch-all.
    re_path(
        rf"^books/(?P<source_slug>{DATED_BOOK_SLUG_PATTERN})(?:\.html|/)?$",
        public_views.book_dated_redirect,
        name="public-book-dated-redirect",
    ),
    path("books/<path:slug>.html", public_views.book_detail, name="public-book"),
    path(
        "books/<path:slug>",
        public_views.editorial_detail_alias_redirect,
        {"collection": "book"},
    ),
    path(
        "resources/<slug:slug>.pdf",
        download_views.worksheet_pdf,
        name="download-worksheet-pdf",
    ),
    path("people", public_views.collection_hub, {"collection": "people"}, name="people"),
    path("people.html", public_views.permanent_public_redirect, {"target": "/people"}),
    path("people/", public_views.permanent_public_redirect, {"target": "/people"}),
    path(
        "people/<slug>/social.png",
        public_views.person_social_image,
        name="public-person-social",
    ),
    path(
        "people/aleksandrkim.html",
        public_views.person_detail,
        {"slug": "aleksandrkim"},
        name="person-aleksandr-kim",
    ),
    path("people/<path:slug>.html", public_views.person_detail, name="public-person"),
    path(
        "people/<path:slug>",
        public_views.editorial_detail_alias_redirect,
        {"collection": "person"},
    ),
    path("events", public_views.events, name="events"),
    path("events.html", public_views.legacy_events_redirect),
    path("events/", public_views.permanent_public_redirect, {"target": "/events"}),
    path("events/past", public_views.events_past, name="events-past"),
    path("events/past/", public_views.permanent_public_redirect, {"target": "/events/past"}),
    path(
        "events/series/<slug:slug>",
        public_views.event_series_detail,
        name="event-series-detail",
    ),
    path(
        "events/series/<slug:slug>/",
        public_views.event_series_slash_redirect,
        name="event-series-slash-redirect",
    ),
    # Event-linked Q&A routes must precede the generic event detail route.  The
    # public numeric ID and current title slug remain the only Event lookup
    # inputs; the slug is cosmetic and stale spellings redirect on HTML only.
    path(
        "events/series/qna/<uuid:room_id>/",
        qna_views.public_series_qna,
        name="public-series-qna",
    ),
    re_path(
        r"^events/(?P<event_id>[1-9][0-9]*)/(?P<slug>[-a-zA-Z0-9_]+)/qna/$",
        qna_views.public_qna,
        name="public-event-qna",
    ),
    re_path(
        r"^events/(?P<event_id>[1-9][0-9]*)/(?P<slug>[-a-zA-Z0-9_]+)/qna/api/questions/$",
        qna_views.qna_questions,
        name="public-event-qna-questions",
    ),
    re_path(
        r"^events/(?P<event_id>[1-9][0-9]*)/(?P<slug>[-a-zA-Z0-9_]+)/qna/api/questions/(?P<question_id>[-A-Za-z0-9_]+)/$",
        qna_views.qna_question,
        name="public-event-qna-question",
    ),
    re_path(
        r"^events/(?P<event_id>[1-9][0-9]*)/(?P<slug>[-a-zA-Z0-9_]+)/qna/api/questions/(?P<question_id>[-A-Za-z0-9_]+)/vote/$",
        qna_views.qna_vote,
        name="public-event-qna-vote",
    ),
    re_path(
        r"^events/(?P<event_id>[1-9][0-9]*)/(?P<slug>[-a-zA-Z0-9_]+)/qna/cohost/(?P<name>[a-zA-Z0-9-]+)/$",
        qna_views.qna_cohost_gate,
        name="public-event-qna-cohost",
    ),
    re_path(
        r"^events/(?P<event_id>[1-9][0-9]*)/(?P<slug>[-a-zA-Z0-9_]+)/qna/host/$",
        qna_views.qna_host,
        name="public-event-qna-host",
    ),
    re_path(
        r"^events/(?P<event_id>[1-9][0-9]*)/(?P<slug>[-a-zA-Z0-9_]+)/qna/present/$",
        qna_views.qna_present,
        name="public-event-qna-present",
    ),
    re_path(
        r"^events/(?P<event_id>[1-9][0-9]*)/(?P<slug>[-a-zA-Z0-9_]+)/qna/qr\.(?P<kind>svg|png)$",
        qna_views.qna_qr,
        name="public-event-qna-qr",
    ),
    re_path(
        r"^events/(?P<event_id>[1-9][0-9]*)/banner$",
        public_views.event_banner,
        name="public-event-banner",
    ),
    path(
        "events/registration/verify",
        public_views.event_registration_verify,
        name="public-event-registration-verify",
    ),
    re_path(
        r"^events/(?P<event_id>[1-9][0-9]*)/(?P<slug>[-a-zA-Z0-9_]+)/register/account$",
        public_views.event_quick_account,
        name="public-event-quick-account",
    ),
    re_path(
        r"^events/(?P<event_id>[1-9][0-9]*)/(?P<slug>[-a-zA-Z0-9_]+)/register/resend$",
        public_views.event_register_resend,
        name="public-event-register-resend",
    ),
    re_path(
        r"^events/(?P<event_id>[1-9][0-9]*)/sign-in-dialog$",
        public_views.event_sign_in_dialog,
        name="public-event-sign-in-dialog",
    ),
    re_path(
        r"^events/(?P<event_id>[1-9][0-9]{0,9})/join/online$",
        public_views.event_join,
        name="public-event-join",
    ),
    re_path(
        r"^events/(?P<event_id>[1-9][0-9]*)/registration-card$",
        public_views.event_registration_card,
        name="public-event-registration-card",
    ),
    re_path(
        r"^events/(?P<event_id>[1-9][0-9]*)/registration-count$",
        public_views.event_registration_count,
        name="public-event-registration-count",
    ),
    re_path(
        r"^events/(?P<event_id>[1-9][0-9]*)/(?P<slug>[-a-zA-Z0-9_]+)/register$",
        public_views.event_register,
        name="public-event-register",
    ),
    re_path(
        r"^events/(?P<event_id>[1-9][0-9]*)/(?P<slug>[-a-zA-Z0-9_]+)$",
        public_views.event_detail,
        name="public-event",
    ),
    re_path(
        r"^events/(?P<event_id>[1-9][0-9]*)$",
        public_views.event_detail_without_slug,
        name="public-event-without-slug",
    ),
    # The trailing-slash spellings of the two detail routes above are one-hop permanent
    # redirects to the numeric/current-slug canonical (links with a CDN-added slash exist in
    # the wild).  They never render, so the canonical stays the only 200.
    re_path(
        r"^events/(?P<event_id>[1-9][0-9]*)/(?P<slug>[-a-zA-Z0-9_]+)/$",
        public_views.event_detail_slash_alias,
        name="public-event-slash-redirect",
    ),
    re_path(
        r"^events/(?P<event_id>[1-9][0-9]*)/$",
        public_views.event_detail_slash_alias,
        name="public-event-without-slug-slash-redirect",
    ),
    path("wiki", public_views.wiki_hub, name="wiki-home"),
    path("wiki/", public_views.permanent_public_redirect, {"target": "/wiki"}),
    path("wiki/search-corpus.json", public_views.wiki_search_json, name="wiki-search-json"),
    path("wiki/search", public_views.wiki_search, name="wiki-search"),
    path("wiki/search.json", public_views.wiki_search_live, name="wiki-search-live"),
    path("wiki/graph", public_views.wiki_graph, name="wiki-graph"),
    path("wiki/graph/graph.json", public_views.wiki_graph_json, name="wiki-graph-json"),
    path("wiki/special-pages", public_views.wiki_special, name="wiki-special"),
    path(
        "wiki/special-pages/<slug:category>",
        public_views.wiki_special,
        name="wiki-special-category",
    ),
    path("wiki/feed.xml", public_views.wiki_feed, name="wiki-feed"),
    path("wiki/sitemap.xml", public_views.wiki_sitemap, name="wiki-sitemap"),
    path("wiki/robots.txt", public_views.wiki_robots, name="wiki-robots"),
    path("wiki/assets/<path:asset>", public_views.wiki_asset, name="wiki-asset"),
    # One trailing slash on a rendered Wiki page redirects to it in one hop; declared ahead
    # of the editorial detail catch-all, which would otherwise read the slash as a slug.
    re_path(
        r"^wiki/(?P<slug>.+?)/$",
        public_views.wiki_slash_alias,
        name="public-wiki-slash-redirect",
    ),
    path("wiki/<path:slug>", public_views.wiki_detail, name="public-wiki"),
    path("tools", public_views.permanent_public_redirect, {"target": "/wiki"}),
    path("tools/", public_views.permanent_public_redirect, {"target": "/wiki"}),
    path("tools/modelstore.html", public_views.permanent_public_redirect, {"target": "/wiki"}),
    path("tools/obsei.html", public_views.permanent_public_redirect, {"target": "/wiki"}),
    path(
        "conferences/2021-feb.html",
        public_views.permanent_public_redirect,
        {"target": "/events/past"},
    ),
    path(
        "conferences/2021-summer-marathon.html",
        public_views.permanent_public_redirect,
        {"target": "/events/past"},
    ),
    path("conferences", public_views.permanent_public_redirect, {"target": "/events/past"}),
    path("conferences/", public_views.permanent_public_redirect, {"target": "/events/past"}),
    # Retired root pages of the old static site (lost-backlink check, 6 Dec 2026).
    path("index.html", public_views.permanent_public_redirect, {"target": "/"}),
    path("support.html", public_views.permanent_public_redirect, {"target": "/slack"}),
    path("tools.html", public_views.permanent_public_redirect, {"target": "/wiki"}),
    path("support", public_views.permanent_public_redirect, {"target": "/slack"}),
    path("support/", public_views.permanent_public_redirect, {"target": "/slack"}),
    path("podwiki", public_views.podwiki_redirect, name="podwiki-home-redirect"),
    path("podwiki/", public_views.podwiki_redirect, name="podwiki-slash-redirect"),
    path("podwiki/<path:rest>", public_views.podwiki_redirect, name="podwiki-redirect"),
    path(
        "images/events/banners/<str:scope>/<str:filename>",
        public_views.event_banner_object,
        name="public-event-banner-object",
    ),
    path(
        "images/_w/<int:width>/<str:digest>/<path:media_path>.webp",
        public_views.media_variant,
        name="public-media-variant",
    ),
    path("images/<path:media_path>", public_views.media, name="public-media"),
]
