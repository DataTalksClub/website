from django.urls import path

from . import views

app_name = "surveys"
urlpatterns = [
    path("", views.directory, name="directory"),
    path("<slug:slug>/", views.take, name="take"),
    path("<slug:slug>/results/", views.results, name="results"),
    path("<slug:slug>/results", views.results_slash_redirect, name="results-slash-redirect"),
    path("<slug:slug>/edit/<str:token>/", views.edit, name="edit"),
    path(
        "<slug:slug>/edit/account/<uuid:share_id>/",
        views.edit_account_response,
        name="edit-account-response",
    ),
    path("<slug:slug>/thanks/", views.thanks, name="thanks"),
    path("<slug:slug>/certificate-request/", views.request_certificate, name="request-certificate"),
    path("<slug:slug>/thanks/<uuid:share_id>/", views.continue_response, name="continue"),
    path("<slug:slug>/confirm/<str:token>/", views.confirm, name="confirm"),
    path("<slug:slug>/certificate/<str:token>/", views.certificate, name="certificate"),
    path(
        "<slug:slug>/certificate/<str:token>/preview.png",
        views.certificate,
        {"preview": True},
        name="certificate-preview",
    ),
    path("<slug:slug>/tree/<uuid:share_id>/", views.tree_page, name="tree"),
    path("<slug:slug>/tree/<uuid:share_id>/<str:kind>/", views.tree_file, name="tree-file"),
]
