from django.urls import reverse

from courses.models import Cohort, Enrollment
from courses.models.wrapped import UserWrappedStatistics, WrappedStatistics
from courses.views.url_utils import canonical_cohort_url_kwargs

# The label a Wrapped page falls back to when no pseudonym is available.  It
# must stay free of anything that identifies the account.
WRAPPED_FALLBACK_DISPLAY_NAME = "Member"


def _wrapped_course_records(records: list[dict]) -> list[dict]:
    """Add canonical leaderboard URLs to current and legacy Wrapped records."""

    normalized = [dict(record) for record in records]
    legacy_slugs = {
        str(record["slug"])
        for record in normalized
        if record.get("slug")
        and (
            not record.get("course_slug")
            or not (record.get("cohort_year") or record.get("cohort_identifier"))
        )
    }
    cohorts = {
        cohort.slug: cohort
        for cohort in Cohort.objects.filter(slug__in=legacy_slugs).select_related("course")
    }

    for record in normalized:
        course_slug = record.get("course_slug")
        cohort_identifier = record.get("cohort_year") or record.get("cohort_identifier")
        if not course_slug or not cohort_identifier:
            cohort = cohorts.get(str(record.get("slug", "")))
            if cohort is not None:
                route_kwargs = canonical_cohort_url_kwargs(cohort)
                course_slug = route_kwargs["course_slug"]
                cohort_identifier = route_kwargs["cohort_identifier"]
                record.update(route_kwargs)

        if course_slug and cohort_identifier:
            record["course_url"] = reverse(
                "cohort",
                kwargs={
                    "course_slug": course_slug,
                    "cohort_identifier": cohort_identifier,
                },
            )
        elif record.get("slug"):
            # Historical Wrapped rows may only retain the family/cohort slug.
            # Link them to the family page without inventing a missing edition.
            record["course_url"] = reverse(
                "course_family",
                kwargs={"course_slug": record["slug"]},
            )
        else:
            record["course_url"] = ""

        enrollment_id = record.get("enrollment_id")
        if enrollment_id is None:
            continue
        if course_slug and cohort_identifier:
            record["leaderboard_url"] = reverse(
                "cohort_leaderboard_score_breakdown",
                kwargs={
                    "course_slug": course_slug,
                    "cohort_identifier": cohort_identifier,
                    "enrollment_id": enrollment_id,
                },
            )
        elif record.get("slug"):
            # A score breakdown needs a cohort identifier.  Do not emit a
            # broken link for historical rows whose cohort is unavailable.
            record["leaderboard_url"] = ""
        else:
            record["leaderboard_url"] = ""

    return normalized


def wrapped_page_display_name(user, stored_name: str = "") -> str:
    """The name a Wrapped page is allowed to show for `user`.

    A member's email address is visible to admins in Studio and nowhere else,
    and this value reaches the heading, the breadcrumb, `<title>`, `og:title`
    and `twitter:title`.  Only a generated enrollment pseudonym qualifies, so a
    stored name is rejected when it is the account's own username or email — as
    it was for every account whose username is its address — or when it merely
    looks like an address.  Rows written before that rule existed are therefore
    cleaned at render time rather than trusted.
    """

    candidate = (stored_name or "").strip()
    if not _is_safe_wrapped_display_name(user, candidate):
        candidate = ""
    if not candidate:
        enrollment = (
            Enrollment.objects.filter(student=user).exclude(display_name="").order_by("-id").first()
        )
        if enrollment is not None:
            enrollment_name = enrollment.display_name.strip()
            if _is_safe_wrapped_display_name(user, enrollment_name):
                candidate = enrollment_name
    return candidate or WRAPPED_FALLBACK_DISPLAY_NAME


def _is_safe_wrapped_display_name(user, candidate: str) -> bool:
    if not candidate:
        return False
    if "@" in candidate:
        return False
    identifiers = {
        (user.get_username() or "").strip().casefold(),
        (user.email or "").strip().casefold(),
    }
    identifiers.discard("")
    return candidate.casefold() not in identifiers


def visible_wrapped_statistics(year: int) -> WrappedStatistics | None:
    try:
        return WrappedStatistics.objects.get(year=year, is_visible=True)
    except WrappedStatistics.DoesNotExist:
        return None


def platform_stats_context(wrapped_stats: WrappedStatistics) -> dict:
    course_stats = _wrapped_course_records(wrapped_stats.course_stats[:4])
    if not wrapped_stats.course_stats:
        course_stats = []

    return {
        "total_participants": wrapped_stats.total_participants,
        "total_enrollments": wrapped_stats.total_enrollments,
        "total_course_registrations": wrapped_stats.total_course_registrations,
        "course_stats": course_stats,
        "total_hours": wrapped_stats.total_hours,
        "total_certificates": wrapped_stats.total_certificates,
        "total_points": wrapped_stats.total_points,
        "total_event_registrations": wrapped_stats.total_event_registrations,
        "total_event_attendances": wrapped_stats.total_event_attendances,
    }


def wrapped_hours_label(total_hours: float):
    if total_hours > 0:
        return total_hours
    return "N/A"


def user_stats_context(user_wrapped: UserWrappedStatistics) -> dict:
    total_hours = wrapped_hours_label(user_wrapped.total_hours)
    return {
        "total_points": user_wrapped.total_points,
        "courses_enrolled": _wrapped_course_records(user_wrapped.courses),
        "total_hours": total_hours,
        "certificates_earned": user_wrapped.certificates_earned,
    }


def current_user_wrapped_context(request, wrapped_stats) -> dict:
    context = {
        "user_stats": None,
        "user_rank": None,
    }

    if not request.user.is_authenticated:
        return context

    try:
        user_wrapped = UserWrappedStatistics.objects.get(wrapped=wrapped_stats, user=request.user)
    except UserWrappedStatistics.DoesNotExist:
        return context

    context["user_stats"] = user_stats_context(user_wrapped)
    context["user_rank"] = user_wrapped.rank
    return context


def wrapped_page_context(request, year: int, wrapped_stats) -> dict:
    platform_stats = platform_stats_context(wrapped_stats)
    context = {
        "year": year,
        "platform_stats": platform_stats,
        "leaderboard": wrapped_stats.leaderboard,
        "no_data": False,
    }
    current_user_context = current_user_wrapped_context(
        request,
        wrapped_stats,
    )
    context.update(current_user_context)
    return context


def get_user_wrapped_statistics(year: int, user):
    wrapped_stats = visible_wrapped_statistics(year)
    if wrapped_stats is None:
        return None

    try:
        return UserWrappedStatistics.objects.get(wrapped=wrapped_stats, user=user)
    except UserWrappedStatistics.DoesNotExist:
        return None


def shareable_user_stats_context(
    user_wrapped: UserWrappedStatistics,
    *,
    public: bool = False,
) -> dict:
    total_hours = wrapped_hours_label(user_wrapped.total_hours)
    if public:
        # A public recap may show the course title and score, but its links
        # must not identify the member's private enrollment records.
        courses = [
            {"title": course.get("title", ""), "score": course.get("score", 0)}
            for course in user_wrapped.courses
        ]
    else:
        courses = _wrapped_course_records(user_wrapped.courses)
    return {
        "total_points": user_wrapped.total_points,
        "courses": courses,
        "total_hours": total_hours,
        "homework_count": user_wrapped.homework_count,
        "project_count": user_wrapped.project_count,
        "peer_reviews_given": user_wrapped.peer_reviews_given,
        "learning_in_public_count": user_wrapped.learning_in_public_count,
        "faq_contributions_count": user_wrapped.faq_contributions_count,
        "certificates_earned": user_wrapped.certificates_earned,
        "events_registered": user_wrapped.events_registered,
        "events_attended": user_wrapped.events_attended,
        "has_activity": True,
    }


def wrapped_twitter_text(year: int, user_wrapped) -> str:
    """Post text for the member's public share URL."""

    text = f"Check out my @DataTalksClub Wrapped {year}"
    if user_wrapped.total_hours and user_wrapped.total_hours > 0:
        text += f" - {user_wrapped.total_hours:g} hours of learning"
    return f"{text}!"


def shareable_user_wrapped_context(
    year: int,
    user,
    user_wrapped,
    *,
    public: bool = False,
) -> dict:
    user_stats = shareable_user_stats_context(user_wrapped, public=public)
    # The viewed member is deliberately absent from the context.  Handing the
    # template a user object is how the address reached the page: `user` is
    # supplied by the auth context processor and the shared shell renders it,
    # so a viewed member placed under that key — or reachable from any other
    # key — becomes the identity the whole site shell shows.
    return {
        "year": year,
        "display_name": wrapped_page_display_name(user, user_wrapped.display_name),
        "user_stats": user_stats,
        "user_rank": user_wrapped.rank,
        "twitter_text": wrapped_twitter_text(year, user_wrapped),
        "no_activity": False,
    }
