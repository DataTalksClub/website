from django.urls import path, re_path

from content.public_views import permanent_public_redirect

from . import api, views

app_name = "academy"
urlpatterns = [
    path("", views.page, name="home"),
    path("sitemap.xml", views.sitemap, name="sitemap"),
    path("layoff-proof/", views.layoff_proof, name="layoff_proof"),
    # The forms' own endpoints (``academy.api``) and the emailed syllabus link.
    path("api/signup", api.signup, name="api_signup"),
    path("api/confirm", api.confirm, name="api_confirm"),
    path("api/pageview", api.pageview, name="api_pageview"),
    re_path(
        r"^syllabus/(?P<name>[a-z0-9][a-z0-9-]*-(?:en|de))\.pdf$", api.syllabus, name="syllabus"
    ),
    # The name search answers give the comparison of German AI bootcamps.
    path(
        "ai-courses-germany/",
        permanent_public_redirect,
        {"target": "/academy/guides/ai-bootcamps-germany-experienced-developers/"},
    ),
    re_path(
        r"^(?P<name>(?:og|qr)/[a-z0-9-]+\.(?:png|svg))$", views.legacy_image, name="legacy_image"
    ),
    re_path(r"^sessions/(?P<name>[a-z0-9][a-z0-9-]*)\.ics$", views.calendar, name="calendar"),
    # A session's slides address (cited by answer engines) moves to its deck.
    re_path(
        r"^(?P<path>sessions/[a-z0-9][a-z0-9-]*/)slides(?:/|\.pdf)?$",
        views.session_slides_redirect,
        name="session_slides_redirect",
    ),
    # The public short overview; any other file under a program is no route.
    re_path(
        r"^(?P<name>[a-z0-9][a-z0-9-]*)/(?P<filename>overview(?:-de)?\.pdf)$",
        views.overview_pdf,
        name="overview_pdf",
    ),
    re_path(r"^(?P<path>(?:[a-z0-9][a-z0-9-]*/){1,2})$", views.page, name="page"),
    re_path(
        r"^(?P<path>(?:[a-z0-9][a-z0-9-]*/){0,1}[a-z0-9][a-z0-9-]*)$",
        views.page_slash_redirect,
        name="page_slash_redirect",
    ),
]
