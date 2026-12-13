import logging
from dataclasses import dataclass

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db.models import OuterRef, Subquery

from courses.leaderboard_ranking import competition_ranks, rank_among
from courses.models.cohort import Enrollment, resolve_leaderboard_display_name
from courses.models.learner_profile import LearnerProfile
from courses.models.project import Project, ProjectState, ProjectSubmission

logger = logging.getLogger(__name__)

LEADERBOARD_PAGE_SIZE = 100

# The number of distinct star colors the leaderboard cycles through before a
# project's position repeats a color. Kept small and real (the same palette
# `.step-number`/`.step-number-2`/`.step-number-3` and `.wrapped-rank-1/2/3`
# already use elsewhere for "same shape, different meaning") rather than
# growing an unbounded, decreasingly distinguishable set of colors.
PROJECT_STAR_COLOR_COUNT = 4

# How long a built leaderboard stays cached.  Freshness does not come from
# this TTL: every write that changes what the leaderboard draws invalidates
# the entry explicitly (``courses.leaderboard.update_leaderboard`` after
# scoring, the leaderboard visibility toggle and the enrollment form, and
# homework/project saves via ``courses.leaderboard``'s signals), and a
# learner missing from the cached list rebuilds it on their own visit.  The
# TTL is only the backstop for a missed invalidation; at one hour most
# cohorts' first visit of the hour paid a full rebuild.
LEADERBOARD_CACHE_TTL_SECONDS = 24 * 60 * 60


@dataclass(frozen=True)
class CurrentLeaderboardStudent:
    enrollment: Enrollment | None
    enrollment_id: int | None


def leaderboard_context(course, user, page_number):
    current_student = current_student_leaderboard_enrollment(course, user)
    enrollments_data = get_leaderboard_data(
        course,
        current_student,
    )

    paginator = Paginator(enrollments_data, LEADERBOARD_PAGE_SIZE)
    page_obj = paginator.get_page(page_number)
    enrollments_page = page_obj.object_list
    page_range = paginator.get_elided_page_range(page_obj.number)

    # One pass over the rows for what were three full scans (started flag
    # and the viewer's row index for their page number and position):
    # thousands of rows on a Zoomcamp made the per-request Python triple.
    leaderboard_started = False
    current_student_index = None
    want_index = current_student.enrollment_id is not None
    for index, row in enumerate(enrollments_data):
        if not leaderboard_started and row["position_on_leaderboard"] is not None:
            leaderboard_started = True
        if (
            want_index
            and current_student_index is None
            and row["id"] == current_student.enrollment_id
        ):
            current_student_index = index
        if leaderboard_started and (not want_index or current_student_index is not None):
            break

    if current_student_index is not None:
        current_student_page_number = (current_student_index // LEADERBOARD_PAGE_SIZE) + 1
        current_student_pos = enrollments_data[current_student_index]["position_on_leaderboard"]
    else:
        current_student_page_number = current_student_page_number_for_leaderboard(
            enrollments_data,
            current_student,
        )
        current_student_pos = current_student_position(
            enrollments_data,
            current_student,
        )

    return {
        "leaderboard_started": leaderboard_started,
        "current_student_position": current_student_pos,
        "enrollments": enrollments_page,
        "page_obj": page_obj,
        "page_range": page_range,
        "total_enrollments": paginator.count,
        "course": course,
        "course_family": course.course,
        "current_student_enrollment": current_student.enrollment,
        "current_student_enrollment_id": current_student.enrollment_id,
        "current_student_page_number": current_student_page_number,
    }


def invalidate_leaderboard_cache(course_id: int) -> None:
    cache.delete(f"leaderboard:{course_id}")
    version_key = f"leaderboard_cache_version:{course_id}"
    current_version = cache.get(version_key, 1)
    next_version = current_version + 1
    cache.set(version_key, next_version, None)
    drop_leaderboard_pages(course_id)


LEADERBOARD_VIEW_PATH = "courses.views.course_leaderboard.leaderboard_view"


def drop_leaderboard_pages(course_id: int) -> None:
    """Drop the cohort's anonymous leaderboard pages once the write commits.

    Scores, positions and leaderboard visibility live in learner rows that
    never bump the page-cache generation, so the anonymous page cache would
    keep serving the previous ranking without this.
    """

    from django.conf import settings
    from django.db import transaction

    if not getattr(settings, "ANONYMOUS_PAGE_CACHE_ENABLED", False):
        return

    def _drop() -> None:
        from django.urls import reverse

        from core.page_cache import drop_stored_pages
        from courses.models.cohort import Cohort

        cohort = Cohort.objects.select_related("course").filter(pk=course_id).first()
        if cohort is None:
            return
        paths = [reverse("leaderboard", kwargs={"course_slug": cohort.slug})]
        if cohort.course_id is not None:
            paths.append(
                reverse(
                    "cohort_leaderboard",
                    kwargs={
                        "course_slug": cohort.course.slug,
                        "cohort_identifier": cohort.identifier,
                    },
                )
            )
        drop_stored_pages(LEADERBOARD_VIEW_PATH, paths)

    transaction.on_commit(_drop)


def current_student_leaderboard_enrollment(course, user):
    if user.is_authenticated:
        try:
            enrollment = Enrollment.objects.select_related(
                "student", "student__learner_profile"
            ).get(
                student=user,
                course=course,
            )
            return CurrentLeaderboardStudent(
                enrollment=enrollment,
                enrollment_id=enrollment.id,
            )
        except Enrollment.DoesNotExist:
            pass

    return CurrentLeaderboardStudent(enrollment=None, enrollment_id=None)


def passed_project_rows(course):
    """Every passed, scored project submission of this cohort's leaderboard.

    One narrow row per submission -- (enrollment id, project id, title,
    slug) -- in the order the leaderboard draws a learner's stars (project
    id).  Only passed submissions of completed projects that were not a
    volunteer-only review are read: those are the only ones the leaderboard
    shows, so the rest never leave the database.
    """
    submissions = ProjectSubmission.objects.filter(
        enrollment__course=course,
        enrollment__display_on_leaderboard=True,
        project__state=ProjectState.COMPLETED.value,
        volunteer_review_only=False,
        passed=True,
    )
    submissions = submissions.order_by("project_id", "id")
    return submissions.values_list(
        "enrollment_id",
        "project_id",
        "project__title",
        "project__slug",
    )


def project_positions(course):
    """Map each of this cohort's project ids to its 1-based cohort position.

    Position is the project's order in the cohort — the same
    submission-deadline-then-id order
    `courses.views.course_projects.get_projects_for_course` uses to list a
    cohort's projects (CMP 1fb16f5) — not anything derived from one
    learner's own submission order. That keeps "project 2" naming the same
    project for every learner on this leaderboard, and keeps a project's
    position stable even if a learner skipped an earlier project or a later
    project has not completed review yet.
    """
    ordered_project_ids = (
        Project.objects.filter(course=course)
        .order_by("submission_due_date", "id")
        .values_list("id", flat=True)
    )
    positions = {}
    for position, project_id in enumerate(ordered_project_ids, 1):
        positions[project_id] = position
    return positions


def project_star_class(position):
    """Return the CSS modifier class for a project's star color.

    Returns "" for the palette's first (default) color, so the markup only
    ever adds a modifier class for colors 2 and up — the same convention
    `.step-number`/`.step-number-2`/`.step-number-3` uses. A cohort with more
    projects than colors cycles back through the palette rather than growing
    it, since a handful of real, distinguishable colors is the point.
    """
    color_number = ((position - 1) % PROJECT_STAR_COLOR_COUNT) + 1
    if color_number == 1:
        return ""
    return f"leaderboard-passed-{color_number}"


def passed_projects_by_enrollment(course, project_positions_by_id):
    passed_by_enrollment = {}
    for enrollment_id, project_id, title, slug in passed_project_rows(course):
        position = project_positions_by_id.get(project_id)
        star_class = project_star_class(position) if position else ""
        passed_project = {
            "title": title,
            "slug": slug,
            "position": position,
            "star_class": star_class,
        }
        passed_by_enrollment.setdefault(enrollment_id, []).append(passed_project)
    return passed_by_enrollment


def leaderboard_enrollment_rows(course):
    """The cohort's visible learners in leaderboard order, with profile names.

    Highest score first, ties by id.  Only the columns the leaderboard draws
    are read: a cohort has thousands of learners, and loading whole
    ``Enrollment`` rows (and the joined account rows nothing here reads)
    made every cache miss cost a second or more on the production link.
    A correlated subquery reads ``LearnerProfile.certificate_name`` directly
    by ``student_id`` without joining ``accounts_user``.
    """
    profile_name_subquery = Subquery(
        LearnerProfile.objects.filter(user_id=OuterRef("student_id")).values("certificate_name")[:1]
    )
    enrollments = (
        Enrollment.objects.filter(
            course=course,
            display_on_leaderboard=True,
        )
        .annotate(profile_name=profile_name_subquery)
        .order_by("-total_score", "id")
    )
    return enrollments.values_list(
        "id",
        "display_name",
        "total_score",
        "display_public_profile",
        "student_id",
        "profile_name",
    )


def _fallback_user_full_names(user_ids: set[int]) -> dict[int, str]:
    if not user_ids:
        return {}
    user_model = get_user_model()
    names: dict[int, str] = {}
    for user_id, first_name, last_name in user_model.objects.filter(id__in=user_ids).values_list(
        "id", "first_name", "last_name"
    ):
        full_name = f"{first_name or ''} {last_name or ''}".strip()
        if full_name:
            names[user_id] = full_name
    return names


def _breakdown_url_base(course) -> str:
    """The per-row breakdown path prefix, reversed once per build, not per row.

    The template used to reverse ``cohort_leaderboard_score_breakdown`` for
    every one of the hundred rows it draws (a hundred resolver passes per
    render).  The rows only differ by their trailing enrollment id, so one
    reverse for id ``0`` plus string concatenation draws them all.  Empty
    when the cohort has no family (tests, legacy rows): the template then
    falls back to its ``{% url %}`` tag.
    """

    try:
        family = getattr(course, "course", None)
        if family is None or not getattr(family, "slug", None):
            return ""
        identifier = getattr(course, "identifier", None)
        if not identifier:
            return ""
        from django.urls import reverse

        sample = reverse(
            "cohort_leaderboard_score_breakdown",
            kwargs={
                "course_slug": family.slug,
                "cohort_identifier": identifier,
                "enrollment_id": 0,
            },
        )
        if sample.endswith("0/"):
            return sample[: -len("0/")]
        return sample.rsplit("0", 1)[0]
    except Exception:
        return ""


def build_leaderboard_data(course, cache_key):
    """The rows the leaderboard draws, each with the position it shows.

    Positions are numbered here, over exactly the rows the page lists, with
    the shared competition rule (``courses.leaderboard_ranking``): a hidden
    record or a learner who enrolled after the last scoring run can never
    leave a gap or a blank in the numbering, and before anyone has a score
    every position is ``None`` and the page shows its empty state instead.
    """
    logger.info(f"Cache miss for leaderboard of course {course.slug}")
    project_positions_by_id = project_positions(course)
    passed_by_enrollment = passed_projects_by_enrollment(
        course,
        project_positions_by_id,
    )
    url_base = _breakdown_url_base(course)
    rows = list(leaderboard_enrollment_rows(course))
    fallback_user_ids = {
        student_id
        for _, _, _, display_public_profile, student_id, profile_name in rows
        if display_public_profile and not (profile_name or "").strip()
    }
    fallback_names = _fallback_user_full_names(fallback_user_ids)
    ranks = competition_ranks([total_score for _, _, total_score, _, _, _ in rows])
    enrollments_data = []
    for (
        enrollment_id,
        enrollment_display_name,
        total_score,
        display_public_profile,
        student_id,
        profile_name,
    ), position in zip(rows, ranks, strict=True):
        display_name = resolve_leaderboard_display_name(
            display_public_profile=display_public_profile,
            enrollment_display_name=enrollment_display_name,
            profile_name=profile_name,
            user_full_name=fallback_names.get(student_id),
        )
        enrollment_data = {
            "id": enrollment_id,
            "display_name": display_name,
            "total_score": total_score,
            "position_on_leaderboard": position,
            "passed_projects": passed_by_enrollment.get(enrollment_id, []),
            "breakdown_url": f"{url_base}{enrollment_id}/" if url_base else "",
        }
        enrollments_data.append(enrollment_data)
    cache.set(cache_key, enrollments_data, LEADERBOARD_CACHE_TTL_SECONDS)
    return enrollments_data


def current_student_position(
    enrollments_data,
    current_student: CurrentLeaderboardStudent,
):
    """The position the "Your record" panel shows, on the page's own numbering.

    A visible learner reads their row's position; a hidden one the position
    their score would take among the visible rows.
    """
    if current_student.enrollment is None:
        return None
    for row in enrollments_data:
        if row["id"] == current_student.enrollment_id:
            return row["position_on_leaderboard"]
    scores = [row["total_score"] for row in enrollments_data]
    return rank_among(current_student.enrollment.total_score, scores)


def leaderboard_cache_missing_current_student(
    enrollments_data,
    current_student: CurrentLeaderboardStudent,
):
    if current_student.enrollment_id is None:
        return False
    if not current_student.enrollment.display_on_leaderboard:
        return False

    for enrollment in enrollments_data:
        if enrollment["id"] == current_student.enrollment_id:
            return False

    return True


def get_leaderboard_data(
    course,
    current_student: CurrentLeaderboardStudent,
):
    cache_key = f"leaderboard:{course.id}"
    enrollments_data = cache.get(cache_key)

    if enrollments_data is None:
        return build_leaderboard_data(course, cache_key)

    logger.info(f"Cache hit for leaderboard of course {course.slug}")
    if leaderboard_cache_missing_current_student(
        enrollments_data,
        current_student,
    ):
        return build_leaderboard_data(course, cache_key)
    if not leaderboard_rows_ranked(enrollments_data):
        # An entry stored before positions were numbered over the visible
        # rows (or in another order) carries the old numbering for up to its
        # whole TTL; rebuild it rather than draw gaps.
        return build_leaderboard_data(course, cache_key)

    return enrollments_data


def leaderboard_rows_ranked(enrollments_data) -> bool:
    """Whether cached rows carry the positions the shared rule gives them."""

    if not isinstance(enrollments_data, list):
        return False
    try:
        scores = [row["total_score"] for row in enrollments_data]
        positions = [row["position_on_leaderboard"] for row in enrollments_data]
    except (KeyError, TypeError):
        return False
    # Rows built before precomputed breakdown URLs carry no link; rebuild
    # once rather than drawing empty links for up to the whole TTL.
    try:
        if any(not row.get("breakdown_url") for row in enrollments_data):
            # An empty catalogue (no rows) has nothing to link; still ranked.
            if enrollments_data:
                return False
    except (AttributeError, TypeError):
        return False
    # Linear order check: the build sorts highest score first, ties by id
    # (the query's ORDER BY).  A full ``sorted()`` here cost O(n log n) on
    # every cache hit for thousands of rows; one pass checks the same.
    previous = None
    for score in scores:
        current = -(score or 0)
        if previous is not None and current < previous:
            return False
        previous = current
    return positions == competition_ranks(scores)


def current_student_page_number_for_leaderboard(
    enrollments_data,
    current_student: CurrentLeaderboardStudent,
):
    if (
        current_student.enrollment_id is None
        or not current_student.enrollment.display_on_leaderboard
    ):
        return None

    for index, enrollment in enumerate(enrollments_data):
        if enrollment["id"] == current_student.enrollment_id:
            return (index // LEADERBOARD_PAGE_SIZE) + 1

    return None
