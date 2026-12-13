import json
import uuid

from django.core.cache import cache
from django.db.models import Case, F, IntegerField, TextField, Value, When
from django.db.models.functions import Cast, JSONObject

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
    cache.set(key, uuid.uuid4().hex, None)


def invalidate_enrollment_breakdown_cache(enrollment_id: int | None) -> None:
    if enrollment_id:
        _bump_version(_enrollment_version_key(enrollment_id))


def invalidate_learner_profile_breakdown_cache(user_id: int | None) -> None:
    if user_id:
        _bump_version(_profile_version_key(user_id))


def _submission_breakdown(enrollment) -> tuple[list[dict], list[dict]]:
    """Read both sections in one statement, projecting only what the record uses."""
    homeworks = (
        Submission.objects.filter(enrollment=enrollment)
        .order_by()
        .annotate(
            section=Value(0),
            state_order=leaderboard_homework_state_order(),
            assignment_id=F("homework_id"),
            payload=JSONObject(
                homework=JSONObject(title="homework__title", state="homework__state"),
                total_score="total_score",
                questions_score="questions_score",
                faq_score="faq_score",
                learning_in_public_score="learning_in_public_score",
                homework_link="homework_link",
                faq_contribution_url="faq_contribution_url",
                learning_in_public_links=Cast("learning_in_public_links", TextField()),
            ),
        )
        .values_list("section", "state_order", "assignment_id", "payload")
    )
    projects = (
        ProjectSubmission.objects.filter(enrollment=enrollment, volunteer_review_only=False)
        .order_by()
        .annotate(
            section=Value(1),
            state_order=Value(0),
            assignment_id=F("project_id"),
            payload=JSONObject(
                project=JSONObject(title="project__title", state="project__state"),
                passed="passed",
                total_score="total_score",
                project_score="project_score",
                peer_review_score="peer_review_score",
                project_learning_in_public_score="project_learning_in_public_score",
                peer_review_learning_in_public_score="peer_review_learning_in_public_score",
                project_faq_score="project_faq_score",
                github_link="github_link",
                faq_contribution_url="faq_contribution_url",
                learning_in_public_links=Cast("learning_in_public_links", TextField()),
            ),
        )
        .values_list("section", "state_order", "assignment_id", "payload")
    )
    homework_rows, project_rows = [], []
    for section, _, _, payload in homeworks.union(projects, all=True).order_by(
        "section", "state_order", "assignment_id"
    ):
        # A JSONField is native JSON on PostgreSQL and text on SQLite. Decode
        # the same projection on both before applying the existing list default.
        links = payload["learning_in_public_links"]
        payload["learning_in_public_links"] = list(json.loads(links) or []) if links else []
        if section == 0:
            homework = payload["homework"]
            homework["is_scored"] = homework.pop("state") == HomeworkState.SCORED.value
            homework_rows.append(payload)
        else:
            # SQLite represents booleans as integers inside a JSON object.
            payload["passed"] = bool(payload["passed"])
            project_rows.append(payload)
    return homework_rows, project_rows


def _serialize_public_profile(profile) -> dict | None:
    if profile is None:
        return None
    return {
        "about_me": profile.about_me,
        "github_url": profile.github_url,
        "linkedin_url": profile.linkedin_url,
        "personal_website_url": profile.personal_website_url,
        "x_url": profile.x_url,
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
    profile_ver = versions.get(keys[2], 1) if enrollment.display_public_profile else 0
    return (
        f"leaderboard_breakdown:c{enrollment.course_id}:cv{course_ver}"
        f":e{enrollment.id}:ev{enrollment_ver}:p{int(enrollment.display_public_profile)}:pv{profile_ver}"
    )


def _cached_enrollment_breakdown(enrollment, *, use_cache: bool = True) -> dict:
    """The serialized breakdown, through the shared cache when ``use_cache``.

    Anonymous requests pass ``use_cache=False`` (intake 2a615bbd): a harvester
    asks for most records once, so the version reads and the write cost three
    Redis round trips for a value nobody reads again.
    """

    cache_key = _breakdown_cache_key(enrollment) if use_cache else ""
    if cache_key:
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

    # The four public-profile fields the template renders moved onto the
    # learner's LearnerProfile row (plan D3.1), so the opted-in record handed
    # to the template is that row, not the user.
    from courses.models.learner_profile import learner_profile_for

    public_profile = None
    if enrollment.display_public_profile:
        public_profile = _serialize_public_profile(learner_profile_for(enrollment.student))
    submissions, project_submissions = _submission_breakdown(enrollment)
    payload = {
        "public_profile": public_profile,
        "submissions": submissions,
        "project_submissions": project_submissions,
    }
    if cache_key:
        cache.set(cache_key, payload, BREAKDOWN_CACHE_TTL)
    return payload


def leaderboard_score_breakdown_context(enrollment, user):
    is_own_record = user.is_authenticated and user.id == enrollment.student_id
    # The prompt is about the opt-in, not about whether the row exists yet.
    show_public_profile_settings_link = is_own_record and not enrollment.display_public_profile
    breakdown = _cached_enrollment_breakdown(enrollment, use_cache=bool(user.is_authenticated))

    return {
        "enrollment": enrollment,
        "is_own_record": is_own_record,
        "public_profile": breakdown["public_profile"],
        "show_public_profile_settings_link": show_public_profile_settings_link,
        "submissions": breakdown["submissions"],
        "project_submissions": breakdown["project_submissions"],
    }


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
