from django.urls import path

from . import views

app_name = "onboarding"
urlpatterns = [
    path("confirm/<str:token>/", views.confirm, name="confirm"),
    path("sent/<uuid:public_id>/", views.sent, name="sent"),
    path("done/<uuid:public_id>/", views.done, name="done"),
    path("<slug:action>/", views.start, name="start"),
]
