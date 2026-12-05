from django.urls import path

from . import views

app_name = "surveys"
urlpatterns = [
    path("<slug:slug>/", views.take, name="take"),
    path("<slug:slug>/results/", views.results, name="results"),
    path("<slug:slug>/thanks/", views.thanks, name="thanks"),
]
