from django.urls import path

from core.page_routes import page_routes

from . import join_code_views, join_methods, views

app_name = "slack-access"
urlpatterns = [
    path("community/slack", views.application, name="application"),
    *page_routes("community/slack/vouch/<uuid:key>", views.vouch, name="vouch"),
    *page_routes("community/slack/join", join_methods.join, name="join"),
    *page_routes("community/slack/join/vouch", join_methods.join_vouch, name="join-vouch"),
    *page_routes("community/slack/join/linkedin", join_methods.join_linkedin, name="join-linkedin"),
    *page_routes("community/slack/join/code", join_code_views.join_code, name="join-code"),
    *page_routes("community/slack/invite", views.member_invite, name="invite"),
    *page_routes("community/slack/redeem/<str:token>", views.redeem, name="redeem"),
    *page_routes("community/slack/appeal", views.appeal, name="appeal"),
]
