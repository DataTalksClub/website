import statistics
from functools import partial

from django.conf import settings
from django.db import connections, transaction
from django.db.models import F

from core.ttl_cache import invalidate_ttl_caches_for_model

from .homework_question_stats import answer_groups
from .models.homework import (
    Homework,
    HomeworkState,
    HomeworkStatistics,
    Submission,
)
from .models.project import (
    ProjectState,
    ProjectStatistics,
    ProjectSubmission,
)

HOMEWORK_STAT_FIELDS = [
    "questions_score",
    "learning_in_public_score",
    "total_score",
    "time_spent_lectures",
    "time_spent_homework",
]

PROJECT_STAT_FIELDS = [
    "project_score",
    "project_learning_in_public_score",
    "peer_review_score",
    "peer_review_learning_in_public_score",
    "total_score",
    "time_spent",
]


def _field_values(submissions_data, field):
    values = []
    for submission in submissions_data:
        value = submission[field]
        if value is not None:
            values.append(value)
    return values


def _field_distribution(values):
    if len(values) < 3:
        return {
            "min": None,
            "max": None,
            "avg": None,
            "q1": None,
            "median": None,
            "q3": None,
        }

    quantiles = statistics.quantiles(values, n=4, method="inclusive")
    min_value = min(values)
    max_value = max(values)
    avg_value = statistics.mean(values)
    return {
        "min": min_value,
        "max": max_value,
        "avg": avg_value,
        "q1": quantiles[0],
        "median": quantiles[1],
        "q3": quantiles[2],
    }


def _calculate_field_distributions(submissions_data, fields):
    """Compute min/max/avg/quantiles per field from prefetched submission rows."""
    total_submissions = len(submissions_data)
    stats = {"total_submissions": total_submissions}

    for field in fields:
        field_values = _field_values(submissions_data, field)
        stats[field] = _field_distribution(field_values)

    return stats


def _persist_field_stats(stats, calculated_stats, fields):
    """Copy the computed distribution for each field onto a stats model instance."""
    stats.total_submissions = calculated_stats["total_submissions"]

    for field in fields:
        field_stats = calculated_stats[field]

        setattr(stats, f"min_{field}", field_stats["min"])
        setattr(stats, f"max_{field}", field_stats["max"])
        setattr(stats, f"avg_{field}", field_stats["avg"])
        setattr(stats, f"median_{field}", field_stats["median"])
        setattr(stats, f"q1_{field}", field_stats["q1"])
        setattr(stats, f"q3_{field}", field_stats["q3"])


def calculate_raw_homework_statistics(homework):
    # Single query to get all the fields we need, avoiding the N+1 problem
    submission_rows = Submission.objects.filter(homework=homework).values(*HOMEWORK_STAT_FIELDS)
    submissions_data = list(submission_rows)
    return _calculate_field_distributions(submissions_data, HOMEWORK_STAT_FIELDS)


def _stats_are_stale(stats, submissions):
    """A stored summary that no longer counts the submissions it describes.

    The summary row is computed once and kept; a row written before the
    submissions arrived (a homework scored or imported before its
    submissions were copied in) said "0 submissions" forever while the
    question breakdown, read live from the same submissions, counted
    hundreds. Recomputing whenever the counts disagree keeps the two halves
    of the statistics page reading the same data.
    """
    return stats.total_submissions != submissions.count()


def serialize_homework_statistics_writes(homework_id: int) -> None:
    """Keep scoring, imports and snapshot calculation in the same write order."""
    # A same-value update takes a write lock, even before a stats row exists.
    Homework.objects.filter(pk=homework_id).update(state=F("state"))


@transaction.atomic
def calculate_homework_statistics(homework, force=False):
    if homework.state != HomeworkState.SCORED.value:
        raise ValueError(f"Cannot calculate statistics for unscored homework {homework}")

    serialize_homework_statistics_writes(homework.pk)
    stats, created = HomeworkStatistics.objects.get_or_create(homework=homework)
    submissions = Submission.objects.filter(homework=homework)

    if force or created or stats.answer_groups is None or _stats_are_stale(stats, submissions):
        calculated_stats = calculate_raw_homework_statistics(homework)
        _persist_field_stats(stats, calculated_stats, HOMEWORK_STAT_FIELDS)
        stats.answer_groups = answer_groups(homework)
        stats.save()
        # The save replaced the shared stats-page entry at once, but a page
        # view that read the pre-commit rows meanwhile may have stored them
        # again; replace it once more when the rescoring commits.
        transaction.on_commit(partial(invalidate_ttl_caches_for_model, HomeworkStatistics))

    return stats


def homework_statistics_preview(homework):
    """The row ``calculate_homework_statistics`` would store, computed without a write.

    The stats page shows it while a homework has no row yet (or a row that
    predates its submissions): a page view never writes (intake 5dc7f3e2).
    The worker stores the row (``backfill_homework_statistics``).
    """
    # By id: assigning the related object to an unsaved row asks the router
    # for the write database.
    stats = HomeworkStatistics(homework_id=homework.pk)
    HomeworkStatistics.homework.field.set_cached_value(stats, homework)
    _persist_field_stats(stats, calculate_raw_homework_statistics(homework), HOMEWORK_STAT_FIELDS)
    return stats


#: Most homeworks one backfill run stores rows for.
BACKFILL_LIMIT = 200


def homeworks_needing_statistics():
    """Scored homeworks with missing aggregates or a stale submission count."""
    from django.db.models import Count, F, Q

    return (
        Homework.objects.filter(state=HomeworkState.SCORED.value)
        .annotate(submission_count=Count("submission"))
        .filter(
            Q(statistics__isnull=True)
            | Q(statistics__answer_groups__isnull=True)
            | ~Q(statistics__total_submissions=F("submission_count"))
        )
        .order_by("pk")
    )


def _precheck_db() -> str:
    """Use the local standby for read-only prechecks outside a transaction."""

    if "replica" in settings.DATABASES and not connections["default"].in_atomic_block:
        return "replica"
    return "default"


def backfill_homework_statistics(limit=BACKFILL_LIMIT):
    """Store the missing or stale statistics rows; return how many were written."""
    written = 0
    for homework in list(homeworks_needing_statistics().using(_precheck_db())[:limit]):
        calculate_homework_statistics(homework, force=False)
        written += 1
    return written


def calculate_raw_project_statistics(project):
    # Single query to get all the fields we need, avoiding the N+1 problem
    submission_rows = ProjectSubmission.objects.filter(project=project).values(*PROJECT_STAT_FIELDS)
    submissions_data = list(submission_rows)
    return _calculate_field_distributions(submissions_data, PROJECT_STAT_FIELDS)


def project_statistics_preview(project):
    """The row ``calculate_project_statistics`` would store, computed without a write.

    The anonymous stats page shows it while a project has no row yet (or one
    that miscounts its submissions): its GET never writes (intake 14588913).
    """
    stats = ProjectStatistics(project_id=project.pk)
    ProjectStatistics.project.field.set_cached_value(stats, project)
    _persist_field_stats(stats, calculate_raw_project_statistics(project), PROJECT_STAT_FIELDS)
    return stats


def stored_or_preview_project_statistics(project):
    """The stored row when it counts the project's submissions, else the preview.

    Reads only: no ``get_or_create`` (a primary transaction on every GET).
    """
    stats = ProjectStatistics.objects.filter(project=project).first()
    if stats is None or _stats_are_stale(stats, ProjectSubmission.objects.filter(project=project)):
        return project_statistics_preview(project)
    return stats


def calculate_project_statistics(project, force=False):
    if project.state != ProjectState.COMPLETED.value:
        raise ValueError(f"Cannot calculate statistics for uncompleted project {project}")

    stats, created = ProjectStatistics.objects.get_or_create(project=project)
    submissions = ProjectSubmission.objects.filter(project=project)

    if force or created or _stats_are_stale(stats, submissions):
        calculated_stats = calculate_raw_project_statistics(project)
        _persist_field_stats(stats, calculated_stats, PROJECT_STAT_FIELDS)
        stats.save()

    return stats
