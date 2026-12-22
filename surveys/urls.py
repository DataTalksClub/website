from django.urls import path

from core.page_routes import page_routes

from . import views

app_name = "surveys"
urlpatterns = [
    *page_routes("surveys", views.directory, name="directory"),
    *page_routes("surveys/<slug:slug>", views.take, name="take"),
    *page_routes("surveys/<slug:slug>/results", views.results, name="results"),
    *page_routes("surveys/<slug:slug>/edit/<str:token>", views.edit, name="edit"),
    *page_routes(
        "surveys/<slug:slug>/edit/account/<uuid:share_id>",
        views.edit_account_response,
        name="edit-account-response",
    ),
    *page_routes("surveys/<slug:slug>/thanks", views.thanks, name="thanks"),
    path(
        "surveys/<slug:slug>/certificate-request/",
        views.request_certificate,
        name="request-certificate",
    ),
    *page_routes(
        "surveys/<slug:slug>/thanks/<uuid:share_id>", views.continue_response, name="continue"
    ),
    *page_routes("surveys/<slug:slug>/confirm/<str:token>", views.confirm, name="confirm"),
    *page_routes(
        "surveys/<slug:slug>/certificate/<str:token>", views.certificate, name="certificate"
    ),
    path(
        "surveys/<slug:slug>/certificate/<str:token>/preview.png",
        views.certificate,
        {"preview": True},
        name="certificate-preview",
    ),
    *page_routes("surveys/<slug:slug>/tree/<uuid:share_id>", views.tree_page, name="tree"),
    path("surveys/<slug:slug>/tree/<uuid:share_id>/<str:kind>/", views.tree_file, name="tree-file"),
]
