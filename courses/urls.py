import re

from django.urls import path

from core.page_routes import page_routes
from courses.views.homework_solution import homework_solution

from .views import (
    course,
    course_calendar,
    course_enrollment,
    course_leaderboard,
    course_list,
    dashboard,
    homework,
    homework_statistics,
    homework_submissions,
    module,
    module_homework,
    project,
    project_criteria,
    project_eval,
    project_eval_actions,
    project_eval_submit,
    project_results,
    project_statistics,
    project_submissions,
    referrals,
    registration,
    registration_claim,
    registration_confirmation,
    self_paced,
    shared_course,
    site_project_gallery,
    unit,
    wrapped,
)

urlpatterns = [
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/homework/<slug:homework_slug>/solution",
        homework_solution,
        name="cohort_homework_solution",
    ),
    path("", course_list.course_list, name="course_list"),
    # A cohort's URL is one flat, cohorts-segment-free shape:
    # ``<family>/<cohort_identifier>/...`` (issue #320). The old
    # ``cohorts/``-prefixed shape is retired outright, with no redirect.
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/calendar.ics",
        course_calendar.course_calendar_view,
        name="cohort_calendar",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/homework/<slug:homework_slug>",
        homework.homework_view,
        name="cohort_homework",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/leaderboard",
        course_leaderboard.leaderboard_view,
        name="cohort_leaderboard",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/invite",
        referrals.referral_page_view,
        name="cohort_referrals",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/invite/leaderboard",
        referrals.referral_leaderboard_view,
        name="cohort_referral_leaderboard",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/invite/rewards/<int:reward_id>/download",
        referrals.referral_reward_download_view,
        name="cohort_referral_reward_download",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/dashboard",
        dashboard.dashboard_view,
        name="cohort_dashboard",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/enrollment",
        course_enrollment.enrollment_view,
        name="cohort_enrollment",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/modules/<slug:module_slug>",
        module.module_view,
        name="cohort_module",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/modules/<slug:module_slug>/<slug:unit_slug>",
        unit.unit_view,
        name="cohort_unit",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/modules/<slug:module_slug>/<slug:unit_slug>/read",
        module.update_unit_read_state,
        name="cohort_unit_read_state",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/homework/<slug:homework_slug>/stats",
        homework_statistics.homework_statistics,
        name="cohort_homework_statistics",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/homework/<slug:homework_slug>/submissions",
        homework_submissions.homework_submissions,
        name="cohort_homework_submissions",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/homework/<slug:homework_slug>/<str:homework_step>",
        homework.homework_view,
        name="cohort_homework_step",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/leaderboard/<int:enrollment_id>/",
        course_leaderboard.leaderboard_score_breakdown_view,
        name="cohort_leaderboard_score_breakdown",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/leaderboard/<int:enrollment_id>/profile-visibility",
        course_leaderboard.toggle_leaderboard_public_profile_view,
        name="cohort_leaderboard_toggle_public_profile",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/leaderboard/<int:enrollment_id>/report",
        course_leaderboard.leaderboard_complaint_view,
        name="cohort_leaderboard_complaint",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/enrollment/toggle",
        course_enrollment.update_enrollment_toggle,
        name="cohort_update_enrollment_toggle",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/project-guide",
        project_criteria.project_guide,
        name="cohort_project_guide",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/project-criteria",
        project_criteria.project_guide,
        {"criteria_only": True},
        name="cohort_project_section_criteria",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/project/<slug:project_slug>",
        project.project_view,
        name="cohort_project",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/project/<slug:project_slug>/list",
        site_project_gallery.project_gallery_view,
        name="cohort_project_list",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/project/<slug:project_slug>/eval",
        project_eval.projects_eval_view,
        name="cohort_projects_eval",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/project/<slug:project_slug>/criteria",
        project_criteria.project_criteria,
        name="cohort_project_criteria",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/project/<slug:project_slug>/results",
        project_results.project_results,
        name="cohort_project_results",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/project/<slug:project_slug>/stats",
        project_statistics.project_statistics,
        name="cohort_project_statistics",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/project/<slug:project_slug>/submissions",
        project_submissions.project_submissions,
        name="cohort_project_submissions",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/project/<slug:project_slug>/eval/<int:review_id>",
        project_eval_submit.projects_eval_submit,
        name="cohort_projects_eval_submit",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/project/<slug:project_slug>/eval/add/<int:submission_id>",
        project_eval_actions.projects_eval_add,
        name="cohort_projects_eval_add",
    ),
    path(
        "<slug:course_slug>/<slug:cohort_identifier>/project/<slug:project_slug>/eval/delete/<int:review_id>",
        project_eval_actions.projects_eval_delete,
        name="cohort_projects_eval_delete",
    ),
    path(
        "<slug:course_slug>/<slug:module_slug>",
        shared_course.shared_module_view,
        name="shared_module",
    ),
    # The cohort-free module homework page: the homework as course content.
    # Its literal ``homework`` segment ranks it ahead of the generic lesson
    # shape, so a lesson can never be routed at this path.
    path(
        "<slug:course_slug>/<slug:module_slug>/homework",
        module_homework.module_homework_view,
        name="shared_module_homework",
    ),
    path(
        "<slug:course_slug>/<slug:module_slug>/homework/<str:homework_step>",
        module_homework.module_homework_view,
        name="shared_module_homework_step",
    ),
    path(
        "<slug:course_slug>/<slug:module_slug>/<slug:lesson_slug>",
        shared_course.shared_lesson_view,
        name="shared_lesson",
    ),
    path(
        "register/confirm/<str:token>/",
        registration_confirmation.registration_confirm_view,
        name="registration_confirm",
    ),
    path(
        "register/resend-confirmation/",
        registration_confirmation.registration_confirmation_resend_view,
        name="registration_confirmation_resend",
    ),
    path(
        "register/fix-email/",
        registration_confirmation.registration_confirmation_fix_email_view,
        name="registration_confirmation_fix_email",
    ),
    path(
        "register/claim/",
        registration_claim.registration_claim_view,
        name="registration_claim",
    ),
    path(
        "register/claim/<str:token>/",
        registration_claim.registration_claim_confirm_view,
        name="registration_claim_confirm",
    ),
    path(
        "register/finish/<str:token>/",
        registration.registration_pending_confirm_view,
        name="registration_pending_confirm",
    ),
    path(
        "self-paced/stay/<str:token>/",
        self_paced.self_paced_stay_view,
        name="self_paced_stay",
    ),
    path(
        "self-paced/registration/<int:registration_id>/",
        self_paced.self_paced_rollover_view,
        name="self_paced_rollover",
    ),
    path(
        "self-paced/continue/<int:cohort_id>/",
        self_paced.continue_self_paced_view,
        name="continue_self_paced",
    ),
    path(
        "register/csrf/",
        registration.registration_csrf_token_view,
        name="registration_csrf_token",
    ),
    path(
        "register/<slug:campaign_slug>/providers/",
        registration.registration_providers_fragment_view,
        name="registration_providers_fragment",
    ),
    path(
        "register/<slug:campaign_slug>/",
        registration.registration_campaign_view,
        name="registration_campaign",
    ),
    *page_routes("wrapped/<int:year>", wrapped.wrapped_view, name="wrapped"),
    *page_routes(
        "wrapped/<int:year>/<int:student_id>", wrapped.user_wrapped_view, name="user_wrapped"
    ),
    path(
        "wrapped/<int:year>/share/create/",
        wrapped.wrapped_share_create_view,
        name="wrapped_share_create",
    ),
    path(
        "wrapped/<int:year>/share/revoke/",
        wrapped.wrapped_share_revoke_view,
        name="wrapped_share_revoke",
    ),
    path(
        "wrapped/<int:year>/share/<slug:channel>/",
        wrapped.wrapped_share_click_view,
        name="wrapped_share_click",
    ),
    *page_routes(
        "wrapped/<int:year>/s/<str:token>", wrapped.shared_wrapped_view, name="wrapped_shared"
    ),
    path(
        "wrapped/<int:year>/s/<str:token>/card.png",
        wrapped.shared_wrapped_card_view,
        name="wrapped_shared_card",
    ),
    # The bare two-segment shape is ambiguous on its face -- its second
    # segment could name either a cohort or a shared-curriculum module -- so
    # this one route owns both: ``course.course_view`` tries a cohort first
    # (via ``shared_course.dispatch_two_segment_path``) and renders the
    # shared module page when it isn't one. A ``SharedModule`` can never be
    # created with a slug that collides with a ``Cohort`` identifier in the
    # same family (and vice versa), so the lookup order never actually has
    # to break a tie -- see the model-level guards on both.
    path(
        "<slug:course_slug>/<slug:cohort_identifier>",
        course.course_view,
        name="cohort",
    ),
    path(
        "<slug:course_slug>",
        course.course_family_view,
        name="course_family",
    ),
    # Legacy edition-slug patterns remain only so existing copied fixtures and
    # management callbacks can be exercised while all generated public links
    # use the canonical ``<family>/<cohort_identifier>`` shape above.
    path(
        "<slug:course_slug>/calendar.ics",
        course_calendar.course_calendar_view,
        name="course_calendar",
    ),
    path(
        "<slug:course_slug>/",
        course.course_view,
        name="course",
    ),
    # There is one project gallery, /courses/projects, filtered by query
    # (owner, 2026-12-09). A course's old gallery path, its older
    # "projects/all" spelling and a cohort's edition-slug path 301 there.
    path(
        "<slug:course_slug>/projects/all",
        site_project_gallery.family_projects_redirect,
        name="family_projects_all",
    ),
    path(
        "<slug:course_slug>/projects",
        site_project_gallery.family_projects_redirect,
        name="family_projects",
    ),
    path(
        "<slug:course_slug>/leaderboard",
        course_leaderboard.leaderboard_view,
        name="leaderboard",
    ),
    path(
        "<slug:course_slug>/leaderboard/<int:enrollment_id>/",
        course_leaderboard.leaderboard_score_breakdown_view,
        name="leaderboard_score_breakdown",
    ),
    path(
        "<slug:course_slug>/leaderboard/<int:enrollment_id>/profile-visibility",
        course_leaderboard.toggle_leaderboard_public_profile_view,
        name="leaderboard_toggle_public_profile",
    ),
    path(
        "<slug:course_slug>/leaderboard/<int:enrollment_id>/report",
        course_leaderboard.leaderboard_complaint_view,
        name="leaderboard_complaint",
    ),
    path(
        "<slug:course_slug>/enrollment/toggle",
        course_enrollment.update_enrollment_toggle,
        name="update_enrollment_toggle",
    ),
    path(
        "<slug:course_slug>/enrollment",
        course_enrollment.enrollment_view,
        name="enrollment",
    ),
    path(
        "<slug:course_slug>/dashboard",
        dashboard.dashboard_view,
        name="dashboard",
    ),
    # project
    path(
        "<slug:course_slug>/project/<slug:project_slug>",
        project.project_view,
        name="project",
    ),
    path(
        "<slug:course_slug>/project/<slug:project_slug>/list",
        site_project_gallery.project_gallery_view,
        name="project_list",
    ),
    path(
        "<slug:course_slug>/project/<slug:project_slug>/eval",
        project_eval.projects_eval_view,
        name="projects_eval",
    ),
    path(
        "<slug:course_slug>/project/<slug:project_slug>/results",
        project_results.project_results,
        name="project_results",
    ),
    path(
        "<slug:course_slug>/project/<slug:project_slug>/stats",
        project_statistics.project_statistics,
        name="project_statistics",
    ),
    path(
        "<slug:course_slug>/project/<slug:project_slug>/submissions",
        project_submissions.project_submissions,
        name="project_submissions",
    ),
    path(
        "<slug:course_slug>/project/<slug:project_slug>/eval/<int:review_id>",
        project_eval_submit.projects_eval_submit,
        name="projects_eval_submit",
    ),
    path(
        "<slug:course_slug>/project/<slug:project_slug>/eval/add/<int:submission_id>",
        project_eval_actions.projects_eval_add,
        name="projects_eval_add",
    ),
    path(
        "<slug:course_slug>/project/<slug:project_slug>/eval/delete/<int:review_id>",
        project_eval_actions.projects_eval_delete,
        name="projects_eval_delete",
    ),
    # homework
    path(
        "<slug:course_slug>/homework/<slug:homework_slug>",
        homework.homework_view,
        name="homework",
    ),
    path(
        "<slug:course_slug>/homework/<slug:homework_slug>/stats",
        homework_statistics.homework_statistics,
        name="homework_statistics",
    ),
    path(
        "<slug:course_slug>/homework/<slug:homework_slug>/submissions",
        homework_submissions.homework_submissions,
        name="homework_submissions",
    ),
    path(
        "<slug:course_slug>/homework/<slug:homework_slug>/<str:homework_step>",
        homework.homework_view,
        name="homework_step",
    ),
]

# Route resolution order:
# 0. the retired ``cohorts/`` prefix, matched only to 301-redirect it away;
# 1. a cohort route with a literal operation segment (``modules/``,
#    ``homework/``, ``enrollment``, ...), which must win over any generic
#    slug shape -- homework stats/submissions routes win over child step keys;
# 2. the generic two-segment ``cohort`` route: the one entry point for a
#    bare two-segment course path, dispatching to the shared-curriculum
#    module view when the second segment isn't a cohort of this family;
# 3. generic shared module/lesson shapes, registered so ``reverse`` emits
#    the canonical cohort-free paths (real inbound traffic never reaches
#    these directly -- group 2 already dispatches to them);
# 4. the one-segment family route, plus every literal-segment legacy
#    edition-slug shim below it.


def _has_literal_segment(pattern: str) -> bool:
    """Whether the route carries a literal (non-converter) path part."""

    stripped = re.sub(r"<[^>]+>", "", pattern)
    return any(part for part in stripped.split("/") if part)


def _route_group(pattern: str) -> int:
    if pattern.startswith("wrapped/"):
        return 0
    if "/cohorts/" in pattern:
        return 0
    literal = _has_literal_segment(pattern)
    if pattern in {
        "<slug:course_slug>/<slug:cohort_identifier>",
        "<slug:course_slug>/<slug:module_slug>/homework/<str:homework_step>",
    }:
        return 3
    if "<slug:cohort_" in pattern:
        return 2 if literal else 4
    if pattern.startswith("<slug:course_slug>/"):
        return 1 if literal else 4
    return 5


urlpatterns.sort(key=lambda pattern: _route_group(str(pattern.pattern)))
