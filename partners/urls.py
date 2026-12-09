from django.urls import path

from . import views

app_name = "partners"
urlpatterns = [
    path("<str:code>/", views.partner_link, name="link"),
]
