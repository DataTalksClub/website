from django.urls import path

from event_qna import studio_views as qna_views
from partners import studio_views as partner_views
from slack_access import appeal_views as slack_appeal_views
from slack_access import invite_recovery_views
from slack_access import join_studio_views as slack_join_views
from slack_access import reconciliation_views as slack_reconciliation_views
from slack_access import studio_join_codes as slack_join_code_views
from slack_access import studio_views as slack_views
from surveys import studio_views as survey_views

from . import (
    catalog_views,
    certificate_views,
    course_sponsor_views,
    event_views,
    instructor_views,
    launch_views,
    peer_review_views,
    project_enrichment_views,
    self_paced_views,
    testimonial_views,
    views,
)

app_name = "studio"

urlpatterns = [
    path("slack/applications/", slack_views.review, name="slack-review"),
    path("slack/applications/review/", slack_views.review_action, name="slack-review-action"),
    path("slack/recovery/invites/", invite_recovery_views.preview, name="slack-invite-recovery"),
    path(
        "slack/recovery/invites/apply/",
        invite_recovery_views.apply,
        name="slack-invite-recovery-apply",
    ),
    path(
        "slack/applications/linkedin-review/",
        slack_views.linkedin_review_action,
        name="slack-linkedin-review",
    ),
    path("slack/members/ban/", slack_views.moderation, name="slack-moderation"),
    path(
        "slack/members/ban/confirm/", slack_views.moderation_action, name="slack-moderation-action"
    ),
    path(
        "slack/members/slack-status/",
        slack_views.member_status,
        name="slack-member-status",
    ),
    path("slack/joins/", slack_views.report, name="slack-report"),
    path("slack/joins/callback/", slack_join_views.report, name="slack-member-joins"),
    path(
        "slack/joins/callback/outcome/",
        slack_join_views.outcome,
        name="slack-member-join-outcome",
    ),
    path("slack/appeals/", slack_appeal_views.appeals, name="slack-appeals"),
    path("slack/appeals/decide/", slack_appeal_views.decide, name="slack-appeal-decide"),
    path("slack/destination/", slack_views.destination, name="slack-destination"),
    path(
        "slack/reconciliation/",
        slack_reconciliation_views.review,
        name="slack-reconciliation",
    ),
    path(
        "slack/reconciliation/confirm/",
        slack_reconciliation_views.confirm,
        name="slack-reconciliation-action",
    ),
    path("slack/join-codes/", slack_join_code_views.code_list, name="slack-join-codes"),
    path(
        "slack/join-codes/<int:code_id>/disable/",
        slack_join_code_views.code_disable,
        name="slack-join-code-disable",
    ),
    path(
        "slack/join-codes/<int:code_id>/enable/",
        slack_join_code_views.code_enable,
        name="slack-join-code-enable",
    ),
    path(
        "slack/destination/rotate/",
        slack_views.destination_rotate,
        name="slack-destination-rotate",
    ),
    path("surveys/", survey_views.survey_list, name="survey-list"),
    path("surveys/<slug:slug>/", survey_views.survey_detail, name="survey-detail"),
    path("surveys/<slug:slug>/preview/", survey_views.survey_preview, name="survey-preview"),
    path(
        "surveys/<slug:slug>/<slug:action>/",
        survey_views.survey_action,
        name="survey-action",
    ),
    path("partners/", partner_views.code_list, name="partner-code-list"),
    path(
        "partners/<uuid:public_id>/",
        partner_views.code_detail,
        name="partner-code-detail",
    ),
    path(
        "partners/<uuid:public_id>/disable/",
        partner_views.code_disable,
        name="partner-code-disable",
    ),
    path("course-launch/", launch_views.launch_read, name="course-launch-read"),
    path("course-launch/commands/", launch_views.launch_write, name="course-launch-write"),
    path("course-launch/dispatch/", launch_views.launch_send, name="course-launch-send"),
    path("", views.home, name="home"),
    path("settings", views.site_settings, name="settings"),
    path("navigation", views.site_navigation, name="navigation"),
    path("sponsors/", views.sponsors, name="sponsor-list"),
    path("testimonials/set/", testimonial_views.testimonial_set, name="testimonial-set"),
    path("sponsors/export/", views.sponsor_export, name="sponsor-export"),
    path("sponsors/<uuid:sponsor_id>/", views.sponsor_detail, name="sponsor-detail"),
    path(
        "sponsors/<uuid:sponsor_id>/archive/",
        views.sponsor_archive,
        name="sponsor-archive",
    ),
    path(
        "sponsors/<uuid:sponsor_id>/reactivate/",
        views.sponsor_reactivate,
        name="sponsor-reactivate",
    ),
    path("access/api-credentials/", views.credential_list, name="credential-list"),
    path(
        "access/api-credentials/<uuid:credential_id>/rotate/",
        views.credential_rotate,
        name="credential-rotate",
    ),
    path(
        "access/api-credentials/<uuid:credential_id>/revoke/",
        views.credential_revoke,
        name="credential-revoke",
    ),
    path("audit/", views.audit_list, name="audit-list"),
    path("audit/export/", views.audit_export, name="audit-export"),
    path("audit/<uuid:event_id>/", views.audit_detail, name="audit-detail"),
    path("certificates/", certificate_views.certificates_page, name="certificates"),
    path(
        "certificates/<slug:slug>/preview/",
        certificate_views.cohort_certificate_preview,
        name="cohort-certificate-preview",
    ),
    path(
        "certificates/<slug:slug>/issue/",
        certificate_views.cohort_certificate_issue,
        name="cohort-certificate-issue",
    ),
    path(
        "courses/<slug:slug>/certificate-template/",
        certificate_views.course_certificate_template,
        name="course-certificate-template",
    ),
    path(
        "courses/<slug:slug>/certificate-template/write/",
        certificate_views.course_certificate_template_write,
        name="course-certificate-template-write",
    ),
    path(
        "courses/registrations/totals/",
        catalog_views.course_registration_totals,
        name="course-registration-totals",
    ),
    path("course-catalog/", catalog_views.course_catalog_list, name="course-catalog-list"),
    path("courses/<slug:slug>/catalog/", catalog_views.course_catalog, name="course-catalog"),
    path(
        "courses/<slug:slug>/catalog/update/",
        catalog_views.course_catalog_update,
        name="course-catalog-update",
    ),
    path(
        "courses/<slug:slug>/cohorts/<slug:cohort>/projects/<slug:project>/",
        catalog_views.cohort_project,
        name="cohort-project",
    ),
    path(
        "courses/<slug:slug>/cohorts/<slug:cohort>/projects/<slug:project>/update/",
        catalog_views.cohort_project_update,
        name="cohort-project-update",
    ),
    path(
        "courses/<slug:slug>/peer-reviews/",
        peer_review_views.course_peer_reviews,
        name="course-peer-reviews",
    ),
    path(
        "courses/<slug:slug>/peer-reviews/assignments/",
        peer_review_views.course_peer_review_assignments,
        name="course-peer-review-assignments",
    ),
    path(
        "courses/<slug:slug>/instructors/",
        instructor_views.course_instructors,
        name="course-instructors",
    ),
    path(
        "courses/<slug:slug>/instructors/set/",
        instructor_views.course_instructors_set,
        name="course-instructors-set",
    ),
    path(
        "courses/<slug:slug>/self-paced/",
        self_paced_views.course_self_paced,
        name="course-self-paced",
    ),
    path(
        "courses/<slug:slug>/self-paced/open/",
        self_paced_views.course_self_paced_open,
        name="course-self-paced-open",
    ),
    path(
        "courses/<slug:slug>/sponsors/",
        course_sponsor_views.course_sponsors,
        name="course-sponsors",
    ),
    path(
        "courses/<slug:slug>/sponsors/set/",
        course_sponsor_views.course_sponsors_set,
        name="course-sponsors-set",
    ),
    path(
        "project-enrichment/",
        project_enrichment_views.project_enrichment,
        name="project-enrichment",
    ),
    path(
        "project-enrichment/set/",
        project_enrichment_views.project_enrichment_set,
        name="project-enrichment-set",
    ),
    path(
        "project-enrichment/import/",
        project_enrichment_views.project_enrichment_import,
        name="project-enrichment-import",
    ),
    path(
        "project-enrichment/missing/",
        project_enrichment_views.project_enrichment_missing,
        name="project-enrichment-missing",
    ),
    path(
        "project-enrichment/facets/",
        project_enrichment_views.project_facets,
        name="project-facets",
    ),
    path(
        "project-enrichment/facets/set/",
        project_enrichment_views.project_facets_set,
        name="project-facets-set",
    ),
    path(
        "project-enrichment/facets/import/",
        project_enrichment_views.project_facets_import,
        name="project-facets-import",
    ),
    path(
        "project-enrichment/facets/clear/",
        project_enrichment_views.project_facets_clear,
        name="project-facets-clear",
    ),
    path(
        "project-enrichment/facets/vocabulary/",
        project_enrichment_views.project_facets_vocabulary,
        name="project-facets-vocabulary",
    ),
    path(
        "project-enrichment/facets/queue/",
        project_enrichment_views.project_facets_queue,
        name="project-facets-queue",
    ),
    path("events/", event_views.event_list, name="event-list"),
    path("events/create/", event_views.event_create, name="event-create"),
    path("events/speakers/", event_views.speaker_list, name="event-speaker-list"),
    path("events/speakers/create/", event_views.speaker_create, name="event-speaker-create"),
    path(
        "events/speakers/<str:short>/title/",
        event_views.speaker_update,
        name="event-speaker-update",
    ),
    path("event-series/", event_views.series_list, name="event-series-list"),
    path("event-series/create/", event_views.series_create, name="event-series-create"),
    path(
        "event-series/<str:series_ref>/",
        event_views.series_detail,
        name="event-series-detail",
    ),
    path(
        "event-series/<str:series_ref>/update/",
        event_views.series_update,
        name="event-series-update",
    ),
    path(
        "event-series/<str:series_ref>/attach/",
        event_views.series_attach,
        name="event-series-attach",
    ),
    path(
        "event-series/<str:series_ref>/detach/",
        event_views.series_detach,
        name="event-series-detach",
    ),
    path("events/<uuid:event_id>/", event_views.event_detail, name="event-detail"),
    path("events/<uuid:event_id>/update/", event_views.event_update, name="event-update"),
    path("events/<uuid:event_id>/publish/", event_views.event_publish, name="event-publish"),
    path("events/<uuid:event_id>/cancel/", event_views.event_cancel, name="event-cancel"),
    path("events/<uuid:event_id>/complete/", event_views.event_complete, name="event-complete"),
    path("events/<uuid:event_id>/banner/", event_views.event_banner, name="event-banner"),
    path("events/<uuid:event_id>/pictures/", event_views.event_pictures, name="event-pictures"),
    path(
        "events/<uuid:event_id>/pictures/download/",
        event_views.event_picture_download,
        name="event-picture-download",
    ),
    path(
        "events/<uuid:event_id>/registrants/",
        event_registrants_view := event_views.event_registrants,
        name="event-registrants",
    ),
    path(
        "events/<uuid:event_id>/attendance/",
        event_views.event_attendance,
        name="event-attendance",
    ),
    path("events/<uuid:event_id>/message/", event_views.event_message, name="event-message"),
    path("events/<uuid:event_id>/reminders/", event_views.event_reminders, name="event-reminders"),
    path("events/identities/", views.event_identity_list, name="event-identity-list"),
    path(
        "events/identities/<uuid:event_id>/",
        views.event_identity_detail,
        name="event-identity-detail",
    ),
    path("events/<uuid:event_id>/launch/", views.event_launch, name="event-launch"),
    path(
        "events/<uuid:event_id>/livestream/",
        views.event_livestream_read,
        name="event-livestream-read",
    ),
    path(
        "events/<uuid:event_id>/livestream/mode/",
        views.event_livestream,
        name="event-livestream",
    ),
    path(
        "events/<uuid:event_id>/livestream/retry/",
        views.event_livestream_retry,
        name="event-livestream-retry",
    ),
    path(
        "events/<int:event_id>/qna/",
        qna_views.event_qna_detail,
        name="event-qna-detail",
    ),
    path(
        "events/<int:event_id>/qna/update/",
        qna_views.event_qna_update,
        name="event-qna-update",
    ),
    path(
        "events/<int:event_id>/qna/questions/<str:question_id>/",
        qna_views.event_qna_moderate,
        name="event-qna-moderate",
    ),
    path(
        "events/<int:event_id>/qna/retry/",
        qna_views.event_qna_retry,
        name="event-qna-retry",
    ),
    path(
        "events/<int:event_id>/qna/cohosts/",
        qna_views.event_qna_cohost,
        name="event-qna-cohost",
    ),
    path(
        "events/<int:event_id>/qna/cohosts/<str:invite_id>/revoke/",
        qna_views.event_qna_cohost_revoke,
        name="event-qna-cohost-revoke",
    ),
]
