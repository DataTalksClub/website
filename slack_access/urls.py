from django.urls import path

from . import join_code_views, join_methods, views

app_name = "slack-access"
urlpatterns = [
    path("", views.application, name="application"),
    path("vouch/<uuid:key>/", views.vouch, name="vouch"),
    # The join pages (#670): a simple method chooser, then one page per
    # method. The slashless twins redirect, so a link sent without the slash
    # keeps working.
    path("join", views.slash_redirect, {"name": "slack-access:join"}, name="join-slashless"),
    path("join/", join_methods.join, name="join"),
    path(
        "join/vouch",
        views.slash_redirect,
        {"name": "slack-access:join-vouch"},
        name="join-vouch-slashless",
    ),
    path("join/vouch/", join_methods.join_vouch, name="join-vouch"),
    path(
        "join/linkedin",
        views.slash_redirect,
        {"name": "slack-access:join-linkedin"},
        name="join-linkedin-slashless",
    ),
    path("join/linkedin/", join_methods.join_linkedin, name="join-linkedin"),
    path(
        "join/code",
        views.slash_redirect,
        {"name": "slack-access:join-code"},
        name="join-code-slashless",
    ),
    path("join/code/", join_code_views.join_code, name="join-code"),
    path("invite/", views.member_invite, name="invite"),
    path("redeem/<str:token>/", views.redeem, name="redeem"),
    path("appeal/", views.appeal, name="appeal"),
]
