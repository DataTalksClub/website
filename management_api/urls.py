from django.urls import path
from django.views.decorators.csrf import csrf_exempt

from event_livestream import api_views as livestream_api
from slack_access import admin_api as slack_api
from slack_access import invite_recovery_api as slack_invite_recovery_api
from slack_access import join_admin_api as slack_join_api
from slack_access import reconciliation_api as slack_reconciliation_api

from . import (
    catalog_views,
    certificate_views,
    course_sponsor_views,
    event_views,
    instructor_views,
    launch_views,
    peer_review_views,
    podcast_views,
    privacy_views,
    project_enrichment_views,
    project_repo_views,
    resource_views,
    self_paced_views,
    testimonial_views,
    views,
)


@csrf_exempt
def slack_destination(request, *args, **kwargs):
    if request.method in {"GET", "HEAD"}:
        return slack_api.destination_status(request, *args, **kwargs)
    return slack_api.destination_rotate(request, *args, **kwargs)


slack_destination.management_capability_keys = (  # type: ignore[attr-defined]
    "slack.destination.status",
    "slack.destination.rotate",
)
slack_destination.management_capability_views = {  # type: ignore[attr-defined]
    "GET": slack_api.destination_status,
    "POST": slack_api.destination_rotate,
}


@csrf_exempt
def credential_collection(request, *args, **kwargs):
    if request.method in {"GET", "HEAD"}:
        return views.credential_list(request, *args, **kwargs)
    return views.credential_create(request, *args, **kwargs)


credential_collection.management_capability_keys = (  # type: ignore[attr-defined]
    "management.credentials.list",
    "management.credentials.create",
)
credential_collection.management_capability_views = {  # type: ignore[attr-defined]
    "GET": views.credential_list,
    "POST": views.credential_create,
}


event_identity_collection = csrf_exempt(views.event_identity_list)
event_identity_collection.management_capability_keys = (  # type: ignore[attr-defined]
    "events.identity.read",
)
event_identity_collection.management_capability_views = {  # type: ignore[attr-defined]
    "GET": views.event_identity_list,
}


@csrf_exempt
def site_settings_collection(request, *args, **kwargs):
    if request.method in {"GET", "HEAD"}:
        return views.site_settings_read(request, *args, **kwargs)
    return views.site_settings_write(request, *args, **kwargs)


site_settings_collection.management_capability_keys = (  # type: ignore[attr-defined]
    "site.settings.read",
    "site.settings.write",
)
site_settings_collection.management_capability_views = {  # type: ignore[attr-defined]
    "GET": views.site_settings_read,
    "POST": views.site_settings_write,
}


@csrf_exempt
def operational_settings_collection(request, *args, **kwargs):
    if request.method in {"GET", "HEAD"}:
        return views.operational_settings_read(request, *args, **kwargs)
    return views.operational_settings_write(request, *args, **kwargs)


operational_settings_collection.management_capability_keys = (  # type: ignore[attr-defined]
    "settings.operational.read",
    "settings.operational.write",
)
operational_settings_collection.management_capability_views = {  # type: ignore[attr-defined]
    "GET": views.operational_settings_read,
    "PATCH": views.operational_settings_write,
}


oauth_provider_collection = csrf_exempt(views.oauth_provider_list)
oauth_provider_collection.management_capability_keys = (  # type: ignore[attr-defined]
    "accounts.oauth_providers.read",
)
oauth_provider_collection.management_capability_views = {  # type: ignore[attr-defined]
    "GET": views.oauth_provider_list,
}


oauth_provider_item = csrf_exempt(views.oauth_provider_update)
oauth_provider_item.management_capability_keys = (  # type: ignore[attr-defined]
    "accounts.oauth_providers.write",
)
oauth_provider_item.management_capability_views = {  # type: ignore[attr-defined]
    "PUT": views.oauth_provider_update,
}


@csrf_exempt
def course_certificate_template(request, *args, **kwargs):
    if request.method in {"GET", "HEAD"}:
        return certificate_views.course_certificate_template_read(request, *args, **kwargs)
    return certificate_views.course_certificate_template_write(request, *args, **kwargs)


course_certificate_template.management_capability_keys = (  # type: ignore[attr-defined]
    "courses.certificate_template.read",
    "courses.certificate_template.write",
)
course_certificate_template.management_capability_views = {  # type: ignore[attr-defined]
    "GET": certificate_views.course_certificate_template_read,
    "PUT": certificate_views.course_certificate_template_write,
}


@csrf_exempt
def course_instructors(request, *args, **kwargs):
    if request.method in {"GET", "HEAD"}:
        return instructor_views.course_instructors_read(request, *args, **kwargs)
    return instructor_views.course_instructors_set(request, *args, **kwargs)


course_instructors.management_capability_keys = (  # type: ignore[attr-defined]
    "courses.instructors.read",
    "courses.instructors.set",
)
course_instructors.management_capability_views = {  # type: ignore[attr-defined]
    "GET": instructor_views.course_instructors_read,
    "PUT": instructor_views.course_instructors_set,
}


@csrf_exempt
def project_facets_item(request, *args, **kwargs):
    if request.method in {"GET", "HEAD"}:
        return project_enrichment_views.project_facets(request, *args, **kwargs)
    return project_enrichment_views.project_facets_set(request, *args, **kwargs)


project_facets_item.management_capability_keys = (  # type: ignore[attr-defined]
    "courses.project_facets.read",
    "courses.project_facets.write",
)
project_facets_item.management_capability_views = {  # type: ignore[attr-defined]
    "GET": project_enrichment_views.project_facets,
    "PUT": project_enrichment_views.project_facets_set,
}


@csrf_exempt
def course_catalog(request, *args, **kwargs):
    if request.method in {"GET", "HEAD"}:
        return catalog_views.course_catalog_read(request, *args, **kwargs)
    return catalog_views.course_catalog_update(request, *args, **kwargs)


course_catalog.management_capability_keys = (  # type: ignore[attr-defined]
    "courses.catalog.read",
    "courses.catalog.update",
)
course_catalog.management_capability_views = {  # type: ignore[attr-defined]
    "GET": catalog_views.course_catalog_read,
    "PATCH": catalog_views.course_catalog_update,
}


@csrf_exempt
def cohort_project(request, *args, **kwargs):
    if request.method in {"GET", "HEAD"}:
        return catalog_views.cohort_project_read(request, *args, **kwargs)
    return catalog_views.cohort_project_update(request, *args, **kwargs)


cohort_project.management_capability_keys = (  # type: ignore[attr-defined]
    "courses.project.read",
    "courses.project.update",
)
cohort_project.management_capability_views = {  # type: ignore[attr-defined]
    "GET": catalog_views.cohort_project_read,
    "PATCH": catalog_views.cohort_project_update,
}


@csrf_exempt
def course_self_paced(request, *args, **kwargs):
    if request.method in {"GET", "HEAD"}:
        return self_paced_views.course_self_paced_read(request, *args, **kwargs)
    return self_paced_views.course_self_paced_open(request, *args, **kwargs)


course_self_paced.management_capability_keys = (  # type: ignore[attr-defined]
    "courses.self_paced.read",
    "courses.self_paced.open",
)
course_self_paced.management_capability_views = {  # type: ignore[attr-defined]
    "GET": self_paced_views.course_self_paced_read,
    "POST": self_paced_views.course_self_paced_open,
}


@csrf_exempt
def certificate_list(request, *args, **kwargs):
    return certificate_views.certificate_list(request, *args, **kwargs)


certificate_list.management_capability_keys = ("courses.certificate.list",)  # type: ignore[attr-defined]
certificate_list.management_capability_views = {  # type: ignore[attr-defined]
    "GET": certificate_views.certificate_list,
}


@csrf_exempt
def cohort_certificate_preview(request, *args, **kwargs):
    return certificate_views.cohort_certificate_preview(request, *args, **kwargs)


cohort_certificate_preview.management_capability_keys = (  # type: ignore[attr-defined]
    "courses.certificate.preview",
)
cohort_certificate_preview.management_capability_views = {  # type: ignore[attr-defined]
    "POST": certificate_views.cohort_certificate_preview,
}


@csrf_exempt
def cohort_certificate_issue(request, *args, **kwargs):
    return certificate_views.cohort_certificate_issue(request, *args, **kwargs)


cohort_certificate_issue.management_capability_keys = (  # type: ignore[attr-defined]
    "courses.certificate.issue",
)
cohort_certificate_issue.management_capability_views = {  # type: ignore[attr-defined]
    "POST": certificate_views.cohort_certificate_issue,
}


@csrf_exempt
def site_navigation_collection(request, *args, **kwargs):
    if request.method in {"GET", "HEAD"}:
        return views.site_navigation_read(request, *args, **kwargs)
    return views.site_navigation_write(request, *args, **kwargs)


site_navigation_collection.management_capability_keys = (  # type: ignore[attr-defined]
    "site.navigation.read",
    "site.navigation.write",
)
site_navigation_collection.management_capability_views = {  # type: ignore[attr-defined]
    "GET": views.site_navigation_read,
    "PUT": views.site_navigation_write,
}


@csrf_exempt
def sponsor_collection(request, *args, **kwargs):
    if request.method in {"GET", "HEAD"}:
        return views.sponsor_list(request, *args, **kwargs)
    return views.sponsor_create(request, *args, **kwargs)


sponsor_collection.management_capability_keys = (  # type: ignore[attr-defined]
    "site.sponsors.read",
    "site.sponsors.write",
)
sponsor_collection.management_capability_views = {  # type: ignore[attr-defined]
    "GET": views.sponsor_list,
    "POST": views.sponsor_create,
}


@csrf_exempt
def sponsor_item(request, *args, **kwargs):
    if request.method in {"GET", "HEAD"}:
        return views.sponsor_detail(request, *args, **kwargs)
    return views.sponsor_update(request, *args, **kwargs)


sponsor_item.management_capability_keys = (  # type: ignore[attr-defined]
    "site.sponsors.detail",
    "site.sponsors.update",
)
sponsor_item.management_capability_views = {  # type: ignore[attr-defined]
    "GET": views.sponsor_detail,
    "PATCH": views.sponsor_update,
}


@csrf_exempt
def event_qna_collection(request, *args, **kwargs):
    if request.method in {"GET", "HEAD"}:
        return views.event_qna_read(request, *args, **kwargs)
    return views.event_qna_manage(request, *args, **kwargs)


event_qna_collection.management_capability_keys = (  # type: ignore[attr-defined]
    "events.qna.read",
    "events.qna.manage",
)
event_qna_collection.management_capability_views = {  # type: ignore[attr-defined]
    "GET": views.event_qna_read,
    "PATCH": views.event_qna_manage,
}


@csrf_exempt
def events_collection(request, *args, **kwargs):
    if request.method in {"GET", "HEAD"}:
        return event_views.event_list(request, *args, **kwargs)
    return event_views.event_create(request, *args, **kwargs)


events_collection.management_capability_keys = (  # type: ignore[attr-defined]
    "events.manage.list",
    "events.manage.create",
)
events_collection.management_capability_views = {  # type: ignore[attr-defined]
    "GET": event_views.event_list,
    "POST": event_views.event_create,
}


@csrf_exempt
def event_item(request, *args, **kwargs):
    if request.method in {"GET", "HEAD"}:
        return event_views.event_detail(request, *args, **kwargs)
    return event_views.event_update(request, *args, **kwargs)


event_item.management_capability_keys = (  # type: ignore[attr-defined]
    "events.manage.detail",
    "events.manage.update",
)
event_item.management_capability_views = {  # type: ignore[attr-defined]
    "GET": event_views.event_detail,
    "PATCH": event_views.event_update,
}


@csrf_exempt
def speakers_collection(request, *args, **kwargs):
    if request.method in {"GET", "HEAD"}:
        return event_views.speaker_list(request, *args, **kwargs)
    return event_views.speaker_create(request, *args, **kwargs)


speakers_collection.management_capability_keys = (  # type: ignore[attr-defined]
    "events.manage.speakers.list",
    "events.manage.speakers.create",
)
speakers_collection.management_capability_views = {  # type: ignore[attr-defined]
    "GET": event_views.speaker_list,
    "POST": event_views.speaker_create,
}


@csrf_exempt
def event_series_collection(request, *args, **kwargs):
    if request.method in {"GET", "HEAD"}:
        return event_views.series_list(request, *args, **kwargs)
    return event_views.series_create(request, *args, **kwargs)


event_series_collection.management_capability_keys = (  # type: ignore[attr-defined]
    "events.series.list",
    "events.series.create",
)
event_series_collection.management_capability_views = {  # type: ignore[attr-defined]
    "GET": event_views.series_list,
    "POST": event_views.series_create,
}


@csrf_exempt
def event_series_item(request, *args, **kwargs):
    if request.method in {"GET", "HEAD"}:
        return event_views.series_detail(request, *args, **kwargs)
    return event_views.series_update(request, *args, **kwargs)


event_series_item.management_capability_keys = (  # type: ignore[attr-defined]
    "events.series.detail",
    "events.series.update",
)
event_series_item.management_capability_views = {  # type: ignore[attr-defined]
    "GET": event_views.series_detail,
    "PATCH": event_views.series_update,
}


urlpatterns = [
    path(
        "privacy/erasure/inspect",
        privacy_views.erasure_inspect,
        name="admin-privacy-erasure-inspect",
    ),
    path(
        "privacy/erasure/export", privacy_views.erasure_export, name="admin-privacy-erasure-export"
    ),
    path("privacy/erasure/apply", privacy_views.erasure_apply, name="admin-privacy-erasure-apply"),
    path(
        "privacy/erasure/delivery",
        privacy_views.erasure_delivery,
        name="admin-privacy-erasure-delivery",
    ),
    path("slack/applications", slack_api.application_list, name="admin-slack-applications"),
    path(
        "slack/applications/approve-batch",
        slack_api.application_approve_batch,
        name="admin-slack-approve-batch",
    ),
    path(
        "slack/applications/linkedin-verify-batch",
        slack_api.linkedin_verify_batch,
        name="admin-slack-linkedin-verify-batch",
    ),
    path(
        "slack/applications/<uuid:application_id>/review",
        slack_api.application_review,
        name="admin-slack-review",
    ),
    path(
        "slack/applications/<uuid:application_id>/linkedin-review",
        slack_api.linkedin_review,
        name="admin-slack-linkedin-review",
    ),
    path(
        "slack/branches/<str:slack_user_id>/",
        slack_api.branch_preview,
        name="admin-slack-branch",
    ),
    path(
        "slack/branches/<str:slack_user_id>/suspend",
        slack_api.branch_suspend,
        name="admin-slack-branch-suspend",
    ),
    path(
        "slack/members/<str:slack_user_id>/slack-status",
        slack_api.slack_status,
        name="admin-slack-member-status",
    ),
    path("slack/joins", slack_api.join_report, name="admin-slack-joins"),
    path("slack/member-joins", slack_join_api.member_join_report, name="admin-slack-member-joins"),
    path(
        "slack/member-joins/<int:join_id>/outcome",
        slack_join_api.member_join_outcome,
        name="admin-slack-member-join-outcome",
    ),
    path("slack/appeals", slack_join_api.appeal_list, name="admin-slack-appeals"),
    path(
        "slack/appeals/<int:appeal_id>/decision",
        slack_join_api.appeal_decide,
        name="admin-slack-appeal-decide",
    ),
    path("slack/destination", slack_destination, name="admin-slack-destination"),
    path(
        "slack/reconciliation/already-members",
        slack_reconciliation_api.collection,
        name="admin-slack-reconciliation",
    ),
    path(
        "slack/recovery/invites",
        slack_invite_recovery_api.collection,
        name="admin-slack-invite-recovery",
    ),
    path("events", events_collection, name="admin-event-list"),
    path("event-series", event_series_collection, name="admin-event-series-list"),
    path("event-series/<str:series_ref>", event_series_item, name="admin-event-series-detail"),
    path(
        "event-series/<str:series_ref>/events",
        event_views.series_attach,
        name="admin-event-series-attach",
    ),
    path(
        "event-series/<str:series_ref>/events/detach",
        event_views.series_detach,
        name="admin-event-series-detach",
    ),
    path("events/speakers", speakers_collection, name="admin-event-speaker-list"),
    path(
        "events/speakers/<str:short>", event_views.speaker_update, name="admin-event-speaker-update"
    ),
    # Literal ``events/...`` routes come before ``events/<str:event_id>``: an event
    # route accepts the event's UUID, public id or slug (intake cc786590).
    path(
        "events/identities",
        event_identity_collection,
        name="event-identity-list",
    ),
    path(
        "events/identities/<uuid:event_id>",
        views.event_identity_detail,
        name="event-identity-detail",
    ),
    path(
        "events/registrations/totals",
        event_views.event_registration_totals,
        name="admin-event-registrations-totals",
    ),
    path("events/<str:event_id>", event_item, name="admin-event-detail"),
    path("events/<uuid:event_id>/launch", event_views.event_launch, name="admin-event-launch"),
    path(
        "events/<str:event_id>/livestream",
        livestream_api.livestream_item,
        name="admin-event-livestream",
    ),
    path(
        "events/<str:event_id>/livestream/retry",
        livestream_api.livestream_retry,
        name="admin-event-livestream-retry",
    ),
    path(
        "livestream-rehearsals",
        livestream_api.rehearsal_collection,
        name="admin-livestream-rehearsal-list",
    ),
    path(
        "livestream-rehearsals/<uuid:rehearsal_id>",
        livestream_api.rehearsal_item,
        name="admin-livestream-rehearsal-detail",
    ),
    path(
        "livestream-rehearsals/<uuid:rehearsal_id>/finish",
        livestream_api.rehearsal_finish_view,
        name="admin-livestream-rehearsal-finish",
    ),
    path(
        "livestream-rehearsals/<uuid:rehearsal_id>/cleanup",
        livestream_api.rehearsal_cleanup_view,
        name="admin-livestream-rehearsal-cleanup",
    ),
    path("events/<str:event_id>/publish", event_views.event_publish, name="admin-event-publish"),
    path("events/<str:event_id>/cancel", event_views.event_cancel, name="admin-event-cancel"),
    path("events/<str:event_id>/complete", event_views.event_complete, name="admin-event-complete"),
    path("events/<str:event_id>/banner", event_views.event_banner, name="admin-event-banner"),
    path(
        "events/<str:event_id>/pictures",
        event_views.event_pictures,
        name="admin-event-pictures",
    ),
    path(
        "events/<str:event_id>/pictures/download",
        event_views.event_picture_download,
        name="admin-event-picture-download",
    ),
    path(
        "events/<str:event_id>/registrants",
        event_views.event_registrants,
        name="admin-event-registrants",
    ),
    path(
        "events/<str:event_id>/attendance",
        event_views.event_attendance,
        name="admin-event-attendance",
    ),
    path("events/<str:event_id>/message", event_views.event_message, name="admin-event-message"),
    path(
        "events/<str:event_id>/reminders",
        event_views.event_reminders,
        name="admin-event-reminders",
    ),
    # A published podcast episode's artwork, by source slug.  A separate route
    # from an event's: an episode is not a dated event, and only an episode slug
    # resolves here.
    path(
        "podcast/episodes/<str:slug>/pictures/download",
        podcast_views.episode_picture_download,
        name="admin-podcast-episode-picture-download",
    ),
    # A recorded episode that is not published yet: the same date-free artwork,
    # from the podcast event that recorded it (``?event=``), by the source slug
    # the episode will be published under.  Read-only; refuses a published slug.
    path(
        "podcast/episodes/<str:slug>/pictures/draft",
        podcast_views.episode_draft_picture_download,
        name="admin-podcast-episode-draft-picture-download",
    ),
    path("course-launch", launch_views.launch_read, name="course-launch-read"),
    path("course-launch/commands", launch_views.launch_write, name="course-launch-write"),
    path("course-launch/dispatch", launch_views.launch_send, name="course-launch-send"),
    path("health", views.admin_health, name="admin-health"),
    path("settings", site_settings_collection, name="admin-site-settings"),
    path(
        "settings/operational",
        operational_settings_collection,
        name="admin-operational-settings",
    ),
    path("auth/providers", oauth_provider_collection, name="admin-oauth-provider-list"),
    path(
        "auth/providers/<str:provider>",
        oauth_provider_item,
        name="admin-oauth-provider-detail",
    ),
    path("navigation", site_navigation_collection, name="admin-site-navigation"),
    path("sponsors", sponsor_collection, name="admin-sponsor-list"),
    path("sponsors/<uuid:sponsor_id>", sponsor_item, name="admin-sponsor-detail"),
    path(
        "sponsors/<uuid:sponsor_id>/archive",
        views.sponsor_archive,
        name="admin-sponsor-archive",
    ),
    path(
        "sponsors/<uuid:sponsor_id>/reactivate",
        views.sponsor_reactivate,
        name="admin-sponsor-reactivate",
    ),
    path(
        "sponsor-directory-exports",
        views.sponsor_export,
        name="admin-sponsor-export",
    ),
    path("credentials", credential_collection, name="admin-credential-list"),
    path(
        "events/<int:event_id>/qna",
        event_qna_collection,
        name="admin-event-qna-read",
    ),
    path(
        "events/<int:event_id>/qna/questions/<str:question_id>",
        views.event_qna_moderate,
        name="admin-event-qna-moderate",
    ),
    path(
        "events/<int:event_id>/qna/retry",
        views.event_qna_retry,
        name="admin-event-qna-retry",
    ),
    path(
        "events/<int:event_id>/qna/cohosts",
        views.event_qna_cohost_create,
        name="admin-event-qna-cohost-create",
    ),
    path(
        "events/<int:event_id>/qna/cohosts/<str:invite_id>",
        views.event_qna_cohost_revoke,
        name="admin-event-qna-cohost-revoke",
    ),
    path("academy/report", catalog_views.academy_report, name="admin-academy-report"),
    path(
        "courses/registrations/totals",
        catalog_views.course_registration_totals,
        name="admin-course-registrations-totals",
    ),
    path(
        "courses/<slug:slug>/peer-reviews",
        csrf_exempt(peer_review_views.course_peer_reviews),
        name="admin-course-peer-reviews",
    ),
    path(
        "courses/<slug:slug>/peer-reviews/assignments",
        csrf_exempt(peer_review_views.course_peer_review_assignments),
        name="admin-course-peer-review-assignments",
    ),
    path(
        "testimonials/set",
        csrf_exempt(testimonial_views.testimonial_set),
        name="admin-testimonial-set",
    ),
    path(
        "courses/<slug:slug>/sponsors",
        csrf_exempt(course_sponsor_views.course_sponsors),
        name="admin-course-sponsors",
    ),
    path(
        "courses/<slug:slug>/sponsors/set",
        csrf_exempt(course_sponsor_views.course_sponsors_set),
        name="admin-course-sponsors-set",
    ),
    path(
        "project-enrichment",
        csrf_exempt(project_enrichment_views.project_enrichment),
        name="admin-project-enrichment",
    ),
    path(
        "project-enrichment/set",
        csrf_exempt(project_enrichment_views.project_enrichment_set),
        name="admin-project-enrichment-set",
    ),
    path(
        "project-enrichment/import",
        csrf_exempt(project_enrichment_views.project_enrichment_import),
        name="admin-project-enrichment-import",
    ),
    path(
        "project-enrichment/missing",
        csrf_exempt(project_enrichment_views.project_enrichment_missing),
        name="admin-project-enrichment-missing",
    ),
    path("project-enrichment/facets", project_facets_item, name="admin-project-facets"),
    path(
        "project-enrichment/facets/import",
        csrf_exempt(project_enrichment_views.project_facets_import),
        name="admin-project-facets-import",
    ),
    path(
        "project-enrichment/facets/clear",
        csrf_exempt(project_enrichment_views.project_facets_clear),
        name="admin-project-facets-clear",
    ),
    path(
        "project-enrichment/facets/vocabulary",
        csrf_exempt(project_enrichment_views.project_facets_vocabulary),
        name="admin-project-facets-vocabulary",
    ),
    path(
        "project-enrichment/facets/queue",
        csrf_exempt(project_enrichment_views.project_facets_queue),
        name="admin-project-facets-queue",
    ),
    path(
        "courses/<slug:slug>/certificate-template",
        course_certificate_template,
        name="admin-course-certificate-template",
    ),
    path(
        "courses/<slug:slug>/instructors",
        course_instructors,
        name="admin-course-instructors",
    ),
    path(
        "courses/<slug:slug>/self-paced",
        course_self_paced,
        name="admin-course-self-paced",
    ),
    path("certificates", certificate_list, name="admin-certificate-list"),
    path(
        "courses/<slug:slug>/catalog",
        course_catalog,
        name="admin-course-catalog",
    ),
    path("course-catalog", catalog_views.course_catalog_list, name="admin-course-catalog-list"),
    path("resources", resource_views.resource_list, name="admin-resource-list"),
    path("project-repos", project_repo_views.project_repo_list, name="admin-project-repo-list"),
    path(
        "project-repos/<int:submission_id>",
        project_repo_views.project_repo_update,
        name="admin-project-repo-update",
    ),
    path("resources/<slug:slug>", resource_views.resource_detail, name="admin-resource-detail"),
    path(
        "courses/<slug:slug>/cohorts/<slug:cohort>/projects/<slug:project>",
        cohort_project,
        name="admin-cohort-project",
    ),
    path(
        "cohorts/<slug:slug>/certificates/preview",
        cohort_certificate_preview,
        name="admin-cohort-certificate-preview",
    ),
    path(
        "cohorts/<slug:slug>/certificates/issue",
        cohort_certificate_issue,
        name="admin-cohort-certificate-issue",
    ),
    path(
        "credentials/<uuid:credential_id>/rotate",
        views.credential_rotate,
        name="admin-credential-rotate",
    ),
    path(
        "credentials/<uuid:credential_id>/revoke",
        views.credential_revoke,
        name="admin-credential-revoke",
    ),
]
