from dataclasses import dataclass, replace

from django.contrib import messages
from django.http import HttpRequest
from django.shortcuts import redirect, render
from django.urls import reverse

from core.seo import PRODUCTION_CANONICAL_HOST
from core.ttl_cache import SharedTTLCache
from courses.assignment_statistics import calculate_homework_statistics
from courses.homework_question_stats import QuestionStat, homework_question_stats
from courses.models.cohort import Cohort
from courses.models.homework import Homework, HomeworkStatistics, Submission
from courses.views.homework_context import _savepoint_scope, homework_detail_objects
from courses.views.url_utils import canonical_cohort_url_kwargs


@dataclass(frozen=True)
class HomeworkStatsPageData:
    stats: HomeworkStatistics
    question_stats: list[QuestionStat]


#: A scored homework's statistics only change when it is rescored, and the
#: aggregate behind them reads every Answer row of the homework (seconds of
#: CPU on a large cohort), so one worker computes it for all of them.  Rescoring
#: saves the homework and its HomeworkStatistics row, and either write replaces
#: the generation at once; the TTL only bounds writes that send no signal.
_HOMEWORK_STATS_PAGE_CACHE: SharedTTLCache[tuple[int, tuple[str, ...]], HomeworkStatsPageData] = (
    SharedTTLCache(
        "courses.homework_stats_page",
        ttl_seconds=3600.0,
        invalidated_by_labels=frozenset(
            {"courses.homework", "courses.homeworkstatistics", "courses.question"}
        ),
    )
)


class _StatisticsRowMissing(Exception):
    pass


class _DegradedStatistics(Exception):
    """Carries a page built without a question's answer key, which is never stored.

    The key comes back with configuration, not with a database write, so a
    stored entry would hide it for the whole TTL; and every such view must
    still log (``report_unavailable_answer``).
    """

    def __init__(self, page_data: HomeworkStatsPageData) -> None:
        super().__init__()
        self.page_data = page_data


def homework_stats_page_data(homework: Homework) -> HomeworkStatsPageData:
    def compute() -> HomeworkStatsPageData:
        stats = HomeworkStatistics.objects.filter(homework=homework).first()
        if stats is None:
            # Creating the row replaces the cache generation, so an entry
            # computed around the write would be stale the moment it lands.
            raise _StatisticsRowMissing
        if stats.total_submissions != Submission.objects.filter(homework=homework).count():
            # A row written before the submissions arrived said "0
            # submissions" over a question breakdown counting 969: rewrite it
            # from the submissions the breakdown reads, then compute.
            raise _StatisticsRowMissing
        page_data = HomeworkStatsPageData(
            stats=stats,
            question_stats=homework_question_stats(homework),
        )
        if any(stat.answer_key_unavailable for stat in page_data.question_stats):
            raise _DegradedStatistics(page_data)
        return page_data

    key = (homework.pk, _savepoint_scope())
    try:
        try:
            return _HOMEWORK_STATS_PAGE_CACHE.get_or_compute(key, compute)
        except _StatisticsRowMissing:
            # Scoring stores the row, so only a homework scored before
            # statistics existed (or whose row predates its submissions)
            # lands here, once: write the row, then compute.
            stats = calculate_homework_statistics(homework, force=False)
            try:
                return _HOMEWORK_STATS_PAGE_CACHE.get_or_compute(key, compute)
            except _StatisticsRowMissing:
                # Submissions still arriving between the write and the read:
                # show the row just written, uncached, rather than fail.
                return HomeworkStatsPageData(
                    stats=stats,
                    question_stats=homework_question_stats(homework),
                )
    except _DegradedStatistics as degraded:
        return degraded.page_data


def unscored_homework_statistics_response(
    request: HttpRequest,
    course: Cohort,
    homework: Homework,
):
    messages.error(
        request,
        "This homework is not scored yet, so there are no available statistics.",
        extra_tags="homework",
    )
    response = redirect(
        "cohort_homework",
        **canonical_cohort_url_kwargs(course),
        homework_slug=homework.slug,
    )
    return response


def _without_answer_key(stat: QuestionStat) -> QuestionStat:
    """A question's statistics for a signed-out visitor: correct answers are login-only.

    The option shares stay; no option is marked correct, and the free-form
    answer table (whose most common value is usually the expected answer)
    is left out.
    """

    options = (
        [replace(option, is_correct=False) for option in stat.choice_options]
        if stat.choice_options
        else stat.choice_options
    )
    return replace(stat, choice_options=options, free_form_values=None)


def scored_homework_statistics_response(
    request: HttpRequest,
    course: Cohort,
    homework: Homework,
):
    page_data = homework_stats_page_data(homework)
    question_stats = page_data.question_stats
    if not request.user.is_authenticated:
        question_stats = [_without_answer_key(stat) for stat in question_stats]
    context = {
        "course": course,
        "course_family": course.course,
        "homework": homework,
        "stats": page_data.stats,
        "question_stats": question_stats,
        # Self-canonical on the cohort path; the page stays ``noindex`` (its template).
        "canonical_url": f"https://{PRODUCTION_CANONICAL_HOST}"
        + reverse(
            "cohort_homework_statistics",
            kwargs={**canonical_cohort_url_kwargs(course), "homework_slug": homework.slug},
        ),
    }

    response = render(request, "homework/stats.html", context)
    return response


def homework_statistics(
    request: HttpRequest,
    course_slug: str,
    homework_slug: str,
    cohort_identifier: str | int | None = None,
):
    # The cohort and homework rows come from the homework page's shared cache.
    detail_objects = homework_detail_objects(course_slug, homework_slug, cohort_identifier)
    course = detail_objects.course
    homework = detail_objects.homework

    if not homework.is_scored():
        response = unscored_homework_statistics_response(
            request,
            course,
            homework,
        )
        return response

    response = scored_homework_statistics_response(
        request,
        course,
        homework,
    )
    return response
