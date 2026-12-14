import logging
from bisect import bisect_left
from time import time

from django.core.cache import cache
from django.db.models import Sum

from courses.leaderboard_ranking import competition_ranks, rank_among
from courses.models.cohort import Enrollment
from courses.models.homework import Submission
from courses.models.project import (
    ProjectSubmission,
)

logger = logging.getLogger(__name__)


def _scores_by_enrollment(submissions):
    total_score_annotation = Sum("total_score")
    aggregated_scores = submissions.values("enrollment").annotate(
        total_score=total_score_annotation
    )
    scores_by_enrollment = {}
    for score in aggregated_scores:
        enrollment_id = score["enrollment"]
        scores_by_enrollment[enrollment_id] = score["total_score"]
    return scores_by_enrollment


def _enrollment_leaderboard_sort_key(enrollment):
    total_score = enrollment.total_score or 0
    return -total_score, enrollment.id


def _rank_enrollments(enrollments):
    """Rank the cohort's public leaderboard, then place hidden records on it.

    Positions are counted among the records the public leaderboard shows,
    so a hidden record never leaves a gap in the visible numbering; a
    hidden learner still gets the position their score would take there,
    for their own "Your record" panel.
    """
    enrollments = sorted(
        enrollments,
        key=_enrollment_leaderboard_sort_key,
    )
    visible = [e for e in enrollments if e.display_on_leaderboard]
    visible_scores = [e.total_score for e in visible]
    for enrollment, rank in zip(visible, competition_ranks(visible_scores), strict=True):
        enrollment.position_on_leaderboard = rank
    hidden = [e for e in enrollments if not e.display_on_leaderboard]
    if hidden:
        # Ascending negated scores: the count of visible scores strictly
        # above a hidden one is one bisect, not a scan per hidden record.
        negated_scores = [-(score or 0) for score in visible_scores]
        started = rank_among(0, visible_scores) is not None
        for enrollment in hidden:
            enrollment.position_on_leaderboard = (
                bisect_left(negated_scores, -(enrollment.total_score or 0)) + 1 if started else None
            )
    return enrollments


def _update_enrollment_totals(course):
    homework_submissions = Submission.objects.filter(homework__course=course)
    homework_scores = _scores_by_enrollment(homework_submissions)
    project_submissions = ProjectSubmission.objects.filter(
        project__course=course,
        volunteer_review_only=False,
    )
    project_scores = _scores_by_enrollment(project_submissions)
    enrollment_queryset = Enrollment.objects.filter(course=course)
    enrollments = list(enrollment_queryset)

    for enrollment in enrollments:
        enrollment.total_score = homework_scores.get(enrollment.id, 0) + project_scores.get(
            enrollment.id, 0
        )

    enrollments = _rank_enrollments(enrollments)

    Enrollment.objects.bulk_update(
        enrollments,
        ["total_score", "position_on_leaderboard"],
    )
    # A ``bulk_update`` sends no signal: the leaderboard just rescored these
    # learners, so their next render rebuilds instead of serving old totals.
    from courses.services.learner_state import bump_learner_state

    bump_learner_state(user_ids=[enrollment.student_id for enrollment in enrollments])


def _invalidate_leaderboard_caches(course):
    cache.delete(f"leaderboard:{course.id}")
    cache.delete(f"leaderboard_data:{course.id}")
    cache.delete(f"leaderboard_yaml:{course.id}")
    version_key = f"leaderboard_cache_version:{course.id}"
    cache.set(version_key, cache.get(version_key, 1) + 1, None)
    from courses.views.course_leaderboard_data import drop_leaderboard_pages

    drop_leaderboard_pages(course.id)
    logger.info(f"Invalidated cache for leaderboard of course {course.id}")


def update_leaderboard(course):
    started_at = time()
    logger.info(f"Updating leaderboard for course {course.id}")
    _update_enrollment_totals(course)
    _invalidate_leaderboard_caches(course)
    duration = time() - started_at
    logger.info(f"Updated leaderboard in {duration:.2f} seconds")


def _register_breakdown_cache_signals() -> None:
    from django.db.models.signals import post_delete, post_save

    from courses.models.homework import Homework
    from courses.models.learner_profile import LearnerProfile
    from courses.models.project import Project
    from courses.views.course_leaderboard_breakdown import (
        invalidate_enrollment_breakdown_cache,
        invalidate_learner_profile_breakdown_cache,
    )
    from courses.views.course_leaderboard_data import invalidate_leaderboard_cache

    def _on_submission_change(sender, instance, **kwargs):
        invalidate_enrollment_breakdown_cache(instance.enrollment_id)

    def _on_enrollment_change(sender, instance, **kwargs):
        invalidate_enrollment_breakdown_cache(instance.pk)

    def _on_course_item_change(sender, instance, **kwargs):
        if instance.course_id:
            invalidate_leaderboard_cache(instance.course_id)

    def _on_profile_change(sender, instance, created=False, update_fields=None, **kwargs):
        from courses.services.member_home_cache import is_request_created_user
        from courses.versioned_cache import PROJECT_LIST_ROWS_CACHE

        if is_request_created_user(instance.user_id):
            # An account this request just created has no enrollments and no
            # cached breakdown: skip the version bump and its follow-up reads.
            return
        invalidate_learner_profile_breakdown_cache(instance.user_id)
        if not instance.user_id:
            return
        if created and not (instance.certificate_name or "").strip():
            return
        if update_fields is not None and "certificate_name" not in update_fields:
            return
        from core.db_router import post_write_standby_reads

        # The welcome POST wrote the profile/user row, never enrollments: the
        # public-course lookup rides the local standby instead of a primary
        # round trip (intake 00087aae).  Pinned/lagging requests stay primary.
        with post_write_standby_reads():
            public_course_ids = list(
                Enrollment.objects.filter(
                    student_id=instance.user_id,
                    display_public_profile=True,
                )
                .values_list("course_id", flat=True)
                .distinct()
            )
        for course_id in public_course_ids:
            invalidate_leaderboard_cache(course_id)
        if public_course_ids:
            with post_write_standby_reads():
                project_ids = list(
                    ProjectSubmission.objects.filter(
                        enrollment__student_id=instance.user_id,
                        enrollment__display_public_profile=True,
                    )
                    .values_list("project_id", flat=True)
                    .distinct()
                )
            for project_id in project_ids:
                PROJECT_LIST_ROWS_CACHE.bump_on_write(project_id)

    for model, handler, uid_prefix in (
        (Submission, _on_submission_change, "leaderboard_breakdown_sub"),
        (ProjectSubmission, _on_submission_change, "leaderboard_breakdown_projsub"),
        (Enrollment, _on_enrollment_change, "leaderboard_breakdown_enr"),
        (Homework, _on_course_item_change, "leaderboard_breakdown_hw"),
        (Project, _on_course_item_change, "leaderboard_breakdown_proj"),
        (LearnerProfile, _on_profile_change, "leaderboard_breakdown_prof"),
    ):
        post_save.connect(handler, sender=model, weak=False, dispatch_uid=f"{uid_prefix}_save")
        post_delete.connect(handler, sender=model, weak=False, dispatch_uid=f"{uid_prefix}_delete")


_register_breakdown_cache_signals()
