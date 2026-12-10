from dataclasses import dataclass, replace

from django.contrib import messages
from django.http import HttpRequest
from django.shortcuts import redirect, render
from django.urls import reverse

from core.page_cache import PAGE_DEPENDENCIES_ATTR, PAGE_TTL_CAP_ATTR
from core.seo import PRODUCTION_CANONICAL_HOST
from core.ttl_cache import SharedTTLCache
from courses.assignment_statistics import homework_statistics_preview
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
    """The page's statistics, read without a single write (intake 5dc7f3e2).

    A homework with no statistics row yet, or one written before its
    submissions arrived ("0 submissions" over a breakdown counting 969),
    shows the row computed in memory from its submissions; the worker stores
    it (``courses.homework_statistics_jobs``), and that write replaces this
    cache's generation.  The first view used to create the row on the
    primary inside the GET.
    """

    def compute() -> HomeworkStatsPageData:
        stats = HomeworkStatistics.objects.filter(homework=homework).first()
        if (
            stats is None
            or stats.total_submissions != Submission.objects.filter(homework=homework).count()
        ):
            stats = homework_statistics_preview(homework)
        page_data = HomeworkStatsPageData(
            stats=stats,
            question_stats=homework_question_stats(homework),
        )
        if any(stat.answer_key_unavailable for stat in page_data.question_stats):
            raise _DegradedStatistics(page_data)
        return page_data

    key = (homework.pk, _savepoint_scope())
    try:
        return _HOMEWORK_STATS_PAGE_CACHE.get_or_compute(key, compute)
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
    if not request.user.is_authenticated:
        # The anonymous render joins the page cache (intake 5dc7f3e2): it is
        # the same for every visitor (no answer key) and is served only while
        # the statistics it was rendered from are current.  Read before the
        # statistics, so a rescoring during the render leaves it stale.
        try:
            setattr(
                request,
                PAGE_DEPENDENCIES_ATTR,
                _HOMEWORK_STATS_PAGE_CACHE.generation_dependency(),
            )
        except Exception:  # Unknown freshness: store nothing.
            setattr(request, PAGE_TTL_CAP_ATTR, 0)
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
