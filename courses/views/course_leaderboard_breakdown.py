from django.core.cache import cache
from django.db.models import Case, IntegerField, Value, When

from courses.models.homework import (
    HomeworkState,
    Submission,
)
from courses.models.project import ProjectSubmission

BREAKDOWN_CACHE_TTL = 3600


def _course_version_key(course_id: int) -> str:
    return f"leaderboard_cache_version:{course_id}"


def _enrollment_version_key(enrollment_id: int) -> str:
    return f"leaderboard_breakdown_version:{enrollment_id}"


def _profile_version_key(user_id: int) -> str:
    return f"leaderboard_profile_version:{user_id}"


def _bump_version(key: str) -> None:
    cache.set(key, cache.get(key, 1) + 1, None)


def invalidate_enrollment_breakdown_cache(enrollment_id: int | None) -> None:
    if enrollment_id:
        _bump_version(_enrollment_version_key(enrollment_id))


def invalidate_learner_profile_breakdown_cache(user_id: int | None) -> None:
    if user_id:
        _bump_version(_profile_version_key(user_id))


def _serialize_homework_submission(submission: Submission) -> dict:
    return {
        "homework": {
            "title": submission.homework.title,
            "is_scored": submission.homework.is_scored(),
        },
        "total_score": submission.total_score,
        "questions_score": submission.questions_score,
        "faq_score": submission.faq_score,
        "learning_in_public_score": submission.learning_in_public_score,
        "homework_link": submission.homework_link,
        "faq_contribution_url": submission.faq_contribution_url,
        "learning_in_public_links": list(submission.learning_in_public_links or []),
    }


def _serialize_project_submission(submission: ProjectSubmission) -> dict:
    return {
        "project": {
            "title": submission.project.title,
            "state": submission.project.state,
        },
        "passed": submission.passed,
        "total_score": submission.total_score,
        "project_score": submission.project_score,
        "peer_review_score": submission.peer_review_score,
        "project_learning_in_public_score": submission.project_learning_in_public_score,
        "peer_review_learning_in_public_score": submission.peer_review_learning_in_public_score,
        "project_faq_score": submission.project_faq_score,
        "github_link": submission.github_link,
        "faq_contribution_url": submission.faq_contribution_url,
        "learning_in_public_links": list(submission.learning_in_public_links or []),
    }


def _serialize_public_profile(profile) -> dict | None:
    if profile is None:
        return None
    return {
        "about_me": profile.about_me,
        "github_url": profile.github_url,
        "linkedin_url": profile.linkedin_url,
        "personal_website_url": profile.personal_website_url,
    }


def _breakdown_cache_key(enrollment) -> str:
    keys = [
        _course_version_key(enrollment.course_id),
        _enrollment_version_key(enrollment.id),
    ]
    if enrollment.display_public_profile:
        keys.append(_profile_version_key(enrollment.student_id))
    versions = cache.get_many(keys)
    course_ver = versions.get(keys[0], 1)
    enrollment_ver = versions.get(keys[1], 1)
    profile_ver = (
        versions.get(keys[2], 1) if enrollment.display_public_profile else 0
    )
    return (
        f"leaderboard_breakdown:c{enrollment.course_id}:cv{course_ver}"
        f":e{enrollment.id}:ev{enrollment_ver}:p{int(enrollment.display_public_profile)}:pv{profile_ver}"
    )


def breakdown_page_dependencies(enrollment) -> dict:
    """The version keys an anonymous breakdown page is rendered under.

    ``core.page_cache`` stores them with the page and serves a hit only while
    each still holds the same value, so the page drops with the leaderboard
    (cohort version), the learner's record (enrollment version) and their
    public profile (profile version), exactly like the breakdown data cache.
    Read before the data so a concurrent bump can only make the page stale
    on arrival, never keep it.
    """

    keys = [
        _course_version_key(enrollment.course_id),
        _enrollment_version_key(enrollment.id),
        _profile_version_key(enrollment.student_id),
    ]
    versions = cache.get_many(keys)
    return {key: versions.get(key) for key in keys}


def _cached_enrollment_breakdown(enrollment) -> dict:
    cache_key = _breakdown_cache_key(enrollment)
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    # The four public-profile fields the template renders moved onto the
    # learner's LearnerProfile row (plan D3.1), so the opted-in record handed
    # to the template is that row, not the user.
    from courses.models.learner_profile import learner_profile_for

    public_profile = None
    if enrollment.display_public_profile:
        public_profile = _serialize_public_profile(
            learner_profile_for(enrollment.student)
        )
    submissions = [
        _serialize_homework_submission(sub)
        for sub in leaderboard_homework_submissions(enrollment)
    ]
    project_submissions = [
        _serialize_project_submission(sub)
        for sub in ProjectSubmission.objects.filter(
            enrollment=enrollment,
            volunteer_review_only=False,
        )
        .select_related("project")
        .order_by("project__id")
    ]
    payload = {
        "public_profile": public_profile,
        "submissions": submissions,
        "project_submissions": project_submissions,
    }
    cache.set(cache_key, payload, BREAKDOWN_CACHE_TTL)
    return payload


def leaderboard_score_breakdown_context(enrollment, user):
    is_own_record = (
        user.is_authenticated and user.id == enrollment.student_id
    )
    # The prompt is about the opt-in, not about whether the row exists yet.
    show_public_profile_settings_link = (
        is_own_record and not enrollment.display_public_profile
    )
    breakdown = _cached_enrollment_breakdown(enrollment)

    return {
        "enrollment": enrollment,
        "public_profile": breakdown["public_profile"],
        "show_public_profile_settings_link": show_public_profile_settings_link,
        "submissions": breakdown["submissions"],
        "project_submissions": breakdown["project_submissions"],
    }


def leaderboard_homework_submissions(enrollment):
    submissions = Submission.objects.filter(
        enrollment=enrollment
    ).select_related("homework")
    state_order = leaderboard_homework_state_order()
    return submissions.order_by(state_order, "homework__id")

def leaderboard_homework_state_order():
    scored_homework = Value(0)
    open_homework = Value(1)
    closed_homework = Value(2)
    other_homework = Value(3)
    scored_state = When(
        homework__state=HomeworkState.SCORED.value,
        then=scored_homework,
    )
    open_state = When(
        homework__state=HomeworkState.OPEN.value,
        then=open_homework,
    )
    closed_state = When(
        homework__state=HomeworkState.CLOSED.value,
        then=closed_homework,
    )
    output_field = IntegerField()
    return Case(
        scored_state,
        open_state,
        closed_state,
        default=other_homework,
        output_field=output_field,
    )
