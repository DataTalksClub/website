from django.urls import path, re_path

from . import views

app_name = "onboarding"
urlpatterns = [
    path("confirm/<str:token>/", views.confirm, name="confirm"),
    path("sent/<uuid:public_id>/", views.sent, name="sent"),
    path("done/<uuid:public_id>/", views.done, name="done"),
    # Every action but Slack: the Slack form lives only on /slack (intake
    # 2955fb98, ac_revision 5), so /onboarding/slack/ resolves to nothing and
    # is a plain 404 for every method (no redirect, no handler).
    re_path(r"^(?P<action>(?!slack/)[-a-zA-Z0-9_]+)/$", views.start, name="start"),
]
