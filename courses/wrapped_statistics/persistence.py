from datetime import UTC, datetime

from django.db.models import Q, Sum
from django.utils import timezone

from courses.models.cohort import CourseRegistration
from courses.models.wrapped import UserWrappedStatistics

from .activity import (
    group_wrapped_activity_by_student,
    wrapped_peer_review_counts,
)
from .metrics import (
    build_user_wrapped_stat,
    estimated_wrapped_total_hours,
    wrapped_course_stats,
    wrapped_leaderboard,
    wrapped_total_hours,
)
from .types import UserWrappedStatData, UserWrappedStatsBuildData


def count_wrapped_course_registrations(year: int, *, before: datetime) -> int:
    """Count registrations by creation time, including signups for later cohorts."""
    start = datetime(year, 1, 1, tzinfo=UTC)
    end = datetime(year + 1, 1, 1, tzinfo=UTC)
    return CourseRegistration.objects.filter(
        created_at__gte=start, created_at__lt=min(before, end)
    ).count()


def persist_wrapped_platform_statistics(stats, activity):
    stats.total_participants = len(activity.students_with_activity)
    stats.total_enrollments = activity.enrollments.count()
    # Keep the published historical method when rebuilding earlier years.
    total_hours = estimated_wrapped_total_hours if stats.year >= 2026 else wrapped_total_hours
    stats.total_hours = total_hours(
        activity.homework_submissions,
        activity.project_submissions,
    )
    missing_certificate_url = Q(certificate_url__isnull=True)
    empty_certificate_url = Q(certificate_url="")
    no_certificate_url = missing_certificate_url | empty_certificate_url
    stats.total_certificates = activity.enrollments.exclude(no_certificate_url).count()
    total_score_annotation = Sum("total_score")
    score_totals = activity.enrollments.aggregate(total_score=total_score_annotation)
    stats.total_points = score_totals["total_score"] or 0
    stats.course_stats = wrapped_course_stats(
        activity.enrollments,
        activity.courses,
    )

    leaderboard_data = wrapped_leaderboard(activity.enrollments)
    stats.leaderboard = leaderboard_data
    registered_events = 0
    attended_events = 0
    participant_ids = {student.id for student in activity.students_with_activity}
    for user_id, member_events in activity.event_activity.items():
        if user_id not in participant_ids:
            continue
        registered_events += len(member_events.registered)
        attended_events += len(member_events.attended)
    stats.total_event_registrations = registered_events
    stats.total_event_attendances = attended_events
    # The figures cover activity up to this moment, or the whole year once it
    # is over; a page may only call them final when an operator says so.
    now = timezone.now()
    stats.data_through = min(now, activity.year_end)
    if stats.year >= 2026:
        stats.total_course_registrations = count_wrapped_course_registrations(
            stats.year, before=now
        )
    stats.save()
    return leaderboard_data


def build_user_wrapped_stats(data: UserWrappedStatsBuildData):
    user_stats = []
    for student in data.students_with_activity:
        homework_submissions = data.homework_by_student.get(student, [])
        project_submissions = data.project_by_student.get(student, [])
        enrollments = data.enrollment_by_student.get(student, [])
        peer_reviews_count = data.peer_review_counts.get(student.id, 0)
        member_events = data.event_activity.get(student.id)
        stat_data = UserWrappedStatData(
            stats=data.stats,
            student=student,
            homework_submissions=homework_submissions,
            project_submissions=project_submissions,
            enrollments=enrollments,
            peer_reviews_count=peer_reviews_count,
            leaderboard_data=data.leaderboard_data,
            events_registered=len(member_events.registered) if member_events else 0,
            events_attended=len(member_events.attended) if member_events else 0,
        )
        user_stat = build_user_wrapped_stat(stat_data)
        user_stats.append(user_stat)
    return user_stats


def replace_user_wrapped_statistics(stats, user_stats_objects):
    UserWrappedStatistics.objects.filter(wrapped=stats).delete()
    UserWrappedStatistics.objects.bulk_create(user_stats_objects, batch_size=500)


def persist_wrapped_user_statistics(stats, activity, leaderboard_data):
    grouped_activity = group_wrapped_activity_by_student(
        activity.homework_submissions,
        activity.project_submissions,
        activity.enrollments,
    )
    peer_review_counts = wrapped_peer_review_counts(
        activity.students_with_activity,
        activity.year_start,
        activity.year_end,
    )
    build_data = UserWrappedStatsBuildData(
        stats=stats,
        students_with_activity=activity.students_with_activity,
        homework_by_student=grouped_activity.homework_by_student,
        project_by_student=grouped_activity.project_by_student,
        enrollment_by_student=grouped_activity.enrollment_by_student,
        peer_review_counts=peer_review_counts,
        leaderboard_data=leaderboard_data,
        event_activity=activity.event_activity,
    )
    user_stats_objects = build_user_wrapped_stats(build_data)
    replace_user_wrapped_statistics(stats, user_stats_objects)
    return user_stats_objects
