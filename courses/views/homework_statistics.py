from collections.abc import Sequence
from dataclasses import dataclass, replace

from django.contrib import messages
from django.http import HttpRequest
from django.shortcuts import redirect, render
from django.urls import reverse

from core.page_cache import PAGE_DEPENDENCIES_ATTR, PAGE_TTL_CAP_ATTR
from core.seo import PRODUCTION_CANONICAL_HOST
from courses.assignment_statistics import homework_statistics_preview
from courses.homework_question_stats import QuestionStat, homework_question_stats
from courses.models.cohort import Cohort
from courses.models.homework import Homework, HomeworkStatistics, Question, Submission
from courses.versioned_cache import HOMEWORK_STATS_PAGE_CACHE
from courses.views.homework_context import _savepoint_scope, homework_detail_objects
from courses.views.url_utils import canonical_cohort_url_kwargs


@dataclass(frozen=True)
class HomeworkStatsPageData:
    stats: HomeworkStatistics
    question_stats: list[QuestionStat]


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
    return homework_stats_page_entry(homework)[0]


def homework_stats_page_entry(
    homework: Homework, questions: Sequence[Question] | None = None
) -> tuple[HomeworkStatsPageData, dict]:
    """The page's statistics, read without a single write (intake 5dc7f3e2).

    A homework with no statistics row yet, or an empty 0-submission row written
    before submissions arrived, shows the row computed in memory from its
    submissions; the worker stores it (``courses.homework_statistics_jobs``),
    and that write bumps this homework's version.  A populated stored row
    (``total_submissions > 0``) is shown as-is, even when submissions arrived
    after the backfill stored it: the header totals and the question breakdown
    stay consistent with each other, and the worker refreshes the row (and the
    version) within minutes.  Recomputing on every page miss instead cost a
    full aggregate scan per miss and threw it away.  The first view used to
    create the row on the primary inside the GET.

    Returns the data and the page-cache dependency read before it was built:
    the homework's own version (``courses.versioned_cache``), so a write
    to another homework leaves this page stored (intake 8885c3d4).
    """

    def compute() -> HomeworkStatsPageData:
        # A populated row (total_submissions > 0) is a self-consistent snapshot:
        # its header totals were computed from the same submissions its answer
        # groups break down.  Submissions arriving after the backfill must not
        # trigger a full recompute on every page miss -- the aggregates over
        # thousands of submissions (and their Python quantiles) are discarded
        # work the worker repeats within minutes when it stores the fresh row
        # anyway.  Only a missing row or an empty 0-submission row written
        # before submissions arrived falls back to in-memory computation so the
        # header never contradicts the live breakdown.
        stats = HomeworkStatistics.objects.filter(homework=homework).first()
        if stats is None or (
            stats.total_submissions == 0
            and Submission.objects.filter(homework=homework).exists()
        ):
            stats = homework_statistics_preview(homework)
            groups = None
        else:
            groups = stats.answer_groups
        page_data = HomeworkStatsPageData(
            stats=stats,
            question_stats=homework_question_stats(homework, questions=questions, groups=groups),
        )
        if any(stat.answer_key_unavailable for stat in page_data.question_stats):
            raise _DegradedStatistics(page_data)
        return page_data

    key = (homework.pk, _savepoint_scope())
    try:
        return HOMEWORK_STATS_PAGE_CACHE.get_or_compute_for(homework.pk, key, compute)
    except _DegradedStatistics as degraded:
        return degraded.page_data, {}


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
    questions: Sequence[Question],
):
    page_data, dependency = homework_stats_page_entry(homework, questions)
    if not request.user.is_authenticated:
        # The anonymous render joins the page cache (intake 5dc7f3e2): it is
        # the same for every visitor (no answer key) and is served only while
        # this homework's statistics are current: the dependency was read
        # before the statistics, so a rescoring during the render leaves it
        # stale.  A degraded render (no answer key) has none and is not stored.
        if dependency:
            setattr(request, PAGE_DEPENDENCIES_ATTR, dependency)
        else:
            setattr(request, PAGE_TTL_CAP_ATTR, 0)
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
    request._resolved_cohort = course  # type: ignore[attr-defined]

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
        detail_objects.questions,
    )
    return response
