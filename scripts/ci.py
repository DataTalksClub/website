#!/usr/bin/env python3
"""Run repository quality, test, and verification commands.

These commands used to be registered as a large collection of Make targets.
Keeping the orchestration in Python makes the command arguments and environment
explicit while leaving the root Makefile for the three local development entry
points documented in the README.
"""

from __future__ import annotations

import argparse
import os
import secrets
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Final

PROJECT_ROOT: Final = Path(__file__).resolve().parents[1]
UV: Final = ("uv", "run", "--frozen")
TEST_MEDIA_STORE: Final = "memory"
SOURCE_POLICY_PROJECT: Final = "ci/source_policy_proof"
SOURCE_POLICY_TEST: Final = f"{SOURCE_POLICY_PROJECT}/contract.py"
TEST_ENVIRONMENT_UNSET: Final = (
    # A developer shell may point the local server at its own SQLite file.
    # Maintained test commands own isolated worker databases and must never
    # inherit that override (website.settings.test rejects it fail-closed).
    "DTC_SQLITE_PATH",
    "DTC_STATIC_ROOT",
    "PUBLIC_MEDIA_LOCAL_ROOT",
    "PUBLIC_MEDIA_MAX_OBJECT_BYTES",
    "PUBLIC_MEDIA_S3_BUCKET",
    "PUBLIC_MEDIA_S3_ENDPOINT_URL",
    "PUBLIC_MEDIA_S3_PREFIX",
    "PUBLIC_MEDIA_S3_REGION",
    "PUBLIC_MEDIA_S3_TIMEOUT_SECONDS",
)
PLAYWRIGHT_EXCLUSIONS: Final = (
    "not quarantine and not remote_readonly and not remote_mutation "
    "and not live_email and not live_provider"
)

# These lists used to live in Makefile variables. They are part of the quality
# gate, so keep them next to the command that consumes them.
ADOPTION_INTEGRATION_PYTHON: Final = (
    # Survey sign-up-to-fill (issue 596): the confirmed-address account resolver.
    "accounts/services/confirmed_accounts.py",
    "courses/wrapped_statistics/events.py",
    "courses/wrapped_statistics/share.py",
    "courses/wrapped_statistics/measurement.py",
    "courses/management/commands/wrapped_share_totals.py",
    "courses/tests/test_wrapped_share.py",
    # The one share-to-X helper (x.com post intent, course share text).
    "courses/share_links.py",
    "courses/tests/test_share_links.py",
    # Public data endpoint consumed by the courses MCP service.
    "courses/mcp_catalog.py",
    "courses/tests/test_mcp_catalog.py",
    # The cohort page's "Get set up" list.
    "courses/views/cohort_setup.py",
    "courses/tests/test_cohort_setup.py",
    "accounts/tests/test_unconfigured_provider.py",
    # Certificates intake aa1a414f: per-course templates and generation.
    "courses/admin/certificate.py",
    "courses/certificate_capabilities.py",
    "courses/certificate_generation_capabilities.py",
    "courses/models/certificate.py",
    "courses/services/certificate_template_admin.py",
    "courses/services/certificates.py",
    "courses/tests/test_certificate_template_admin.py",
    "courses/tests/test_certificates.py",
    # Public certificate pages and the share panel (intake f814dfab).
    "courses/certificate_pages.py",
    "courses/views/certificate_page.py",
    "courses/tests/test_certificate_page.py",
    # Certificate unification and self-service name correction/reissue.
    "courses/management/commands/backfill_cb_certificates.py",
    "courses/services/certificate_unification.py",
    "courses/tests/test_certificate_reissue_unification.py",
    # Scheduled coursework closeout and certificate delivery (issue 704).
    "courses/coursework_opening_jobs.py",
    "courses/services/deadline_automation.py",
    "courses/services/deadline_availability.py",
    "courses/services/deadline_notices.py",
    "courses/services/deadline_reminders.py",
    # The learner-visible project timeline (issue 794).
    "courses/services/project_timeline.py",
    "courses/tests/test_project_timeline.py",
    "courses/tests/test_deadline_reminder_automation.py",
    "courses/tests/test_deadline_automation.py",
    "courses/certificate_jobs.py",
    "courses/services/certificate_health.py",
    "courses/services/certificate_queue.py",
    "courses/tests/test_certificate_reconcile.py",
    "courses/tests/test_zoomcamp_certificate_template_migration.py",
    # Critical-path coverage added 25 Dec 2026 (certificates, homework scoring,
    # registration attribution).
    "courses/tests/test_certificate_critical_coverage.py",
    "courses/tests/test_homework_scoring_critical_coverage.py",
    "courses/tests/test_registration_critical_coverage.py",
    # `dtc courses instructors`: a course family's instructor list (2026-12-09).
    "courses/instructor_capabilities.py",
    "courses/services/instructors_admin.py",
    "courses/tests/test_course_instructors_admin.py",
    "management_api/instructor_views.py",
    "studio/instructor_views.py",
    # Opted in after landing unlisted on main (red-main fix, intake 64022d5c).
    "courses/services/project_titles.py",
    "courses/tests/test_project_titles.py",
    "courses/course_state.py",
    "courses/templatetags/course_dates.py",
    "courses/tests/test_course_states.py",
    "courses/services/lesson_page_meta.py",
    "courses/services/module_numbering.py",
    "courses/services/self_paced.py",
    "courses/tests/test_cohort_noindex.py",
    "courses/tests/test_homework_free_form_expected_answer.py",
    "courses/tests/test_module_numbering_and_lesson_meta.py",
    "courses/tests/test_self_paced_rollover.py",
    # `dtc courses self-paced show|open` (2026-12-09).
    "courses/self_paced_capabilities.py",
    "courses/services/self_paced_admin.py",
    "courses/tests/test_self_paced_admin.py",
    # An unchanged curriculum re-import writes nothing (intake 78b03d11).
    "courses/tests/test_curriculum_import_unchanged.py",
    "management_api/self_paced_views.py",
    "studio/self_paced_views.py",
    "courses/views/self_paced.py",
    "courses/leaderboard_ranking.py",
    "courses/tests/test_leaderboard_ranks_and_stats_summary.py",
    # Homework embedded in course content (Course.embedded_homework).
    "courses/services/module_homework.py",
    "courses/views/module_homework.py",
    "courses/tests/test_module_homework.py",
    "courses/tests/test_embedded_homework_design.py",
    # `dtc courses registrations-total` (registration totals admin API).
    "courses/registration_totals_capabilities.py",
    "courses/services/registration_totals_admin.py",
    "courses/tests/test_course_registration_totals_admin.py",
    # Deduped registration headcount (intake e8fa168d): the same module,
    # plus the read-only unique-counts command and its tests.
    "courses/management/commands/course_registration_unique_counts.py",
    "courses/management/commands/registration_resource_totals.py",
    "courses/tests/test_registration_unique_counts.py",
    # Server-log AI agent segmentation (Hub 14bb1888).
    "scripts/ops/server_log_segmentation.py",
    "scripts/tests/test_server_log_segmentation.py",
    # Monthly AI-referral channel read (Hub cf10a410).
    "scripts/ops/ai_referral_channel.py",
    "scripts/tests/test_ai_referral_channel.py",
    # Dependency advisory scan exceptions (#776).
    "scripts/tests/test_security_vulnerability_scan.py",
    # Bots-management registration-totals credential (scoped read for dtc totals).
    "courses/management/commands/registration_totals_dataops_credential.py",
    "courses/tests/test_registration_totals_credential.py",
    # Learner pages without writes on a GET (intake 8885c3d4): unsaved homework
    # drafts, invite codes off the request, the cohort's series link cached.
    "courses/invite_code_jobs.py",
    "courses/tests/test_cohort_series_link_cache.py",
    "courses/tests/test_homework_draft_reads.py",
    "courses/tests/benchmark_homework_get.py",
    "courses/tests/test_homework_question_cache.py",
    "courses/tests/test_draft_metadata_cache.py",
    "courses/tests/test_invite_code_off_request.py",
    "courses/versioned_cache.py",
    "courses/tests/test_homework_stats_per_homework.py",
    "courses/tests/test_project_list_page_cache.py",
    # One shared read of a learner's rows for the course, cohort, lesson and
    # homework pages (intake 4f405218): enrollments, registrations, invite
    # code, Slack flag, submissions, answers, drafts and read lessons.
    "courses/services/learner_state.py",
    "courses/tests/test_learner_state.py",
    # Project gallery: a folder inside a repository is the project (links, titles, staff API).
    "courses/services/project_gallery_links.py",
    "courses/tests/test_project_gallery_links.py",
    "api/views/project_gallery_admin.py",
    # Safe allowlisted test-account reset (`dtc accounts reset-test-user`).
    "accounts/services/account_reset.py",
    "accounts/tests/test_test_account_reset.py",
    "api/views/account_reset.py",
    # Project enrichment imports (intake 5dc7f3e2): the opt-in gallery cache
    # family, bulk imports and the worker's homework statistics backfill.
    "courses/tests/test_project_gallery_cache_family.py",
    "courses/tests/test_project_import_costs.py",
    "courses/homework_statistics_jobs.py",
    # Course family catalogue fields and cohort project links through the dtc CLI.
    "courses/catalog_capabilities.py",
    "courses/services/course_catalog_admin.py",
    "courses/tests/test_course_catalog_admin.py",
    # `dtc courses sponsors`: a course family's directory sponsors (2026-12-09).
    "courses/models/course_sponsor.py",
    "courses/services/course_sponsors_admin.py",
    "courses/sponsor_capabilities.py",
    "courses/tests/test_course_family_sponsors.py",
    "management_api/course_sponsor_views.py",
    "studio/course_sponsor_views.py",
    # `site.testimonials.write`: homepage and tour testimonials (2026-12-11).
    "courses/services/testimonials_admin.py",
    "courses/testimonial_capabilities.py",
    "courses/tests/test_testimonials_admin.py",
    "management_api/testimonial_views.py",
    "studio/testimonial_views.py",
    # `dtc projects enrichment|facets`: gallery descriptions, tags and facets (2026-12-09).
    "courses/project_enrichment_capabilities.py",
    "courses/services/project_enrichment_admin.py",
    "courses/services/project_facets.py",
    "courses/services/project_facets_admin.py",
    "courses/services/project_gallery_facets.py",
    "courses/tests/test_project_gallery_facets.py",
    "courses/tests/test_project_facets.py",
    "scripts/project_facets_prepare.py",
    "scripts/tests/test_project_facets_prepare.py",
    "courses/tests/test_project_enrichment_admin.py",
    "management_api/project_enrichment_views.py",
    "studio/project_enrichment_views.py",
    "courses/registration_jobs.py",
    # Course signups join the cohort kickoff/series events (intake 19573163).
    "studio_courses/views/signup_events.py",
    "courses/services/registration_contacts.py",
    # Newsletter sync: job-failure ops alert (reconciliation retired).
    "accounts/services/newsletter_sync_health.py",
    "accounts/tests/test_newsletter_sync_health.py",
    # Per-course Studio operator scope (intake 5a672e3a).
    "accounts/course_operator_scope.py",
    "courses/admin/operator_scope.py",
    "courses/management/commands/course_operator_scope.py",
    "courses/models/operator_scope.py",
    "courses/services/operator_scopes.py",
    "studio_courses/tests/test_course_operator_scope.py",
    "accounts/management/commands/newsletter_sync_health.py",
    "accounts/management/commands/transactional_dead_deliveries.py",
    # Dead jobs / dead email deliveries notice, mailed by the host (not Relay).
    "core/dead_work.py",
    "core/management/commands/dead_work_alert.py",
    "core/tests/test_dead_work.py",
    # Re-send of the mail that died 9-18 December 2026 (owner, 2026-12-19).
    "core/mail_resend.py",
    "core/management/commands/resend_dead_mail.py",
    "core/tests/test_mail_resend.py",
    # No mail leaves with a context its template refuses (required keys).
    "core/mail_required.py",
    "core/mail_sender_audit.py",
    "core/tests/test_mail_required_context.py",
    "courses/tests/test_registration_contacts.py",
    "courses/services/cross_sell.py",
    "accounts/profile_links.py",
    "courses/tests/test_public_profile_x_link.py",
    "courses/services/viewer_state.py",
    "courses/tests/test_cross_sell.py",
    "courses/tests/test_query_budgets.py",
    "courses/management/commands/recover_failed_registrations.py",
    "courses/tests/test_recover_failed_registrations.py",
    # CMP catch-up ports (031b292/db90301, bfe9924).
    "courses/validators/github_repository.py",
    "courses/management/commands/flag_invalid_project_repositories.py",
    "courses/tests/test_project_repository_flags.py",
    "courses/tests/test_registration_concurrency.py",
    # Course-page registration flow (owner decision 2026-12-06).
    "courses/models/pending_registration.py",
    "courses/services/registration_flow.py",
    "courses/views/registration_panel.py",
    "courses/tests/test_registration_flow.py",
    "courses/tests/test_registration_account_lookup.py",
    "accounts/tests/test_newsletter_decision.py",
    "courses/models/homework_solution.py",
    "courses/tests/test_homework_solutions.py",
    "courses/views/homework_solution.py",
    "courses/tests/test_statistics_display_contract.py",
    "courses/tests/test_course_slash_aliases.py",
    "courses/views/registration_marketing.py",
    "courses/tests/test_registration_marketing.py",
    "courses/course_schedule_rows.py",
    "courses/tests/test_course_schedule_rows.py",
    "courses/tests/test_pg_index_migrations.py",
    "accounts/tests/test_user.py",
    "api/models.py",
    "api/tests/test_admin_health.py",
    "scripts/build_local_review_db.py",
    "scripts/capture_screenshots.py",
    "scripts/check_database_portability.py",
    "scripts/prepush_gate.py",
    "scripts/reseal_contracts.py",
    "scripts/install_git_hooks.py",
    "scripts/copy_lint.py",
    "scripts/render_course_platform_inventory.py",
    "scripts/verify_course_platform_adoption.py",
    "scripts/sync_course_platform.py",
    "scripts/prepare_course_platform_source.py",
    "accounts/backends.py",
    "accounts/identity_inventory.py",
    "accounts/identity_relations.py",
    "accounts/identity_relationship_evidence.py",
    "accounts/tests/test_course_enrollment_identity.py",
    "accounts/tests/course_enrollment_identity_fixture.py",
    "accounts/identity_resolution.py",
    "accounts/middleware.py",
    "accounts/studio_authorization.py",
    "accounts/auth.py",
    "accounts/views/impersonation.py",
    "accounts/tests/test_identity_quarantine_revocation.py",
    "accounts/tests/test_email_authentication_lookup.py",
    "accounts/tests/test_draft_session_auth.py",
    "accounts/tests/test_session_payload.py",
    "accounts/tests/test_cmp_learner_import_run_binding.py",
    "api/utils.py",
    "api/crud.py",
    "api/tests/test_json_body_shapes.py",
    "courses/votes.py",
    "courses/services/learner_duplicate_preflight.py",
    "courses/management/commands/learner_duplicate_preflight.py",
    "courses/tests/test_enrollment_mutation_safety.py",
    "courses/tests/test_project_vote_budget.py",
    "courses/tests/test_learner_duplicate_preflight.py",
    "courses/tests/test_time_spent_parsing_conventions.py",
    "courses/tests/test_project_submission_error_containment.py",
    "courses/tests/test_project_eval_review_binding.py",
    "courses/tests/test_project_review_slash_aliases.py",
    "courses/tests/test_cmp_learner_history_run_binding.py",
    "courses/services/courses_host_routing.py",
    "courses/tests/test_courses_host_routing.py",
    "courses/tests/test_legacy_cmp_paths.py",
    "courses/views/course_primary_action.py",
    "scripts/render_courses_host_routing.py",
    "scripts/tests/test_sync_course_repositories_cli.py",
    "scripts/tests/test_legacy_zoomcamp_username_allocation.py",
    "scripts/tests/test_scoring_import_atomicity.py",
    "scripts/tests/test_certificate_matching.py",
    "courses/tests/test_certificate_section.py",
    "scripts/tests/test_reviewed_release_import.py",
    "scripts/checkout_refresh.py",
    "scripts/tests/test_checkout_refresh.py",
    "scripts/rebuild_gate.py",
    "scripts/tests/test_rebuild_gate.py",
    "scripts/verify_local_dataset.py",
    "scripts/tests/test_verify_local_dataset.py",
    "scripts/ci.py",
    "scripts/content.py",
    "scripts/production_data.py",
    "scripts/seed_local_data.py",
    "scripts/tests/test_content.py",
    "scripts/tests/test_production_data.py",
    "scripts/tests/test_seed_local_data.py",
    "scripts/ui_deslop_check.py",
    "scripts/tests/test_ui_deslop_check.py",
    "api/safety.py",
    "api/tests/staff_credentials.py",
    "api/tests/test_staff_authority_boundary.py",
    "courses/services/course_family_identity.py",
    "courses/services/course_catalog_cards.py",
    "scripts/build_luma_event_identities.py",
    "scripts/tests/test_scoring_import_submitted_at.py",
    "course_management/mail_preferences.py",
    "course_management/package_mail.py",
    "course_management/relay_campaigns.py",
    "courses/tests/test_package_mail_flows.py",
    "courses/tests/test_relay_client_contract.py",
    # D1.2ca: the modules that replaced the retired Datamailer client.
    "accounts/email_preferences.py",
    "course_management/mail_payloads.py",
    "course_management/public_urls.py",
    "courses/management/commands/import_mail_category_optouts.py",
    # Intake 5e92fca7: course event series backfill (shared community-base series sync).
    "courses/management/commands/backfill_course_event_series.py",
    "courses/package_notifications.py",
    "courses/tests/test_package_notifications.py",
    "accounts/tests/test_username_allocation.py",
    "accounts/services/email_verification.py",
    "accounts/services/code_signup_profile.py",
    "accounts/tests/test_code_signup_profile.py",
    # Intake 568a0e1a: website erasure by exact email (operator CLI).
    "accounts/privacy_capabilities.py",
    "accounts/services/privacy_erasure.py",
    "accounts/services/privacy_export.py",
    "courses/services/mailchimp_course_tag_import.py",
    "courses/tests/test_family_page_content.py",
    "courses/tests/test_homework_submission_learning_public_markup.py",
    "courses/tests/test_mailchimp_course_tag_import.py",
    "courses/tests/test_registration_email_verification.py",
    "scripts/build_eventbrite_descriptions.py",
    "scripts/tests/test_eventbrite_registrant_source.py",
    "scripts/tests/test_identity_manifest.py",
    "scripts/tests/test_ml_zoomcamp_2021_identity_merge.py",
    "scripts/tests/test_registrant_import.py",
    "scripts/tests/test_registrant_additive.py",
    "scripts/tests/test_import_event_duplicate_merges.py",
    "scripts/tests/test_import_event_backfill.py",
    "scripts/tests/test_import_events_yaml.py",
    "scripts/tests/test_import_academy_sessions.py",
    "scripts/tests/test_import_academy_signups.py",
    "scripts/tests/test_legacy_project_urls.py",
    "scripts/tests/test_legacy_note_repair.py",
    "scripts/tests/test_import_email_audience_merge.py",
    "courses/tests/test_enrollment_error_accessibility.py",
    "studio_courses/tests/test_enrollment_sorting.py",
    "studio_courses/tests/test_signed_in_access_has_no_redirect_loop.py",
    "accounts/tests/test_login_never_loops_a_signed_in_user.py",
    "courses/tests/test_course_external_links.py",
    "courses/tests/test_course_family_landing.py",
    "courses/tests/test_d53a_source_routes.py",
    "courses/tests/test_course_illustrations.py",
    "courses/tests/test_family_project_gallery.py",
    "courses/tests/test_project_gallery_groups.py",
    "courses/tests/test_site_project_gallery.py",
    "courses/views/project_gallery_groups.py",
    # Homework stepper navigation (answered-step marks).
    "courses/templatetags/embedded_homework_tags.py",
    "courses/templatetags/homework_steps_nav.py",
    # Learner attempt flow, homework states, project criteria and the
    # cohort.yaml projects import.
    "courses/services/attempt_flow.py",
    "courses/views/homework_states.py",
    "courses/views/project_criteria.py",
    "courses/services/project_criteria_sets.py",
    "courses/tests/test_cohort_projects_import.py",
    "courses/tests/test_course_review_criteria_sets.py",
    "studio_courses/views/project_criteria.py",
    "studio_courses/tests/test_project_criteria.py",
    "courses/tests/test_homework_learner_state.py",
    "courses/templatetags/attempt_rail.py",
    # The course rail and the module page's syllabus.
    "courses/services/course_rail.py",
    "courses/services/module_syllabus.py",
    "courses/templatetags/course_rail.py",
    "courses/views/site_project_gallery.py",
    "scripts/dev/check_course_illustrations.py",
    "scripts/tests/test_check_course_illustrations.py",
    "courses/tests/test_cmp_certificate_reconciliation.py",
    "courses/tests/test_course_list_projects_section.py",
    "scripts/tests/test_cmp_certificate_reconciliation_cli.py",
    "courses/tests/test_dashboard_participation_counts.py",
    "courses/tests/test_leaderboard_project_stars.py",
    "courses/tests/test_course_family_docs_cross_link.py",
    "courses/tests/test_course_family_seo.py",
    "accounts/tests/test_d31_extension_models.py",
    "accounts/tests/test_identity_state_refresh_migration.py",
    "courses/models/learner_profile.py",
    "courses/templatetags/project_gallery.py",
    "courses/tests/test_learner_profile_refresh_migration.py",
    "courses/tests/test_moved_profile_field_readers.py",
    "courses/models/project_repo_enrichment.py",
    "courses/tests/test_homework_steps.py",
    "courses/tests/test_site_gallery_repo_enrichment.py",
    "courses/tests/test_site_gallery_structured_fields.py",
    "courses/views/homework_steps.py",
    "scripts/tests/test_import_project_repo_enrichment.py",
    "scripts/build_project_repo_enrichment.py",
    "scripts/tests/test_build_project_repo_enrichment.py",
    "api/tests/test_registration_campaign_company_stats.py",
    "courses/tests/test_submission_urls.py",
    "courses/views/submission_urls.py",
    # 456: the site-side adapter for the shared community-base project
    # submission form and its tests are new integration code, so lint,
    # format, and typecheck must reach them.
    "courses/services/project_form_adapter.py",
    "courses/tests/test_project_form_adapter.py",
    # Community-base PR #422 peer-review, management commands, and staff API wiring.
    "courses/management/commands/close_peer_review.py",
    "courses/management/commands/set_project_state.py",
    "courses/peer_review_capabilities.py",
    "courses/services/peer_review_admin.py",
    "courses/tests/test_cb_peer_review_integration.py",
    # 460: the live enrollment service that owns the confirmation mail, and
    # its submission-path tests, are new integration code.
    "courses/services/enrollment.py",
    "courses/tests/test_enrollment_confirmation_paths.py",
    # #467: launch runtime, models, CLI and tests are maintained integration code.
    "courses/announcement_jobs.py",
    "courses/launch_capabilities.py",
    "courses/launch_schemas.py",
    "courses/models/announcements.py",
    "courses/models/timing.py",
    "courses/services/launch_announcements.py",
    "courses/services/launch_assignments.py",
    "courses/services/launch_batch.py",
    "courses/services/launch_commands.py",
    "courses/services/launch_context.py",
    "courses/services/launch_fanout.py",
    "courses/services/launch_generation.py",
    "courses/services/launch_import_timing.py",
    "courses/services/launch_links.py",
    "courses/services/launch_queries.py",
    "courses/services/launch_reconcile.py",
    "courses/services/launch_status.py",
    "courses/services/launch_templates.py",
    "courses/services/launch_test_send.py",
    "courses/services/launch_timing.py",
    "courses/services/launch_transport.py",
    "courses/services/launch_validation.py",
    "courses/templatetags/launch_tags.py",
    "courses/tests/launch_support.py",
    "courses/tests/test_course_announcement_fanout.py",
    "courses/tests/test_course_launch.py",
    "courses/tests/test_course_launch_adapters.py",
    "courses/tests/test_course_launch_batch.py",
    "courses/tests/test_course_launch_cli.py",
    "courses/tests/test_course_launch_concurrency.py",
    "courses/tests/test_course_launch_destinations.py",
    "courses/tests/test_course_launch_delivery.py",
    "courses/tests/test_course_launch_review.py",
    "scripts/course_launch.py",
    "scripts/course_launch_client.py",
    "scripts/course_launch_presentation.py",
    # Application-gate registration path: the approval-campaign gate tests
    # are new integration code, so lint, format, and typecheck must reach them.
    "courses/tests/test_registration_application_gate.py",
    "courses/tests/test_registration_resource.py",
    "courses/registration_wall.py",
    "courses/tests/test_public_course_audit.py",
    # Registration double opt-in (mirror of CMP c2f7d87): new integration
    # code, so lint, format, and typecheck must reach it.
    "courses/email_validation.py",
    "courses/registration_confirmation.py",
    "courses/views/registration_confirmation.py",
    "courses/tests/test_registration_email_confirmation.py",
    # Confirm link latency (intake 8fe34533): standby read, conditional
    # update and one follow-up intent; new integration code.
    "courses/tests/test_registration_confirm_latency.py",
    # Application notifications (mirror of CMP intake 4d0452a8): operator
    # notice plus approve/reject applicant mail; new integration code.
    "courses/services/application_notifications.py",
    "courses/tests/test_application_notifications.py",
    # Daily operator registration digest (mirror of CMP's registration digest).
    "courses/registration_digest_jobs.py",
    "courses/models/registration_digest.py",
    "courses/services/registration_digest.py",
    "courses/management/commands/send_registration_digest.py",
    "courses/tests/test_registration_digest.py",
    # Application status visibility (intake 73dffed9): view tests for the
    # pending/approved/rejected/enrolled states; new integration code.
    "courses/tests/test_application_status_visibility.py",
    # Course registration POST latency (intake 488a5ac3): MX cache/bound and
    # warm member + visitor query budgets; new integration code.
    "courses/tests/test_registration_post_latency.py",
    # Registration POST primary statements (intake 921b7eb3): one-statement
    # claim, profile and job-intent writes; new integration code.
    "courses/tests/test_registration_primary_statements.py",
    # Sign-in primary statements (intake 921b7eb3): one session write per
    # sign-in, leaner sign-up and first link, timezone at sign-up.
    "accounts/tests/test_signin_primary_statements.py",
    # Shared lesson read shape (intake 2a3f03c4): no sibling bodies or module
    # overviews on the lesson page; new integration code.
    "courses/tests/test_shared_lesson_query_shape.py",
    # Cohort leaderboard cache-miss build (intake 1c968197): narrow-column
    # build, fixed query count and display-name invalidation; new integration code.
    "courses/tests/test_leaderboard_build_queries.py",
    # Homework and project pages (intake a3e1ee17): shared stats entry, one
    # read per learner row, no enrolment on a project view; new integration code.
    "courses/tests/test_homework_project_page_reads.py",
    # Course family boot warmup (intake f74583be): worker boot builds each visible
    # family's anonymous page context; new integration code.
    "courses/tests/test_course_family_warmup.py",
    # Sign-in latency (intake 9faef1b6): phase timing middleware, the
    # fewer-round-trip session store and their budgets; new integration code.
    "accounts/signin_phases.py",
    "accounts/session_store.py",
    "accounts/password_hashing.py",
    "accounts/tests/test_signin_phases.py",
    "accounts/github_oauth.py",
    "accounts/linkedin/__init__.py",
    "accounts/linkedin/provider.py",
    "accounts/linkedin/urls.py",
    "accounts/linkedin/views.py",
    "accounts/tests/test_linkedin_oidc.py",
    "accounts/tests/test_github_oauth.py",
    # Request phase timing (intake bc7fe144): thread wait, CPU, SQL and Redis
    # per request in the access log; new integration code.
    "core/request_phases.py",
    "core/tests/test_request_phases.py",
    # Signed Relay callbacks acknowledge durable worker jobs within a fixed SQL budget.
    "core/job_handoffs.py",
    "core/jobs_ingress.py",
    "core/tests/test_jobs_ingress.py",
    # Async scoring (intake 66c82804): scoring/notify handlers moved off the
    # request path onto jobs_worker; new integration code.
    "courses/scoring_jobs.py",
    "courses/tests/test_scoring_async.py",
    # Intake baa84282: configured eligibility, nightly approval, and preview.
    "courses/genmedia_policy.py",
    "courses/genmedia_approval.py",
    "courses/management/commands/plan_genmedia_decisions.py",
    "courses/tests/test_genmedia_approval.py",
    # Project repository availability (repo_status, hourly worker batches).
    "courses/services/repo_availability.py",
    "courses/services/project_repo_status_admin.py",
    "courses/repo_status_jobs.py",
    "courses/management/commands/check_project_repos.py",
    "courses/tests/test_repo_availability.py",
    # Daily ops notice for unscored past-deadline coursework (intake 6811516a).
    "courses/overdue_coursework_jobs.py",
    "courses/tests/test_overdue_coursework_jobs.py",
    # Hourly large-payload mail canary through the Relay path.
    "core/mail_canary.py",
    "core/tests/test_mail_canary.py",
    "courses/management/commands/send_submission_announcement.py",
    "courses/tests/test_send_submission_announcement.py",
    # Fast pages (intake bf001b67): the OAuth callback server-side budget.
    "accounts/tests/test_oauth_callback_budget.py",
    "accounts/tests/test_login_identity.py",
    # Fast pages (intake bf001b67): warm query budgets for the logged-in
    # account pages (member home is pinned with the public budgets).
    "accounts/tests/test_logged_in_page_budgets.py",
    "accounts/tests/test_welcome_query_budgets.py",
    # Intake 81995d56 (t1832u follow-up): counts-only usage measurement for
    # the retirement surfaces is new integration code, so lint, format, and
    # typecheck must reach it.
    "scripts/measure_retirement_surfaces.py",
    "scripts/tests/test_measure_retirement_surfaces.py",
    # Intake 1a849b81: the banner generator that renders the event banners and
    # the wiki OG image in the site design system.
    "scripts/banners/render.py",
    # Issue #515: the one-time Astro Academy to content-repository converter.
    "scripts/convert_academy_source.py",
    # Intake 09a9a574: builds the four full-syllabus PDFs the signup backend mails.
    "scripts/build_academy_syllabus_pdfs.py",
    # Owner request: no account entrance dead-ends whatever the sign-in
    # configuration (account-entry state, the no-provider system check).
    "accounts/account_entry.py",
    "accounts/checks.py",
    "accounts/tests/provider_fixtures.py",
    "accounts/tests/test_account_entry.py",
    "courses/tests/test_registration_gate_production.py",
    # Email + password accounts (allauth login/signup, verification).
    "accounts/tests/test_password_accounts.py",
    "accounts/views/signed_in.py",
    # Site feedback 3.1: /courses catalogue facets, filters and reviews.
    "courses/catalog_facets.py",
    "courses/tests/test_course_catalog_feedback.py",
    # Owner, 2026-12-09: course length = (modules + 1) + 3 x projects to pass.
    "courses/tests/test_course_duration_formula.py",
    # Owner, 2026-12-10: a confirmed cohort span as the length, and the family
    # page's Course schema (intake 763286ac).
    "courses/course_structured_data.py",
    "courses/tests/test_course_structured_data.py",
    # Learner-profile gate, per-course registration questions, signup email
    # consent and the CMP learner-profile reconciler.
    "accounts/services/cmp_learner_profile_import.py",
    "accounts/services/newsletter_consent.py",
    # Site -> Relay newsletter pushes (email-audience-merge.md, decision 4).
    "accounts/newsletter_jobs.py",
    "accounts/identity_monitoring.py",
    "accounts/erasure_jobs.py",
    "accounts/services/erasure_download.py",
    "accounts/tests/test_erasure_download.py",
    "accounts/views/erasure_download.py",
    "accounts/tests/test_identity_monitoring.py",
    "accounts/services/course_interest.py",
    "accounts/services/newsletter_relay.py",
    "accounts/tests/relay_fixtures.py",
    "accounts/tests/test_course_interest.py",
    "accounts/tests/test_newsletter_relay_sync.py",
    "accounts/views/course_interest.py",
    "accounts/services/downloads_catalog.py",
    "accounts/services/registration_resource.py",
    "accounts/tests/test_downloads_catalog.py",
    "accounts/tests/test_announcement_relations.py",
    "accounts/views/downloads.py",
    "accounts/tests/test_cmp_learner_profile_import.py",
    "accounts/tests/test_email_confirm_banners.py",
    "accounts/tests/test_signup_newsletter_consent.py",
    "accounts/tests/test_email_verification_flow.py",
    "accounts/views/newsletter.py",
    "accounts/views/verification_sent.py",
    "accounts/management/commands/deactivate_unverified_accounts.py",
    "courses/migration_validators.py",
    "courses/registration_questions.py",
    "courses/services/learner_profile_gate.py",
    "courses/tests/test_learner_profile_gate.py",
    "test_support/learner_profile.py",
    "scripts/transparent_article_images.py",
    "scripts/tests/test_transparent_article_images.py",
    "courses/management/commands/attach_unlinked_registrations.py",
    "courses/services/registration_attach.py",
    "courses/tests/test_registration_attach.py",
    "courses/tests/test_registration_upcoming_copy.py",
    # Course family release 0-2: primary action, structure, catalogue hero, partials.
    "courses/views/family_primary_action.py",
    "courses/tests/test_course_family_primary_action.py",
    "courses/tests/test_course_family_structure.py",
    "courses/tests/test_course_list_hero.py",
    "courses/tests/test_course_page_partials.py",
    # Project gallery performance: query budget and shared-cache contract.
    "courses/tests/test_site_project_gallery_query_budget.py",
    "courses/tests/test_site_project_gallery_cache.py",
    "courses/tests/test_site_project_gallery_max_scores.py",
    # Gallery rows off the prefetch list, shared pk list, robots (intake d981bebb).
    "courses/tests/test_project_gallery_shared_prefetch.py",
    # Signed-in public parts from the shared cache (intake fd400b73).
    "courses/tests/test_signed_in_shared_cache_cohort.py",
    "courses/tests/test_signed_in_shared_cache_home.py",
    "courses/tests/test_signed_in_shared_cache_lesson.py",
    "courses/tests/test_signed_in_shared_cache_projects.py",
    # Signed-in family landing public half from the shared cache (intake 912defc0).
    "courses/tests/test_signed_in_shared_cache_family.py",
    # Background refresh of family pages and shared halves (intake 8b1768de).
    "courses/tests/test_family_page_refresh.py",
    # Cohort page costs: dashboard, module homework, homework page cache (intake 2a615bbd).
    "courses/tests/test_cohort_page_costs.py",
    # Personal invite links on every course (CMP referral program, generalised).
    "courses/models/invite.py",
    "courses/services/invite_links.py",
    "courses/tests/test_invite_links.py",
    # Cohort invite page, referral leaderboard and milestone rewards (intake 8c371ed0).
    "courses/admin/referral_rewards.py",
    "courses/management/commands/referral_rewards.py",
    "courses/models/referral_rewards.py",
    "courses/services/referral_progress.py",
    "courses/tests/test_referral_rewards.py",
    "courses/views/referrals.py",
    # Email as the course-registration verification identity (intake 196ce58e).
    "courses/models/email_verification.py",
    "courses/services/email_verification.py",
    # Claiming a registration made with another email (2026-12-25).
    "courses/management/commands/registration_claim_report.py",
    "courses/models/registration_claim.py",
    "courses/services/registration_claim.py",
    "courses/tests/test_registration_claim.py",
    "courses/views/registration_claim.py",
    "courses/tests/test_registration_email_identity.py",
    "courses/tests/test_cohort_path_only.py",
    # Transactional mail health, homework answer batching, Tailwind & illustration builders.
    "accounts/tests/test_transactional_mail_health.py",
    "courses/tests/test_homework_answer_batching.py",
    "scripts/build_course_platform_tailwind.py",
    "scripts/build_illustration_delivery.py",
    # Studio routes with loginas unmounted; signed-in /courses shared cache.
    "studio_courses/tests/test_production_login_as_routes.py",
    "courses/tests/test_signed_in_shared_cache_course_list.py",
    # Anonymous leaderboard page cache and its score-change drop (intake 633ca85c).
    "courses/tests/test_leaderboard_page_cache.py",
    "courses/templatetags/leaderboard_rows.py",
    "courses/tests/test_leaderboard_rows.py",
    "courses/services/project_description.py",
    "courses/tests/test_project_page_states.py",
    # Operator cohort package-mail preview and explicit test-send (intake 07d53653).
    "course_management/package_mail_preview.py",
    "api/views/course_package_mail.py",
    "api/openapi/package_mail.py",
    "api/tests/test_course_package_mail.py",
    # MediaGen's next-edition and teach-out mail (intake 86d65727).
    "courses/tests/test_mediagen_mail_wording.py",
    # A lesson's links to repository files open the file on GitHub (owner, 2026-12-11).
    "courses/lesson_file_links.py",
    "courses/tests/test_lesson_file_links.py",
    # Expired-Studio-session recovery: the sign-in-again handoff shared by the
    # Studio capability gate and the Q&A host pages (owner-approved live fix).
    "accounts/studio_recovery.py",
    # The shared deadline line (courses/_deadline.html) and where it is drawn
    # (audit 2026-12-17, Hub intake ef987a46).
    "courses/tests/test_deadline_line.py",
    # Course learner-journey bug fixes: required review criteria, save
    # confirmations and the zero total score (audit 2026-12-17, intake ef987a46).
    "courses/tests/test_project_eval_required_criteria.py",
    "courses/tests/test_save_confirmations.py",
    "courses/tests/test_course_total_score_line.py",
    # Design token reference generator (audit 2026-12-17, intake ef987a46).
    "scripts/build_design_tokens_reference.py",
)
PRODUCTION_IMPORT_PYTHON: Final = (
    "scripts/prod",
    "scripts/prod/sync_homework_solutions.py",
    "scripts/prod/import_project_repo_enrichment.py",
    "scripts/prod/import_tour.py",
    # Historic survey editions: new production-import code, listed after the
    # directory so mypy walks it once and the adoption-gate test sees the opt-in.
    "scripts/prod/import_community_surveys.py",
    "scripts/prod/community_surveys/__init__.py",
    "scripts/prod/community_surveys/schema.py",
    "courses/services/cmp_content_import.py",
    "courses/services/cmp_learner_history_import.py",
    "courses/services/cmp_certificate_reconciliation.py",
    "scripts/prod/import_cmp_enrollment_certificates.py",
    "scripts/prod/import_cmp_learner_profiles.py",
    # Listed after the directory so _dedupe_typecheck_paths drops the file
    # for mypy (the directory walk already covers it) while the adoption-gate
    # coverage test still sees the opt-in by path.
    "scripts/prod/import_shared_course_platform.py",
    "scripts/prod/registration_sources/luma_events.py",
    "scripts/tests/test_import_shared_course_platform.py",
    "scripts/tests/test_import_shared_course_platform_defaults.py",
    # One-time Production AI campaign bootstrap: new production-import code.
    # Listed after the directory so _dedupe_typecheck_paths drops the file
    # for mypy (the directory walk already covers it) while the adoption-gate
    # coverage test still sees the opt-in by path.
    "scripts/prod/import_production_ai_campaign.py",
    # Reviewed duplicate-event merge: new production-import code. Listed after
    # the directory for the same reason as the entries above.
    "scripts/prod/import_event_duplicate_merges.py",
    # Reviewed /courses catalogue facets (site feedback 3.1).
    "scripts/prod/import_course_catalog_facets.py",
    # Every event is created with its picture.
    "scripts/prod/event_pictures.py",
    # Reviewed event backfill (pictures, fields, sponsors) from a staged manifest.
    "scripts/prod/import_event_backfill.py",
    # Reviewed event -> course cohort mapping and website Q&A move (2026-12-05).
    "scripts/prod/import_event_cohorts.py",
    # Academy sessions (Hireable With AI series, Zoom links) from the synced content repo.
    "scripts/prod/import_academy_sessions.py",
    # Newsletter audience merge: CMP + Mailchimp + Relay + website consent.
    "scripts/prod/import_email_audience_merge.py",
    # Reviewed podcast episode pictures (card / -yt / -og).
    "scripts/prod/import_podcast_episode_pictures.py",
    # Academy signups, waitlist and recording requests from the retired backend.
    "scripts/prod/academy_backend_export.py",
    "scripts/prod/import_academy_signups.py",
    # Legacy Zoomcamp project links: each learner's own repository or none.
    "scripts/prod/import_legacy_project_url_repair.py",
    "scripts/prod/legacy_zoomcamp/project_urls.py",
    # Legacy Zoomcamp import note: replaced by plain descriptions.
    "scripts/prod/import_legacy_note_repair.py",
    # CMP registration referrals (GenMedia invites, cross-sell) onto referred_by.
    "courses/services/cmp_registration_referral_import.py",
    "courses/tests/test_cmp_registration_referral_import.py",
    "scripts/prod/import_cmp_registration_referrals.py",
    # GenMedia decisions CMP already announced, recorded without a second email.
    "courses/services/cmp_genmedia_decision_import.py",
    "courses/tests/test_cmp_genmedia_decision_import.py",
    "scripts/prod/import_cmp_genmedia_decisions.py",
    # Historical Mailchimp course registrations onto CourseRegistration.
    "courses/services/historical_certificate_import.py",
    "courses/services/historical_registration_import.py",
    "courses/tests/test_historical_certificate_import.py",
    "courses/tests/test_historical_registration_import.py",
    # Closed GenMedia campaign reads as a waitlist, not a live application.
    "courses/tests/test_closed_genmedia_waitlist.py",
    "scripts/prod/import_historical_certificates.py",
    "scripts/prod/import_historical_course_registrations.py",
    # Event-episode link batch repair script.
    "scripts/prod/import_event_episode_link_fixes.py",
    # Per-member cache of the signed-in home's context (intake 7e1c92f6).
    "courses/services/member_home_cache.py",
)
TYPECHECK_PATHS: Final = (
    "slack_access",
    "partners",
    "onboarding",
    "manage.py",
    "website",
    "core",
    "content",
    "content_sync",
    "events",
    "studio",
    "deploy",
    "ci",
    "test_support",
    "conftest.py",
    "sitecustomize.py",
    "review_import",
    "management_auth",
    "management_api",
    "management_registry.py",
    *ADOPTION_INTEGRATION_PYTHON,
    *PRODUCTION_IMPORT_PYTHON,
)


def _dedupe_typecheck_paths(paths: tuple[str, ...]) -> tuple[str, ...]:
    """Drop file paths already covered by a directory entry earlier in the list.

    mypy aborts with "Duplicate module named" when the same module arrives via
    both a directory and a file inside it, which is exactly how a bare file
    opt-in under an already-listed directory reads here.
    """

    kept = []
    for i, path in enumerate(paths):
        covered = any(
            os.path.isdir(earlier) and (path + "/").startswith(earlier.rstrip("/") + "/")
            for earlier in paths[:i]
        )
        if not covered:
            kept.append(path)
    return tuple(kept)


# ``copy-lint`` is a quality task here and in the pre-push gate, and not a
# target of the versioned contract in ``ci/quality_contract.py``: promotion and
# rollback apply that contract to older release checkouts, which do not have it.
QUALITY_TASKS: Final = (
    "database-portability-check",
    "security-check",
    "copy-lint",
    "lint",
    "format-check",
    "typecheck",
    "migrations-check",
    "django-check",
    "deployment-check",
    "test-ci",
)
TASKS: Final = {
    "setup",
    "install-git-hooks",
    "lock-check",
    "core-source-check",
    "core-link",
    "core-unlink",
    "copy-lint",
    "lint",
    "format",
    "format-check",
    "typecheck",
    "migrations-check",
    "django-check",
    "deployment-check",
    "security-check",
    "security-artifact-scan",
    "database-portability-check",
    "terraform-seo-source-check",
    "test-core",
    "check-openapi",
    "check-management-parity",
    "test-content",
    "test-course-platform-sync",
    "course-platform-source-checkout",
    "course-platform-sync-dry-run",
    "course-platform-sync",
    "test",
    "test-django-full",
    "test-owner-behaviour",
    "test-ci",
    "verification-plan",
    "verification-run",
    "verification-quality",
    "verification-container",
    "verification-full",
    "verification-evidence-check",
    "verification-report-check",
    "test-ci-focused",
    "test-factories",
    "test-migrations",
    "test-playwright-core",
    "test-playwright-smoke",
    "test-playwright",
    "test-playwright-quarantined",
    "test-accessibility",
    "test-browser",
    "test-remote-readonly",
    "test-remote-mutation",
    "test-live-email",
    "test-live-provider",
    "test-all",
    "worker",
}


def _python(*arguments: str) -> tuple[str, ...]:
    return (*UV, "python", *arguments)


def _module(module: str, *arguments: str) -> tuple[str, ...]:
    return _python("-m", module, *arguments)


def _pytest(*arguments: str) -> tuple[str, ...]:
    return (*UV, "pytest", *arguments)


def _environment(**updates: str) -> dict[str, str]:
    environment = os.environ.copy()
    environment.update(updates)
    return environment


def _test_environment(*, async_unsafe: bool = False) -> dict[str, str]:
    updates = {
        "DTC_TEST_RUN_ID": os.environ.get("DTC_TEST_RUN_ID", f"ci-{os.getpid()}"),
        "DJANGO_SETTINGS_MODULE": "website.settings.test",
        # Test commands own their offline media backend.  Inheriting an ambient
        # production-shaped ``s3`` value makes the same maintained command
        # contact the network (or fail for missing credentials) depending on
        # the invoking developer shell.
        "PUBLIC_MEDIA_STORE_BACKEND": TEST_MEDIA_STORE,
    }
    if async_unsafe:
        updates["DJANGO_ALLOW_ASYNC_UNSAFE"] = "true"
    environment = _environment(**updates)
    for name in TEST_ENVIRONMENT_UNSET:
        environment.pop(name, None)
    return environment


def _typecheck_environment() -> dict[str, str]:
    """Return a clean Django-plugin environment without claiming a test run."""

    environment = _environment(PUBLIC_MEDIA_STORE_BACKEND=TEST_MEDIA_STORE)
    environment.pop("DTC_TEST_RUN_ID", None)
    for name in TEST_ENVIRONMENT_UNSET:
        environment.pop(name, None)
    return environment


def _source_policy_environment() -> dict[str, str]:
    environment = _environment(
        PYTHONNOUSERSITE="1",
        UV_PROJECT_ENVIRONMENT=str(PROJECT_ROOT / ".tmp/source-policy-proof-venv"),
    )
    for name in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV"):
        environment.pop(name, None)
    return environment


def _source_policy_command() -> tuple[str, ...]:
    return (
        "uv",
        "run",
        "--project",
        SOURCE_POLICY_PROJECT,
        "--frozen",
        "python",
        "-m",
        "pytest",
        "-p",
        "ci.source_policy_proof.preflight",
        "--rootdir",
        ".",
        "--confcutdir",
        SOURCE_POLICY_PROJECT,
        "-c",
        f"{SOURCE_POLICY_PROJECT}/pyproject.toml",
        SOURCE_POLICY_TEST,
        "-q",
    )


def _run(command: tuple[str, ...], *, environment: dict[str, str] | None = None) -> None:
    subprocess.run(command, cwd=PROJECT_ROOT, env=environment, check=True)


def _required_environment(*names: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for name in names:
        value = os.environ.get(name, "").strip()
        if not value:
            raise ValueError(f"{name} is required")
        values[name] = value
    return values


def _path_environment(name: str) -> str:
    return os.environ.get(name, f".tmp/{name.lower().replace('_', '-')}")


def _run_quality_task(task: str) -> None:
    if task == "database-portability-check":
        _run(_python("scripts/check_database_portability.py"))
    elif task == "security-check":
        security_directory = PROJECT_ROOT / ".tmp/security"
        security_directory.mkdir(parents=True, exist_ok=True)
        vulnerability_output = os.environ.get(
            "SECURITY_VULNERABILITY_EVIDENCE",
            ".tmp/security/security-vulnerability-scan.json",
        )
        _run(
            _module(
                "scripts.security_baseline",
                "--repository",
                ".",
                "--output",
                ".tmp/security/security-baseline.json",
            )
        )
        _run(
            _module(
                "scripts.security_vulnerability_scan",
                "--repository",
                ".",
                "--output",
                vulnerability_output,
            )
        )
        _run(
            _module(
                "scripts.security_canary_artifact",
                "--output",
                ".tmp/security/security-redaction-canary.json",
            )
        )
        _run_quality_task("security-artifact-scan")
    elif task == "security-artifact-scan":
        security_inputs = shlex.split(
            os.environ.get(
                "SECURITY_ARTIFACT_INPUTS",
                ".tmp/security/security-baseline.json "
                ".tmp/security/security-vulnerability-scan.json "
                ".tmp/security/security-redaction-canary.json",
            )
        )
        canaries = shlex.split(
            os.environ.get(
                "SECURITY_ARTIFACT_CANARIES",
                "synthetic-secret-canary synthetic-email@example.invalid synthetic-token-canary",
            )
        )
        command = list(_module("scripts.security_artifact_scan"))
        for artifact in security_inputs:
            command.extend(("--input", artifact))
        for canary in canaries:
            command.extend(("--canary", canary))
        command.extend(("--output", ".tmp/security/security-artifact-scan.json"))
        (PROJECT_ROOT / ".tmp/security").mkdir(parents=True, exist_ok=True)
        _run(tuple(command))
    elif task == "copy-lint":
        _run(_module("scripts.copy_lint"))
    elif task == "lint":
        _run(_run_ruff("check"))
    elif task == "format":
        _run(_run_ruff("format"))
    elif task == "format-check":
        _run(_run_ruff("format", "--check"))
    elif task == "typecheck":
        _run(
            (*UV, "mypy", *_dedupe_typecheck_paths(TYPECHECK_PATHS)),
            environment=_typecheck_environment(),
        )
    elif task == "migrations-check":
        _run(
            _python("manage.py", "makemigrations", "--check", "--dry-run"),
            environment=_test_environment(),
        )
    elif task == "django-check":
        _run_task("check-openapi")
        _run_task("check-management-parity")
        _run(_python("manage.py", "check"), environment=_test_environment())
    elif task == "deployment-check":
        static_root = PROJECT_ROOT / ".tmp" / "deployment-check-staticfiles" / secrets.token_hex(8)
        collectstatic_environment = _environment(
            DJANGO_SETTINGS_MODULE="website.settings.collectstatic",
            DTC_STATIC_ROOT=str(static_root),
        )
        for name in (
            "DATABASE_URL",
            "DJANGO_ALLOWED_HOSTS",
            "DJANGO_CSRF_TRUSTED_ORIGINS",
            "DJANGO_SECRET_KEY",
            "DTC_ENVIRONMENT",
            "DTC_SQLITE_PATH",
            "DTC_TEST_RUN_ID",
        ):
            collectstatic_environment.pop(name, None)
        environment = _environment(
            DTC_ENVIRONMENT="production",
            DTC_STATIC_ROOT=str(static_root),
            VERSION="20260809-143205-aaaaaaa",
            SOURCE_SHA="a" * 40,
            IMAGE_DIGEST="sha256:" + "b" * 64,
            DJANGO_SETTINGS_MODULE="website.settings.production",
            DJANGO_SECRET_KEY=secrets.token_urlsafe(64),
            DATABASE_URL="postgresql://check:check@127.0.0.1:5432/check",
            DJANGO_ALLOWED_HOSTS="example.invalid",
            DJANGO_CSRF_TRUSTED_ORIGINS="https://example.invalid",
            PUBLIC_MEDIA_STORE_BACKEND="s3",
            PUBLIC_MEDIA_S3_BUCKET="deployment-check-placeholder",
            AWS_ACCESS_KEY_ID="deployment-check-placeholder",
            AWS_SECRET_ACCESS_KEY="deployment-check-placeholder",
        )
        try:
            _run(
                _python("manage.py", "collectstatic", "--noinput"),
                environment=collectstatic_environment,
            )
            _run(
                _python("manage.py", "check", "--deploy", "--fail-level", "ERROR"),
                environment=environment,
            )
        finally:
            shutil.rmtree(static_root, ignore_errors=True)
    elif task == "test-ci":
        _run_test_task("test-ci")
    elif task == "terraform-seo-source-check":
        values = _required_environment(
            "AWS_INFRA_REPOSITORY", "AWS_INFRA_REVISION", "AWS_INFRA_EXPECTED_COMMIT"
        )
        _run(
            _python(
                "-m",
                "scripts.verify_development_seo_terraform",
                "--repository",
                values["AWS_INFRA_REPOSITORY"],
                "--revision",
                values["AWS_INFRA_REVISION"],
                "--expected-commit",
                values["AWS_INFRA_EXPECTED_COMMIT"],
            )
        )
    else:
        raise ValueError(f"unknown quality task: {task}")


def _run_ruff(*arguments: str) -> tuple[str, ...]:
    return (*UV, "ruff", *arguments, ".", *ADOPTION_INTEGRATION_PYTHON, *PRODUCTION_IMPORT_PYTHON)


def _run_ci_contracts() -> None:
    _run(_pytest("ci/tests", "tests_ci", "test_support/tests/test_marker_registry.py", "-q"))
    _run(_source_policy_command(), environment=_source_policy_environment())


def _run_test_task(task: str, *, profile: str | None = None) -> int:
    if task in {"test", "test-django-full"}:
        _run(
            _python("manage.py", "test", "--parallel", "--noinput"),
            environment=_test_environment(),
        )
    elif task == "test-core":
        _run(
            _python(
                "manage.py",
                "test",
                "--noinput",
                "accounts",
                "core",
                "studio",
                "api",
                "management_auth",
                "management_api",
                "--parallel",
            ),
            environment=_test_environment(),
        )
    elif task == "test-content":
        _run(_python("manage.py", "test", "content.tests"), environment=_test_environment())
    elif task == "test-owner-behaviour":
        # The fast protected owner-behaviour suite the pre-push gate runs on
        # every direct push to main (rollback audit, intake d8a1f745 /
        # t4312u).  The label list lives in scripts/prepush_gate.py so the
        # gate, this task and CI can never drift apart.  When this file runs
        # as ``python scripts/ci.py`` only scripts/ is on sys.path, so the
        # project root is added exactly like scripts/prepush_gate.py does.
        if str(PROJECT_ROOT) not in sys.path:
            sys.path.insert(0, str(PROJECT_ROOT))
        from scripts.prepush_gate import PROTECTED_BEHAVIOUR_TESTS

        _run(
            _python("manage.py", "test", "--noinput", *PROTECTED_BEHAVIOUR_TESTS),
            environment=_test_environment(),
        )
    elif task == "test-course-platform-sync":
        _run(_pytest("scripts/tests/test_sync_course_platform.py", "-q"))
    elif task == "test-ci":
        _run_ci_contracts()
    elif task == "test-ci-focused":
        selection = _required_environment("CI_SELECTION_PATH")["CI_SELECTION_PATH"]
        _run(
            _module("ci.focused_tests", "--selection", selection),
            environment=_test_environment(),
        )
    elif task == "test-factories":
        _run(
            _pytest(
                "test_support/tests/test_factories.py",
                "test_support/tests/test_runtime.py",
                "test_support/tests/test_safety.py",
                "test_support/tests/test_marker_registry.py",
                "-q",
            ),
            environment=_test_environment(),
        )
    elif task == "test-migrations":
        _run(
            _python(
                "manage.py",
                "test",
                "--noinput",
                "test_support.tests.test_migrations",
                "content.tests.test_editorial_route_migration_contract",
            ),
            environment=_test_environment(),
        )
    elif task in {
        "test-playwright",
        "test-playwright-core",
        "test-playwright-smoke",
        "test-playwright-quarantined",
        "test-accessibility",
    }:
        return _run_playwright(task, profile=profile)
    elif task == "test-browser":
        return _run_playwright("test-playwright", profile=profile)
    elif task in {
        "test-remote-readonly",
        "test-remote-mutation",
        "test-live-email",
        "test-live-provider",
    }:
        marker = task.removeprefix("test-")
        _run(
            _pytest("-m", marker, "-v"),
            environment=_environment(DTC_TEST_SAFETY_COMMAND=marker),
        )
    else:
        raise ValueError(f"unknown test task: {task}")
    return 0


def _run_playwright(task: str, *, profile: str | None) -> int:
    environment = _test_environment(async_unsafe=True)
    if task == "test-playwright-quarantined":
        marker = (
            "quarantine and not remote_readonly and not remote_mutation "
            "and not live_email and not live_provider"
        )
    elif task == "test-accessibility":
        marker = (
            "accessibility and not remote_readonly and not remote_mutation "
            "and not live_email and not live_provider"
        )
    else:
        selected_profile = (
            profile
            or {
                "test-playwright": "full",
                "test-playwright-core": "core",
                "test-playwright-smoke": "smoke",
            }[task]
        )
        marker = {
            "full": "(smoke or core or full) and " + PLAYWRIGHT_EXCLUSIONS,
            "core": "core and " + PLAYWRIGHT_EXCLUSIONS,
            "smoke": "smoke and " + PLAYWRIGHT_EXCLUSIONS,
        }[selected_profile]
    test_paths = ("playwright_tests",)
    if task == "test-accessibility":
        test_paths = ("playwright_tests/test_accessibility.py",)
    command = list(_pytest(*test_paths, "-p", "ci.playwright_flake_policy"))
    command.extend(("-o", "faulthandler_timeout=120", "-m", marker, "-v"))
    if task == "test-playwright-smoke":
        command = [
            "timeout",
            "--foreground",
            "--signal=TERM",
            "--kill-after=30s",
            "600s",
            *command,
        ]
    result = subprocess.run(tuple(command), cwd=PROJECT_ROOT, env=environment, check=False)
    if task == "test-playwright-quarantined" and result.returncode == 5:
        return 0
    if result.returncode:
        raise subprocess.CalledProcessError(result.returncode, command)
    return 0


def _verification_value(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _verification_plan() -> None:
    output_directory = Path(_verification_value("VERIFY_OUTPUT_DIR", ".tmp/verification"))
    evidence_directory = Path(
        _verification_value("VERIFY_EVIDENCE_DIR", str(output_directory / "evidence"))
    )
    plan = _verification_value("VERIFY_PLAN", str(output_directory / "verification-plan.json"))
    output_directory.mkdir(parents=True, exist_ok=True)
    evidence_directory.mkdir(parents=True, exist_ok=True)
    base = subprocess.run(
        ("git", "rev-parse", _verification_value("VERIFY_BASE_SHA", "HEAD")),
        cwd=PROJECT_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    head = subprocess.run(
        ("git", "rev-parse", _verification_value("VERIFY_HEAD_SHA", "HEAD")),
        cwd=PROJECT_ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    selection = output_directory / "ci-selection.json"
    _run(
        _module(
            "ci.classifier",
            "select",
            "--repository",
            ".",
            "--event",
            "push",
            "--base",
            base,
            "--after",
            head,
            "--github-sha",
            head,
            "--release-sha",
            head,
            "--output",
            str(selection),
        )
    )
    _run(
        _module(
            "ci.verification",
            "plan",
            "--repository",
            ".",
            "--base",
            base,
            "--head",
            head,
            "--selection",
            str(selection),
            "--evidence-directory",
            str(evidence_directory),
            "--consumer",
            _verification_value("VERIFY_CONSUMER", "engineer"),
            "--include-worktree",
            "--output",
            plan,
        )
    )


def _verification_evidence_check() -> None:
    plan = _verification_value("VERIFY_PLAN", ".tmp/verification/verification-plan.json")
    evidence_directory = _verification_value("VERIFY_EVIDENCE_DIR", ".tmp/verification/evidence")
    consumer = _verification_value("VERIFY_CONSUMER", "engineer")
    _run(_module("ci.verification", "validate-plan", "--plan", plan))
    _run(
        _module(
            "ci.verification",
            "validate-evidence-directory",
            "--directory",
            evidence_directory,
            "--plan",
            plan,
            "--consumer",
            consumer,
        )
    )


def _verification_report_check() -> None:
    _verification_evidence_check()
    plan = _verification_value("VERIFY_PLAN", ".tmp/verification/verification-plan.json")
    evidence_directory = _verification_value("VERIFY_EVIDENCE_DIR", ".tmp/verification/evidence")
    report = _verification_value("VERIFY_REPORT", ".tmp/verification/verification-report.json")
    phase = _verification_value("VERIFY_PHASE", os.environ.get("VERIFY_CONSUMER", "engineer"))
    pending = ("--allow-pending",) if phase == "engineer" else ()
    _run(
        _module(
            "ci.verification",
            "report",
            "--plan",
            plan,
            "--result-directory",
            evidence_directory,
            "--phase",
            phase,
            "--output",
            report,
        )
    )
    _run(
        _module(
            "ci.verification",
            "validate-report",
            "--plan",
            plan,
            "--report",
            report,
            "--evidence-directory",
            evidence_directory,
            *pending,
        )
    )


def _verification_run() -> int:
    plan = _verification_value("VERIFY_PLAN", ".tmp/verification/verification-plan.json")
    evidence_directory = _verification_value("VERIFY_EVIDENCE_DIR", ".tmp/verification/evidence")
    _run(_module("ci.verification", "validate-plan", "--plan", plan))
    command = list(
        _module(
            "ci.runner",
            "--plan",
            plan,
            "--repository",
            ".",
            "--output-directory",
            evidence_directory,
            "--worktree",
            _verification_value("VERIFY_WORKTREE", "local"),
            "--producer-role",
            _verification_value("VERIFY_PRODUCER_ROLE", "engineer"),
        )
    )
    issue = os.environ.get("VERIFY_ISSUE")
    if issue:
        command.extend(("--issue", issue))
    runner = subprocess.run(tuple(command), cwd=PROJECT_ROOT, check=False)
    try:
        _verification_report_check()
    except subprocess.CalledProcessError as error:
        return error.returncode
    return runner.returncode


def _verification_full() -> None:
    _verification_quality()
    _run(_python("manage.py", "migrate", "--noinput"), environment=_test_environment())
    _run_test_task("test-factories")
    _run_test_task("test-migrations")
    _run_test_task("test")
    _run_test_task("test-playwright", profile="full")
    _run_verification_container()


def _verification_quality() -> None:
    for task in QUALITY_TASKS:
        try:
            _run_quality_task(task)
        except (subprocess.CalledProcessError, ValueError):
            # ci.yml cancels its own run right after this fails, which hides
            # the failure behind a bare "cancelled". This annotation is what
            # deploy.ci_verdict reads back to name the failed quality task.
            print(f"::error title=quality::quality task failed: {task}", flush=True)
            raise


def _run_verification_container() -> None:
    output = _verification_value(
        "VERIFY_CONTAINER_OUTPUT", ".tmp/verification/evidence/container-check.json"
    )
    _run(_module("ci.container_check", "--repository", ".", "--output", output))


def _run_course_platform_sync(*, apply: bool) -> None:
    command = [
        *_python("scripts/sync_course_platform.py"),
        "--source-ref",
        os.environ.get("CMP_SOURCE_REF", "main"),
    ]
    if repository := os.environ.get("CMP_SOURCE_REPOSITORY"):
        command.extend(("--source-repository", repository))
    if checkout := os.environ.get("CMP_SOURCE_CHECKOUT"):
        command.extend(("--source-checkout", checkout))
    command.append("--apply" if apply else "--dry-run")
    _run(tuple(command))


def _run_task(task: str, *, profile: str | None = None) -> int:
    if task in QUALITY_TASKS:
        _run_quality_task(task)
        return 0
    if task == "quality":
        _verification_quality()
        return 0
    if task == "setup":
        _run(("uv", "sync", "--locked"))
        (PROJECT_ROOT / ".tmp/screenshots").mkdir(parents=True, exist_ok=True)
        _run(_python("scripts/install_git_hooks.py"))
        _run(("uv", "run", "playwright", "install", "chromium"))
        return 0
    if task == "install-git-hooks":
        _run(_python("scripts/install_git_hooks.py"))
        return 0
    if task == "lock-check":
        _run(("uv", "lock", "--check"))
        return 0
    if task == "core-source-check":
        _run(_python("scripts/check_community_base_source.py"))
        return 0
    if task in {"core-link", "core-unlink"}:
        _run(_python("scripts/community_base_link.py", task.removeprefix("core-")))
        return 0
    if task == "check-openapi":
        _run(
            _python("manage.py", "generate_admin_openapi", "--check"),
            environment=_test_environment(),
        )
        return 0
    if task == "check-management-parity":
        _run(
            _python("manage.py", "check_management_parity"),
            environment=_test_environment(),
        )
        return 0
    if task == "test-all":
        _run_task("lock-check")
        for quality_task in (
            "database-portability-check",
            "lint",
            "format-check",
            "typecheck",
            "migrations-check",
            "django-check",
            "deployment-check",
        ):
            _run_task(quality_task)
        for test_task in ("test-factories", "test-migrations", "test", "test-playwright"):
            _run_task(test_task, profile="full" if test_task == "test-playwright" else None)
        return 0
    if task in {
        "test-core",
        "test",
        "test-django-full",
        "test-owner-behaviour",
        "test-content",
        "test-course-platform-sync",
        "test-ci",
        "test-ci-focused",
        "test-factories",
        "test-migrations",
        "test-playwright-core",
        "test-playwright-smoke",
        "test-playwright",
        "test-playwright-quarantined",
        "test-accessibility",
        "test-browser",
        "test-remote-readonly",
        "test-remote-mutation",
        "test-live-email",
        "test-live-provider",
    }:
        return _run_test_task(task, profile=profile)
    if task == "course-platform-source-checkout":
        _run(_python("scripts/prepare_course_platform_source.py"))
        return 0
    if task == "course-platform-sync-dry-run":
        _run_course_platform_sync(apply=False)
        return 0
    if task == "course-platform-sync":
        _run_course_platform_sync(apply=True)
        return 0
    if task == "verification-plan":
        _verification_plan()
        return 0
    if task == "verification-run":
        return _verification_run()
    if task == "verification-quality":
        _verification_quality()
        return 0
    if task == "verification-container":
        _run_verification_container()
        return 0
    if task == "verification-full":
        _verification_full()
        return 0
    if task == "verification-evidence-check":
        _verification_evidence_check()
        return 0
    if task == "verification-report-check":
        _verification_report_check()
        return 0
    if task == "worker":
        _run(_python("manage.py", "run_job_worker"))
        return 0
    raise ValueError(f"unknown task: {task}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", choices=sorted((*TASKS, "quality")))
    parser.add_argument("--profile", choices=("smoke", "core", "full"))
    args = parser.parse_args(argv)
    try:
        return _run_task(args.task, profile=args.profile)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        if isinstance(error, subprocess.CalledProcessError):
            return error.returncode or 1
        print(f"ci command failed: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
