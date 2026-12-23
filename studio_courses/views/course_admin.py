from django.db.models import Count, Q
from django.shortcuts import render

from courses.models.cohort import (
    Cohort,
    Enrollment,
    LeaderboardComplaint,
    RegistrationCampaign,
)
from courses.models.homework import (
    Homework,
    HomeworkState,
)
from courses.models.project import (
    Project,
    ProjectState,
)
from studio_courses.deadline_extension import (
    EXTENSION_OPTIONS,
    project_extension_plan,
)

from .helpers import (
    allowed_course_ids_for_operator,
    get_authorized_cohort_or_404,
    is_global_course_operator,
    staff_required,
)

#: Columns the ``studio_courses/course_list.html`` template reads. Every
#: other column -- notably the large ``description`` / ``outcome`` /
#: ``promo_summary`` text blobs -- stays in the database. ``course__slug``
#: covers the per-row ``course.course.slug`` student-view link so the
#: family row rides the same JOIN instead of one query per cohort.
COURSE_LIST_COLUMNS = (
    "id",
    "slug",
    "title",
    "identifier",
    "visible",
    "finished",
    "course__slug",
)


@staff_required
def course_list(request):
    """List courses operable by the current Studio user."""
    courses = Cohort.objects.select_related("course").only(*COURSE_LIST_COLUMNS)
    allowed_course_ids = allowed_course_ids_for_operator(request.user)
    if allowed_course_ids is not None:
        courses = courses.filter(course_id__in=allowed_course_ids)
    courses = courses.order_by("finished", "-id")

    context = {
        "courses": courses,
        "is_global_course_operator": is_global_course_operator(request.user),
    }

    response = render(request, "studio_courses/course_list.html", context)
    return response


def course_homeworks_for_admin(course):
    homework_queryset = (
        Homework.objects.filter(course=course)
        .annotate(submissions_count=Count("submission"))
        .order_by("due_date")
    )
    homeworks = list(homework_queryset)
    for homework in homeworks:
        homework.can_open = homework.state == HomeworkState.CLOSED.value
        homework.can_close = (
            homework.state == HomeworkState.OPEN.value and homework.submissions_count == 0
        )
        homework.can_score = homework.state in [
            HomeworkState.OPEN.value,
            HomeworkState.CLOSED.value,
        ]
        homework.can_notify_scores = homework.state == HomeworkState.SCORED.value
        homework.can_extend_deadline = homework.state == HomeworkState.OPEN.value
    return homeworks


def course_projects_for_admin(course):
    project_queryset = (
        Project.objects.filter(course=course)
        .annotate(submissions_count=Count("projectsubmission"))
        .order_by("id")
    )
    projects = list(project_queryset)
    for project in projects:
        project.needs_review_assignment = project.state == ProjectState.COLLECTING_SUBMISSIONS.value
        project.needs_scoring = project.state == ProjectState.PEER_REVIEWING.value
        extension_fields, extension_label = project_extension_plan(project)
        project.can_extend_deadline = extension_fields is not None
        project.extend_deadline_label = extension_label
    return projects


def course_support_metrics(course):
    # One aggregate over the course's enrollments instead of four separate
    # COUNTs plus the duplicate total in the caller: same numbers, 2 queries
    # total with the complaints count below instead of 5.
    aggregate = Enrollment.objects.filter(course=course).aggregate(
        total=Count("id"),
        disabled_lip=Count("id", filter=Q(disable_learning_in_public=True)),
        zero_score=Count("id", filter=Q(total_score=0)),
        hidden_leaderboard=Count("id", filter=Q(display_on_leaderboard=False)),
    )
    open_complaints = LeaderboardComplaint.objects.filter(
        enrollment__course=course,
        resolved=False,
    ).count()
    return {
        "total_enrollments": int(aggregate["total"] or 0),
        "disabled_lip": int(aggregate["disabled_lip"] or 0),
        "zero_score": int(aggregate["zero_score"] or 0),
        "hidden_leaderboard": int(aggregate["hidden_leaderboard"] or 0),
        "open_complaints": open_complaints,
    }


def course_registration_metrics(course):
    # Batch the per-campaign breakdowns into 4 queries total (totals, roles,
    # countries, regions grouped by campaign) instead of 4 per campaign.
    # Output shape matches campaign_metrics.registration_campaign_metrics so
    # the template sees identical rows; that helper stays untouched for the
    # registrations-list route.
    from courses.models.cohort import CourseRegistration

    campaigns = list(
        RegistrationCampaign.objects.filter(current_course=course)
        .select_related("current_course")
        .order_by("title", "slug")
    )
    if not campaigns:
        return {
            "registration_metrics": [],
            "primary_campaign": None,
        }
    campaign_ids = [campaign.pk for campaign in campaigns]
    registrations = CourseRegistration.objects.filter(campaign_id__in=campaign_ids)

    totals = dict(
        registrations.values("campaign_id")
        .annotate(total=Count("id"))
        .values_list("campaign_id", "total")
    )

    def _breakdown(field):
        rows = (
            registrations.values("campaign_id", field)
            .annotate(count=Count("id"))
            .order_by("campaign_id", "-count", field)
        )
        grouped: dict[int, list[dict]] = {}
        for row in rows:
            grouped.setdefault(row["campaign_id"], []).append(
                {field: row[field], "count": row["count"]}
            )
        return grouped

    by_role = _breakdown("role")
    by_country = _breakdown("country")
    by_region = _breakdown("region")

    registration_metrics = []
    primary_campaign = campaigns[0]
    for campaign in campaigns:
        registration_metrics.append(
            {
                "campaign": campaign,
                "total": int(totals.get(campaign.pk, 0)),
                "by_role": by_role.get(campaign.pk, []),
                "by_country": by_country.get(campaign.pk, []),
                "by_region": by_region.get(campaign.pk, []),
            }
        )

    return {
        "registration_metrics": registration_metrics,
        "primary_campaign": primary_campaign,
    }


def _announcement_relay_statuses(announcements):
    """Fetch Relay statuses concurrently with a bounded wait.

    Route-local: the Relay client keeps a 10s per-request timeout, so 10
    sequential announcements cost ~N*RTT on this page (the production tail).
    Fetching with up to 5 workers cuts that to ~max(RTT) while preserving
    order and the skip-on-None contract. A 1.5s overall budget keeps a slow
    Relay from blocking course admin: pending/slow items are dropped, which
    renders the same as an unconfigured Relay (section hidden).
    """
    import concurrent.futures as futures

    items = list(announcements)
    if not items:
        return []
    from course_management.relay_campaigns import get_campaign_status

    external_keys = [f"announcement-{item.pk}" for item in items]
    statuses: list = [None] * len(items)
    executor = futures.ThreadPoolExecutor(
        max_workers=min(5, len(items)),
        thread_name_prefix="studio-course-relay",
    )
    try:
        future_to_index = {
            executor.submit(get_campaign_status, key): index
            for index, key in enumerate(external_keys)
        }
        try:
            for future in futures.as_completed(future_to_index, timeout=1.5):
                index = future_to_index[future]
                try:
                    statuses[index] = future.result()
                except Exception:
                    statuses[index] = None
        except futures.TimeoutError:
            pass
        finally:
            for future in future_to_index:
                future.cancel()
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
    combined = []
    for item, status in zip(items, statuses, strict=True):
        if status is not None:
            combined.append({"announcement": item, **status})
    return combined


def course_admin_context(course):
    from courses.models import Announcement

    context = course_registration_metrics(course)
    homeworks = course_homeworks_for_admin(course)
    projects = course_projects_for_admin(course)
    support_metrics = course_support_metrics(course)
    total_enrollments = support_metrics.pop("total_enrollments")
    announcements = Announcement.objects.filter(
        cohort=course,
        channel="email",
        status__in=("submitted", "sent"),
    ).order_by("-id")[:10]
    announcement_relay_statuses = _announcement_relay_statuses(announcements)
    context.update(
        {
            "course": course,
            "homeworks": homeworks,
            "projects": projects,
            "total_enrollments": total_enrollments,
            "support_metrics": support_metrics,
            "extension_options": EXTENSION_OPTIONS,
            "announcement_relay_statuses": announcement_relay_statuses,
        }
    )
    return context


@staff_required
def course_admin(request, course_slug):
    """Admin panel for a specific course"""
    course = get_authorized_cohort_or_404(request, course_slug)
    context = course_admin_context(course)
    response = render(
        request,
        "studio_courses/course_admin.html",
        context,
    )
    return response
