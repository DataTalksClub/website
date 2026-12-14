"""One shared read of a learner's own rows (intake 4f405218).

A signed-in render of the course (family) page, a cohort page, a lesson page
or a homework page used to read the learner's own rows in 5-7 separate
statements (enrollments, registrations, invite code, Slack flag, homework and
project submissions, read lessons).  This module serves them all from one
value in the default cache (Redis in production), built once per learner and
keyed by version stamps, so a warm render costs no per-learner statement.

The value holds plain snapshots (small dataclasses), never model instances:
a snapshot has no ``save`` or ``delete``, so a missed mutation site fails
loudly instead of writing stale rows.  See
``_docs/architecture/learner-state-value.md`` for the full design note: every
row held, every writer that must bump a stamp, and how each is covered.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from django.core.cache import caches
from django.db import transaction
from django.db.models import Q

logger = logging.getLogger(__name__)

#: Bump when the shape of the value changes.
LEARNER_STATE_VERSION = 2
#: Seconds a built value is served; the backstop for writes that send no
#: signal and get no explicit bump.  Every covered write bumps the reader's
#: stamps at once (and again on commit), so the TTL is only a safety net --
#: ten minutes keeps the value warm while a learner reads a lesson, course
#: landing or project brief between clicks.
LEARNER_STATE_TTL_SECONDS = 600
#: Stamp keys outlive any entry; a lost stamp only costs one miss.
_LEARNER_STAMP_TIMEOUT = 7 * 24 * 3600
_KEY_PREFIX = "learner-state"
_NOEMAIL = "noemail"


# -- snapshots -----------------------------------------------------------------


@dataclass(slots=True)
class EnrollmentSnapshot:
    """One enrollment, with the cohort fields the pages read off it."""

    id: int
    course_id: int
    family_id: Any | None
    delivery_mode: str
    visible: bool
    year: int | None
    identifier: str
    start_date: Any
    end_date: Any
    finished: bool
    total_score: int
    certificate_url: str | None
    disable_learning_in_public: bool
    course_slug: str = ""
    family_slug: str = ""

    @property
    def pk(self) -> int:
        return self.id

    @property
    def course(self) -> Any:
        """The cohort namespace, shaped like the ``enrollment.course`` rows readers use."""

        from types import SimpleNamespace

        return SimpleNamespace(
            pk=self.course_id,
            slug=self.course_slug,
            identifier=self.identifier,
            visible=self.visible,
            delivery_mode=self.delivery_mode,
            finished=self.finished,
            start_date=self.start_date,
            end_date=self.end_date,
            year=self.year,
            course_id=self.family_id,
            course=SimpleNamespace(slug=self.family_slug),
        )


@dataclass(slots=True)
class RegistrationSnapshot:
    """One registration, with the campaign/cohort fields the pages read off it."""

    id: int
    user_id: int | None
    campaign_id: int
    course_id: int | None
    course_slug: str
    course_title: str
    course_identifier: str
    course_requires_approval: bool
    family_slug: str
    campaign_slug: str
    campaign_title: str
    campaign_current_course_id: int | None
    campaign_requires_approval: bool
    status: str
    email_confirmed: bool
    email: str
    email_normalized: str
    accepted_newsletter: bool
    referred_by_id: int | None
    created_at: Any
    rollover: bool = False

    @property
    def pk(self) -> int:
        return self.id

    @property
    def confirmation_management_token(self) -> str:
        from courses.registration_confirmation import management_token

        return management_token(self)

    @property
    def course(self) -> Any:
        """The cohort namespace, shaped like the ``registration.course`` rows readers use.

        ``None`` when the registration names no cohort, exactly like the model
        (so ``registration.course or campaign.current_course`` keeps working).
        """

        from types import SimpleNamespace

        if self.course_id is None:
            return None
        return SimpleNamespace(
            pk=self.course_id,
            slug=self.course_slug,
            title=self.course_title,
            identifier=self.course_identifier,
            requires_registration_approval=self.course_requires_approval,
            course=SimpleNamespace(slug=self.family_slug),
        )

    @property
    def campaign(self) -> Any:
        """The campaign namespace, shaped like the ``registration.campaign`` rows readers use."""

        from types import SimpleNamespace

        return SimpleNamespace(
            pk=self.campaign_id,
            slug=self.campaign_slug,
            title=self.campaign_title,
            current_course_id=self.campaign_current_course_id,
            requires_approval=self.campaign_requires_approval,
        )


@dataclass(slots=True)
class SubmissionSnapshot:
    """One homework submission: the summary the rows and the rail read."""

    id: int
    homework_id: int
    student_id: int | None
    submitted_at: Any
    total_score: int
    questions_score: int
    faq_score: int
    learning_in_public_score: int
    homework_link: str | None
    time_spent_lectures: float | None
    time_spent_homework: float | None
    problems_comments: str
    faq_contribution_url: str | None
    learning_in_public_links: Any
    #: The decorated row, set by the row decorators (never stored).
    homework: Any = None

    @property
    def pk(self) -> int:
        return self.id


@dataclass(slots=True)
class ProjectSubmissionSnapshot:
    """One project submission: the summary the rows and the rail read."""

    id: int
    project_id: int
    submitted_at: Any
    total_score: Any
    passed: bool
    #: The peer-review count, merged live at render (other learners' rows).
    completed_reviews_count: int = 0
    #: The decorated row, set by the row decorators (never stored).
    project: Any = None
    volunteer_review_only: bool = False

    @property
    def pk(self) -> int:
        return self.id


@dataclass(slots=True)
class AnswerSnapshot:
    question_id: int
    answer_text: str | None
    is_correct: bool


@dataclass(slots=True)
class DraftSnapshot:
    id: int | None
    assignment_key: str
    answers: Any
    final_fields: Any
    revision: int
    token: Any

    @property
    def pk(self) -> int | None:
        return self.id


@dataclass(slots=True)
class LearnerState:
    """One learner's own rows, as the course/cohort/lesson/homework pages read them."""

    user_id: int
    email: str
    enrollments: tuple[EnrollmentSnapshot, ...] = ()
    registrations: tuple[RegistrationSnapshot, ...] = ()
    invite_code: str | None = None
    slack_joined: bool = False
    submissions: dict[int, SubmissionSnapshot] = field(default_factory=dict)
    project_submissions: dict[int, ProjectSubmissionSnapshot] = field(default_factory=dict)
    answers: dict[int, tuple[AnswerSnapshot, ...]] = field(default_factory=dict)
    drafts: dict[str, DraftSnapshot] = field(default_factory=dict)
    read_units: tuple[int, ...] = ()
    #: The learner's read shared lessons as ``{lesson id: module id}``.
    read_lessons: dict[int, int] = field(default_factory=dict)
    #: Confirmed invitee counts per inviter registration id (current campaign cohort).
    invite_counts: dict[int, int] = field(default_factory=dict)
    #: Whether an event registration of this learner ticked the newsletter box
    #: (``accounts.services.newsletter_consent.has_newsletter_decision``);
    #: ``None`` when the value was built without reading it.
    event_newsletter_consent: bool | None = None


# -- keys ----------------------------------------------------------------------


def _user_stamp_key(user_id: Any) -> str:
    return f"{_KEY_PREFIX}:user:{user_id}"


def _email_stamp_key(email: str) -> str:
    return f"{_KEY_PREFIX}:email:{email or _NOEMAIL}"


def _entry_key(user_id: Any) -> str:
    return f"{_KEY_PREFIX}:v{LEARNER_STATE_VERSION}:{user_id}"


def _normalized_email(user: Any) -> str:
    return str(getattr(user, "email", "") or "").strip().lower()


# -- invalidation ---------------------------------------------------------------


def _backend() -> Any:
    return caches["default"]


_IN_FLIGHT_INVALIDATION: contextvars.ContextVar[tuple[set[int], set[str]] | None] = (
    contextvars.ContextVar("_IN_FLIGHT_INVALIDATION", default=None)
)


@contextlib.contextmanager
def coalesce_learner_invalidation() -> Iterator[None]:
    """Batch multiple ``bump_learner_state`` calls in one write flow into a single cache update."""

    if _IN_FLIGHT_INVALIDATION.get() is not None:
        yield
        return
    bucket: tuple[set[int], set[str]] = (set(), set())
    token = _IN_FLIGHT_INVALIDATION.set(bucket)
    try:
        yield
    finally:
        _IN_FLIGHT_INVALIDATION.reset(token)
        ids, mails = bucket
        if ids or mails:
            bump_learner_state(user_ids=ids, emails=mails)


def _flush_stamp_mapping(ids: set[int], mails: set[str]) -> None:
    try:
        backend = _backend()
        mapping = {
            **{_user_stamp_key(uid): uuid.uuid4().hex for uid in ids},
            **{_email_stamp_key(mail): uuid.uuid4().hex for mail in mails},
        }
        backend.set_many(mapping, _LEARNER_STAMP_TIMEOUT)
    except Exception:
        logger.warning("learner state stamp bump failed", exc_info=True)


def bump_learner_state(
    *,
    user_ids: Any = (),
    emails: Any = (),
) -> None:
    """Replace the version stamps of these learners (and emails), now and on commit.

    Fail-open: a cache outage must never fail the writer.  Every covered
    signal-less write (bulk scoring, imports, queryset updates, draft saves)
    calls this with the affected ids; instance writes are covered by the
    receivers connected in :func:`connect_learner_state_invalidation`.
    """

    ids = {int(item) for item in user_ids or () if item is not None}
    mails = {str(item).strip().lower() for item in emails or () if str(item).strip()}
    if not ids and not mails:
        return

    bucket = _IN_FLIGHT_INVALIDATION.get()
    if bucket is not None:
        bucket[0].update(ids)
        bucket[1].update(mails)
        return

    _flush_stamp_mapping(ids, mails)
    try:
        if transaction.get_connection().in_atomic_block:
            from core.request_cache import current_memo

            memo = current_memo()
            if memo is not None:
                pending = memo.get("_learner_state_on_commit")
                if not isinstance(pending, dict):
                    pending = {"user_ids": set(), "emails": set(), "scheduled": False}
                    memo["_learner_state_on_commit"] = pending
                pending["user_ids"].update(ids)
                pending["emails"].update(mails)
                if not pending["scheduled"]:
                    pending["scheduled"] = True

                    def _flush_on_commit() -> None:
                        pending["scheduled"] = False
                        commit_ids = set(pending["user_ids"])
                        commit_mails = set(pending["emails"])
                        pending["user_ids"].clear()
                        pending["emails"].clear()
                        if commit_ids or commit_mails:
                            _flush_stamp_mapping(commit_ids, commit_mails)

                    transaction.on_commit(_flush_on_commit)
            else:
                transaction.on_commit(lambda: _flush_stamp_mapping(ids, mails))
    except Exception:
        logger.warning("learner state stamp on-commit bump failed", exc_info=True)


def bump_learner_for_user(user: Any) -> None:
    """Bump the stamps of one account (a draft save, a read toggle, a test helper)."""

    if user is None or getattr(user, "pk", None) is None:
        return
    bump_learner_state(user_ids=[user.pk], emails=[_normalized_email(user)])


# -- build ----------------------------------------------------------------------


def _confirmed_invite_count_subquery() -> Any:
    """Confirmed invitee count for one inviter registration (matches ``invite_links``)."""

    from django.db.models import Count, F, OuterRef, Subquery

    from courses.models.cohort import CourseRegistration

    return Subquery(
        CourseRegistration.objects.filter(
            referred_by_id=OuterRef("pk"),
            campaign_id=F("referred_by__campaign_id"),
            course_id=F("campaign__current_course_id"),
            email_confirmed=True,
        )
        .exclude(status=CourseRegistration.Status.REJECTED)
        .exclude(source__startswith="xsell")
        .exclude(email_normalized=F("referred_by__email_normalized"))
        .exclude(user__isnull=False, user=F("referred_by__user"))
        .values("referred_by_id")
        .annotate(_c=Count("email_normalized", distinct=True))
        .values("_c")[:1]
    )


def _parse_pg_date(value: Any) -> Any:
    if value is None or not isinstance(value, str):
        return value
    from django.utils.dateparse import parse_date

    return parse_date(value)


def _parse_pg_datetime(value: Any) -> Any:
    if value is None or not isinstance(value, str):
        return value
    from django.utils.dateparse import parse_datetime

    return parse_datetime(value)


def _parse_pg_uuid(value: Any) -> Any:
    if value is None or not isinstance(value, str):
        return value
    return uuid.UUID(value)


def _build_state_postgresql(user: Any, email: str) -> LearnerState:
    """Read every row ``LearnerState`` holds in one PostgreSQL query."""

    from community_base.homework_steps.models import HomeworkDraft
    from django.contrib.auth import get_user_model
    from django.db.models import Exists, OuterRef, Subquery
    from django.db.models.functions import JSONObject

    from courses.models.cohort import CourseRegistration, Enrollment
    from courses.models.curriculum import UnitReadState
    from courses.models.homework import Answer, Submission
    from courses.models.invite import InviteCode
    from courses.models.project import ProjectSubmission
    from courses.models.shared_curriculum import SharedLessonReadState
    from courses.services.module_homework import _PgJsonArraySubquery

    user_model = get_user_model()
    reg_filter = Q(user_id=user.pk) | Q(email_normalized=email) if email else Q(user_id=user.pk)
    row = (
        user_model._default_manager.filter(pk=user.pk)
        .annotate(
            _invite_code=Subquery(
                InviteCode.objects.filter(user_id=OuterRef("pk")).order_by("id").values("code")[:1]
            ),
            _slack_joined=Exists(
                user_model._default_manager.filter(pk=OuterRef("pk")).filter(
                    Q(slack_membership__present=True, slack_membership__banned_at__isnull=True)
                    | Q(application__state__in=("pending", "approved", "joined"))
                )
            ),
            _enrollments=_PgJsonArraySubquery(
                Enrollment.objects.filter(student_id=user.pk)
                .order_by("-course__year", "-course_id")
                .annotate(
                    payload=JSONObject(
                        id="pk",
                        course_id="course_id",
                        family_id="course__course_id",
                        delivery_mode="course__delivery_mode",
                        visible="course__visible",
                        year="course__year",
                        identifier="course__identifier",
                        start_date="course__start_date",
                        end_date="course__end_date",
                        finished="course__finished",
                        total_score="total_score",
                        certificate_url="certificate_url",
                        disable_learning_in_public="disable_learning_in_public",
                        course_slug="course__slug",
                        family_slug="course__course__slug",
                    )
                )
                .values("payload")
            ),
            _registrations=_PgJsonArraySubquery(
                CourseRegistration.objects.filter(reg_filter)
                .annotate(_invite_count=_confirmed_invite_count_subquery())
                .order_by("-updated_at", "-pk")
                .annotate(
                    payload=JSONObject(
                        id="pk",
                        user_id="user_id",
                        campaign_id="campaign_id",
                        course_id="course_id",
                        course_slug="course__slug",
                        course_title="course__title",
                        course_identifier="course__identifier",
                        course_requires_approval="course__requires_registration_approval",
                        family_slug="course__course__slug",
                        campaign_slug="campaign__slug",
                        campaign_title="campaign__title",
                        campaign_current_course_id="campaign__current_course_id",
                        campaign_requires_approval="campaign__requires_approval",
                        status="status",
                        email_confirmed="email_confirmed",
                        email="email",
                        email_normalized="email_normalized",
                        accepted_newsletter="accepted_newsletter",
                        referred_by_id="referred_by_id",
                        created_at="created_at",
                        rollover="rollover",
                        invite_count="_invite_count",
                    )
                )
                .values("payload")
            ),
            _submissions=_PgJsonArraySubquery(
                Submission.objects.filter(student_id=user.pk)
                .order_by("id")
                .annotate(
                    payload=JSONObject(
                        id="pk",
                        homework_id="homework_id",
                        student_id="student_id",
                        submitted_at="submitted_at",
                        total_score="total_score",
                        questions_score="questions_score",
                        faq_score="faq_score",
                        learning_in_public_score="learning_in_public_score",
                        homework_link="homework_link",
                        time_spent_lectures="time_spent_lectures",
                        time_spent_homework="time_spent_homework",
                        problems_comments="problems_comments",
                        faq_contribution_url="faq_contribution_url",
                        learning_in_public_links="learning_in_public_links",
                    )
                )
                .values("payload")
            ),
            _answers=_PgJsonArraySubquery(
                Answer.objects.filter(submission__student_id=user.pk)
                .order_by("submission_id", "id")
                .annotate(
                    payload=JSONObject(
                        submission_id="submission_id",
                        question_id="question_id",
                        answer_text="answer_text",
                        is_correct="is_correct",
                    )
                )
                .values("payload")
            ),
            _project_submissions=_PgJsonArraySubquery(
                ProjectSubmission.objects.filter(student_id=user.pk)
                .order_by("id")
                .annotate(
                    payload=JSONObject(
                        id="pk",
                        project_id="project_id",
                        submitted_at="submitted_at",
                        total_score="total_score",
                        passed="passed",
                        volunteer_review_only="volunteer_review_only",
                    )
                )
                .values("payload")
            ),
            _drafts=_PgJsonArraySubquery(
                HomeworkDraft.objects.filter(user_id=user.pk)
                .annotate(
                    payload=JSONObject(
                        id="pk",
                        assignment_key="assignment_key",
                        answers="answers",
                        final_fields="final_fields",
                        revision="revision",
                        token="token",
                    )
                )
                .values("payload")
            ),
            _read_units=_PgJsonArraySubquery(
                UnitReadState.objects.filter(user_id=user.pk).values("unit_id")
            ),
            _read_lessons=_PgJsonArraySubquery(
                SharedLessonReadState.objects.filter(
                    user_id=user.pk,
                    shared_lesson__published=True,
                    shared_lesson__retired_at__isnull=True,
                )
                .annotate(
                    payload=JSONObject(
                        lesson_id="shared_lesson_id",
                        module_id="shared_lesson__module_id",
                    )
                )
                .values("payload")
            ),
        )
        .values(
            "_invite_code",
            "_slack_joined",
            "_enrollments",
            "_registrations",
            "_submissions",
            "_answers",
            "_project_submissions",
            "_drafts",
            "_read_units",
            "_read_lessons",
        )
        .first()
    )
    if row is None:
        return LearnerState(user_id=user.pk, email=email)

    enrollments = tuple(
        EnrollmentSnapshot(
            id=int(item["id"]),
            course_id=int(item["course_id"]),
            family_id=_parse_pg_uuid(item["family_id"]),
            delivery_mode=item["delivery_mode"],
            visible=bool(item["visible"]),
            year=item["year"],
            identifier=item["identifier"],
            start_date=_parse_pg_date(item["start_date"]),
            end_date=_parse_pg_date(item["end_date"]),
            finished=bool(item["finished"]),
            total_score=item["total_score"],
            certificate_url=item["certificate_url"],
            disable_learning_in_public=bool(item["disable_learning_in_public"]),
            course_slug=item["course_slug"] or "",
            family_slug=item["family_slug"] or "",
        )
        for item in (row["_enrollments"] or ())
    )
    registrations_list: list[RegistrationSnapshot] = []
    invite_counts: dict[int, int] = {}
    for item in row["_registrations"] or ():
        reg_id = int(item["id"])
        registrations_list.append(
            RegistrationSnapshot(
                id=reg_id,
                user_id=item["user_id"],
                campaign_id=int(item["campaign_id"]),
                course_id=item["course_id"],
                course_slug=item["course_slug"] or "",
                course_title=item["course_title"] or "",
                course_identifier=item["course_identifier"] or "",
                course_requires_approval=bool(item["course_requires_approval"]),
                family_slug=item["family_slug"] or "",
                campaign_slug=item["campaign_slug"] or "",
                campaign_title=item["campaign_title"] or "",
                campaign_current_course_id=item["campaign_current_course_id"],
                campaign_requires_approval=bool(item["campaign_requires_approval"]),
                status=item["status"],
                email_confirmed=bool(item["email_confirmed"]),
                email=item["email"] or "",
                email_normalized=item["email_normalized"] or "",
                accepted_newsletter=bool(item["accepted_newsletter"]),
                referred_by_id=item["referred_by_id"],
                created_at=_parse_pg_datetime(item["created_at"]),
                rollover=bool(item["rollover"]),
            )
        )
        count = item.get("invite_count")
        if count:
            invite_counts[reg_id] = int(count)
    submissions: dict[int, SubmissionSnapshot] = {}
    for item in row["_submissions"] or ():
        submissions.setdefault(
            int(item["homework_id"]),
            SubmissionSnapshot(
                id=int(item["id"]),
                homework_id=int(item["homework_id"]),
                student_id=item["student_id"],
                submitted_at=_parse_pg_datetime(item["submitted_at"]),
                total_score=item["total_score"],
                questions_score=item["questions_score"],
                faq_score=item["faq_score"],
                learning_in_public_score=item["learning_in_public_score"],
                homework_link=item["homework_link"],
                time_spent_lectures=item["time_spent_lectures"],
                time_spent_homework=item["time_spent_homework"],
                problems_comments=item["problems_comments"] or "",
                faq_contribution_url=item["faq_contribution_url"],
                learning_in_public_links=item["learning_in_public_links"],
            ),
        )
    by_submission: dict[int, list[AnswerSnapshot]] = {}
    for item in row["_answers"] or ():
        by_submission.setdefault(int(item["submission_id"]), []).append(
            AnswerSnapshot(
                question_id=int(item["question_id"]),
                answer_text=item["answer_text"],
                is_correct=bool(item["is_correct"]),
            )
        )
    answers: dict[int, tuple[AnswerSnapshot, ...]] = {
        sid: tuple(rows) for sid, rows in by_submission.items()
    }
    project_submissions = {
        int(item["project_id"]): ProjectSubmissionSnapshot(
            id=int(item["id"]),
            project_id=int(item["project_id"]),
            submitted_at=_parse_pg_datetime(item["submitted_at"]),
            total_score=item["total_score"],
            passed=bool(item["passed"]),
            volunteer_review_only=bool(item["volunteer_review_only"]),
        )
        for item in (row["_project_submissions"] or ())
    }
    drafts = {
        item["assignment_key"]: DraftSnapshot(
            id=item["id"],
            assignment_key=item["assignment_key"],
            answers=item["answers"],
            final_fields=item["final_fields"],
            revision=item["revision"],
            token=_parse_pg_uuid(item["token"]),
        )
        for item in (row["_drafts"] or ())
    }
    read_units = tuple(int(uid) for uid in (row["_read_units"] or ()) if uid is not None)
    read_lessons = {
        int(item["lesson_id"]): int(item["module_id"]) for item in (row["_read_lessons"] or ())
    }
    return LearnerState(
        user_id=user.pk,
        email=email,
        enrollments=enrollments,
        registrations=tuple(registrations_list),
        invite_code=row["_invite_code"],
        slack_joined=bool(row["_slack_joined"]),
        submissions=submissions,
        project_submissions=project_submissions,
        answers=answers,
        drafts=drafts,
        read_units=read_units,
        read_lessons=read_lessons,
        invite_counts=invite_counts,
    )


def _build_state(user: Any, email: str) -> LearnerState:
    """Read every row the value holds for ``user`` (1 PG query, 8 on SQLite)."""

    if transaction.get_connection().vendor == "postgresql":
        return _build_state_postgresql(user, email)

    from courses.models.cohort import CourseRegistration, Enrollment
    from courses.models.homework import Submission
    from courses.models.project import ProjectSubmission

    enrollments = tuple(
        EnrollmentSnapshot(
            id=row.pk,
            course_id=row.course_id,
            family_id=row.course.course_id if row.course_id else None,
            delivery_mode=row.course.delivery_mode,
            visible=row.course.visible,
            year=row.course.year,
            identifier=row.course.identifier,
            start_date=row.course.start_date,
            end_date=row.course.end_date,
            finished=row.course.finished,
            total_score=row.total_score,
            certificate_url=row.certificate_url,
            disable_learning_in_public=row.disable_learning_in_public,
            course_slug=row.course.slug,
            family_slug=row.course.course.slug if row.course_id and row.course.course_id else "",
        )
        for row in Enrollment.objects.filter(student=user)
        .select_related("course", "course__course")
        .only(
            "id",
            "course_id",
            "total_score",
            "certificate_url",
            "disable_learning_in_public",
            "course__id",
            "course__course_id",
            "course__delivery_mode",
            "course__visible",
            "course__year",
            "course__identifier",
            "course__start_date",
            "course__end_date",
            "course__finished",
            "course__slug",
            "course__course__id",
            "course__course__slug",
        )
        .order_by("-course__year", "-course_id")
    )
    registration_rows = list(
        CourseRegistration.objects.filter(
            Q(user=user) | Q(email_normalized=email) if email else Q(user=user)
        )
        .annotate(_invite_count=_confirmed_invite_count_subquery())
        .select_related("campaign", "course", "course__course")
        .only(
            "id",
            "user_id",
            "campaign_id",
            "course_id",
            "status",
            "email_confirmed",
            "email",
            "email_normalized",
            "accepted_newsletter",
            "referred_by_id",
            "created_at",
            "updated_at",
            "rollover",
            "course__id",
            "course__course_id",
            "course__slug",
            "course__title",
            "course__identifier",
            "course__requires_registration_approval",
            "course__course__id",
            "course__course__slug",
            "campaign__id",
            "campaign__slug",
            "campaign__title",
            "campaign__current_course_id",
            "campaign__requires_approval",
        )
        .order_by("-updated_at", "-pk")
    )
    invite_counts = {
        row.pk: int(row._invite_count) for row in registration_rows if row._invite_count
    }
    registrations = tuple(
        RegistrationSnapshot(
            id=row.pk,
            user_id=row.user_id,
            campaign_id=row.campaign_id,
            course_id=row.course_id,
            course_slug=row.course.slug if row.course is not None else "",
            course_title=row.course.title if row.course is not None else "",
            course_identifier=row.course.identifier if row.course is not None else "",
            course_requires_approval=bool(
                row.course is not None and row.course.requires_registration_approval
            ),
            family_slug=(
                row.course.course.slug if row.course is not None and row.course.course_id else ""
            ),
            campaign_slug=row.campaign.slug,
            campaign_title=row.campaign.title,
            campaign_current_course_id=row.campaign.current_course_id,
            campaign_requires_approval=row.campaign.requires_approval,
            status=row.status,
            email_confirmed=row.email_confirmed,
            email=row.email,
            email_normalized=row.email_normalized,
            accepted_newsletter=row.accepted_newsletter,
            referred_by_id=row.referred_by_id,
            created_at=row.created_at,
            rollover=row.rollover,
        )
        for row in registration_rows
    )
    invite_code, slack_joined = _read_invite_and_slack(user)
    submissions: dict[int, SubmissionSnapshot] = {}
    by_submission: dict[int, list[AnswerSnapshot]] = {}
    submission_rows = (
        Submission.objects.filter(student=user)
        .values(
            "id",
            "homework_id",
            "student_id",
            "submitted_at",
            "total_score",
            "questions_score",
            "faq_score",
            "learning_in_public_score",
            "homework_link",
            "time_spent_lectures",
            "time_spent_homework",
            "problems_comments",
            "faq_contribution_url",
            "learning_in_public_links",
            "answer__id",
            "answer__question_id",
            "answer__answer_text",
            "answer__is_correct",
        )
        .order_by("id", "answer__id")
    )
    seen_answers: set[int] = set()
    for row in submission_rows:
        sid = row["id"]
        submissions.setdefault(
            row["homework_id"],
            SubmissionSnapshot(
                id=sid,
                homework_id=row["homework_id"],
                student_id=row["student_id"],
                submitted_at=row["submitted_at"],
                total_score=row["total_score"],
                questions_score=row["questions_score"],
                faq_score=row["faq_score"],
                learning_in_public_score=row["learning_in_public_score"],
                homework_link=row["homework_link"],
                time_spent_lectures=row["time_spent_lectures"],
                time_spent_homework=row["time_spent_homework"],
                problems_comments=row["problems_comments"] or "",
                faq_contribution_url=row["faq_contribution_url"],
                learning_in_public_links=row["learning_in_public_links"],
            ),
        )
        answer_id = row["answer__id"]
        if answer_id is not None and answer_id not in seen_answers:
            seen_answers.add(answer_id)
            by_submission.setdefault(sid, []).append(
                AnswerSnapshot(
                    question_id=row["answer__question_id"],
                    answer_text=row["answer__answer_text"],
                    is_correct=row["answer__is_correct"],
                )
            )
    answers: dict[int, tuple[AnswerSnapshot, ...]] = {
        sid: tuple(rows) for sid, rows in by_submission.items()
    }
    project_submissions = {
        row.project_id: ProjectSubmissionSnapshot(
            id=row.pk,
            project_id=row.project_id,
            submitted_at=row.submitted_at,
            total_score=row.total_score,
            passed=row.passed,
            volunteer_review_only=row.volunteer_review_only,
        )
        for row in (
            ProjectSubmission.objects.filter(student=user)
            .only(
                "id",
                "project_id",
                "submitted_at",
                "total_score",
                "passed",
                "volunteer_review_only",
            )
            .order_by("id")
        )
    }
    drafts = {
        row.assignment_key: DraftSnapshot(
            id=row.pk,
            assignment_key=row.assignment_key,
            answers=row.answers,
            final_fields=row.final_fields,
            revision=row.revision,
            token=row.token,
        )
        for row in _draft_rows(user)
    }
    read_units = tuple(_unit_read_ids(user))
    read_lessons = _lesson_read_ids(user)
    return LearnerState(
        user_id=user.pk,
        email=email,
        enrollments=enrollments,
        registrations=registrations,
        invite_code=invite_code,
        slack_joined=slack_joined,
        submissions=submissions,
        project_submissions=project_submissions,
        answers=answers,
        drafts=drafts,
        read_units=read_units,
        read_lessons=read_lessons,
        invite_counts=invite_counts,
    )


def _read_invite_and_slack(user: Any) -> tuple[str | None, bool]:
    """Read the learner's invite code and Slack status in one query."""

    from django.contrib.auth import get_user_model
    from django.db.models import Exists, OuterRef, Q, Subquery

    from courses.models.invite import InviteCode

    user_model = get_user_model()
    row = (
        user_model._default_manager.filter(pk=user.pk)
        .annotate(
            _invite_code=Subquery(
                InviteCode.objects.filter(user_id=OuterRef("pk")).order_by("id").values("code")[:1]
            ),
            _slack_joined=Exists(
                user_model._default_manager.filter(pk=OuterRef("pk")).filter(
                    Q(slack_membership__present=True, slack_membership__banned_at__isnull=True)
                    | Q(application__state__in=("pending", "approved", "joined"))
                )
            ),
        )
        .values_list("_invite_code", "_slack_joined")
        .first()
    )
    if row is None:
        return None, False
    return row[0], bool(row[1])


def _draft_rows(user: Any) -> list[Any]:
    from community_base.homework_steps.models import HomeworkDraft

    return list(HomeworkDraft.objects.filter(user=user))


def _unit_read_ids(user: Any) -> list[int]:
    from courses.models.curriculum import UnitReadState

    return list(UnitReadState.objects.filter(user=user).values_list("unit_id", flat=True))


def _lesson_read_ids(user: Any) -> dict[int, int]:
    from courses.models.shared_curriculum import SharedLessonReadState

    return dict(
        SharedLessonReadState.objects.filter(
            user=user,
            shared_lesson__published=True,
            shared_lesson__retired_at__isnull=True,
        ).values_list("shared_lesson_id", "shared_lesson__module_id")
    )


# -- read ------------------------------------------------------------------------


_MEMO_KEY = ("courses.learner_state", "state")
_PREFETCH_MISS_MEMO_KEY = ("courses.learner_state", "prefetch-miss")


def learner_value_active() -> bool:
    """Whether this request serves the shared learner value.

    Only ``GET``/``HEAD`` (which bind a read path in ``core.request_cache``)
    read the shared value: ``POST`` and friends keep the live reads their
    write paths — and their query budgets — were built on, and a request that
    wrote reads live through :func:`get_learner_state` as well.
    """

    from core.request_cache import READ_PATH_MEMO_KEY, current_memo

    memo = current_memo()
    return memo is not None and memo.get(READ_PATH_MEMO_KEY) is not None


def built_learner_state(user: Any) -> LearnerState | None:
    """The request's learner value, if it was already built, else ``None``.

    Single-bit readers (the member home's Slack checklist item) take the
    value when a previous read in the same request built it, and keep their
    one live query otherwise, instead of building the whole value for one
    flag.
    """

    from core.request_cache import current_memo

    memo = current_memo()
    if memo is None:
        return None
    held = memo.get(_MEMO_KEY)
    if held is not None and (
        not getattr(user, "is_authenticated", False) or held.user_id != user.pk
    ):
        return None
    return held


def get_learner_state(user: Any) -> LearnerState | None:
    """One learner's own rows, shared across the request and across workers.

    ``None`` for anonymous readers.  Outside a request (or once the request
    has written) the rows are read live and nothing is stored, so a request
    that wrote never serves — and never stores — a stale value.
    """

    if not getattr(user, "is_authenticated", False) or getattr(user, "pk", None) is None:
        return None
    from core.db_router import request_has_written
    from core.request_cache import READ_PATH_MEMO_KEY, current_memo

    memo = current_memo()
    if memo is None or memo.get(READ_PATH_MEMO_KEY) is None:
        # Outside a request, or on a request that may write (only ``GET`` and
        # ``HEAD`` bind a read path): read live and store nothing, so a
        # request that wrote never serves — or stores — a stale value.
        return _build_state(user, _normalized_email(user))
    held = memo.get(_MEMO_KEY)
    if held is not None:
        if request_has_written():
            fresh = _build_state(user, _normalized_email(user))
            memo[_MEMO_KEY] = fresh
            return fresh
        return held
    if request_has_written():
        return _build_state(user, _normalized_email(user))
    state = _read_or_build(user)
    memo[_MEMO_KEY] = state
    return state


def _read_or_build(user: Any) -> LearnerState:
    from core.request_cache import current_memo

    email = _normalized_email(user)
    user_key = _user_stamp_key(user.pk)
    email_key = _email_stamp_key(email)
    backend = _backend()
    memo = current_memo()
    prefetched_miss = memo.pop(_PREFETCH_MISS_MEMO_KEY, None) if memo is not None else None
    if (
        isinstance(prefetched_miss, tuple)
        and len(prefetched_miss) == 3
        and prefetched_miss[0] == user.pk
    ):
        user_stamp, email_stamp = prefetched_miss[1], prefetched_miss[2]
    else:
        try:
            found = backend.get_many([user_key, email_key, _entry_key(user.pk)])
        except Exception:
            logger.warning("learner state read failed", exc_info=True)
            found = {}
        user_stamp, email_stamp = found.get(user_key), found.get(email_key)
        entry = found.get(_entry_key(user.pk))
        if (
            isinstance(entry, dict)
            and entry.get("user_id") == user.pk
            and entry.get("user_stamp") == user_stamp
            and entry.get("email_stamp") == email_stamp
            and isinstance(entry.get("state"), LearnerState)
        ):
            return entry["state"]
    state = _build_state(user, email)
    from core.db_router import request_has_written

    if request_has_written():
        return state
    try:
        current = backend.get_many([user_key, email_key])
    except Exception:
        logger.warning("learner state stamp re-read failed", exc_info=True)
        return state
    if current.get(user_key) != user_stamp or current.get(email_key) != email_stamp:
        # A write committed while the rows were read: they may predate it,
        # so they are served once and never stored under the new stamps.
        return state
    try:
        backend.set(
            _entry_key(user.pk),
            {
                "user_id": user.pk,
                "user_stamp": user_stamp,
                "email_stamp": email_stamp,
                "state": state,
            },
            LEARNER_STATE_TTL_SECONDS,
        )
    except Exception:
        logger.warning("learner state store failed", exc_info=True)
    return state


# -- narrow accessors -------------------------------------------------------------
#
# One accessor per consumer group, so the pages below read the value without
# knowing its shape.  Each returns plain snapshots (never model instances).


def learner_enrollments(user: Any) -> tuple[EnrollmentSnapshot, ...]:
    state = get_learner_state(user)
    return state.enrollments if state is not None else ()


def learner_registrations(user: Any) -> tuple[RegistrationSnapshot, ...]:
    state = get_learner_state(user)
    return state.registrations if state is not None else ()


def learner_invite_code(user: Any) -> str | None:
    state = get_learner_state(user)
    return state.invite_code if state is not None else None


def learner_slack_joined(user: Any) -> bool:
    state = get_learner_state(user)
    return state.slack_joined if state is not None else False


def learner_submissions(user: Any) -> dict[int, SubmissionSnapshot]:
    state = get_learner_state(user)
    return dict(state.submissions) if state is not None else {}


def learner_project_submissions(user: Any) -> dict[int, ProjectSubmissionSnapshot]:
    state = get_learner_state(user)
    return dict(state.project_submissions) if state is not None else {}


def learner_answers(user: Any) -> dict[int, tuple[AnswerSnapshot, ...]]:
    state = get_learner_state(user)
    return dict(state.answers) if state is not None else {}


def learner_drafts(user: Any) -> dict[str, DraftSnapshot]:
    state = get_learner_state(user)
    return dict(state.drafts) if state is not None else {}


def learner_read_units(user: Any) -> frozenset[int]:
    state = get_learner_state(user)
    return frozenset(state.read_units) if state is not None else frozenset()


def learner_read_lessons(user: Any) -> dict[int, int]:
    """The learner's read shared lessons as ``{lesson id: module id}``."""

    state = get_learner_state(user)
    return dict(state.read_lessons) if state is not None else {}


def learner_invite_counts(user: Any) -> dict[int, int]:
    """Confirmed invitee counts per inviter registration id."""

    state = get_learner_state(user)
    return dict(state.invite_counts) if state is not None else {}


# -- write receivers ---------------------------------------------------------------


def _bump_for_registration(instance: Any) -> None:
    user_ids = [getattr(instance, "user_id", None)]
    referred_by_id = getattr(instance, "referred_by_id", None)
    if referred_by_id is not None:
        inviter_user_id = _inviter_user_id(referred_by_id)
        if inviter_user_id is not None:
            user_ids.append(inviter_user_id)
    bump_learner_state(
        user_ids=user_ids,
        emails=[getattr(instance, "email_normalized", "") or ""],
    )


def _inviter_user_id(referred_by_id: Any) -> int | None:
    try:
        from courses.models.cohort import CourseRegistration

        return (
            CourseRegistration.objects.filter(pk=referred_by_id)
            .values_list("user_id", flat=True)
            .first()
        )
    except Exception:
        logger.warning("learner state inviter lookup failed", exc_info=True)
        return None


def _bump_for_answer(instance: Any) -> None:
    student_id = _submission_student_id(getattr(instance, "submission_id", None))
    bump_learner_state(user_ids=[student_id])


def _submission_student_id(submission_id: Any) -> int | None:
    try:
        from courses.models.homework import Submission

        return (
            Submission.objects.filter(pk=submission_id).values_list("student_id", flat=True).first()
        )
    except Exception:
        logger.warning("learner state submission lookup failed", exc_info=True)
        return None


def _bump_for_user(instance: Any, **kwargs: Any) -> None:
    # ``update_last_login`` (and any other single-field save that touches
    # nothing the value holds) must not retire the learner's entry: only an
    # email change -- or a full save, or a delete -- moves the stamps.
    update_fields = kwargs.get("update_fields") or ()
    if update_fields and "email" not in update_fields:
        return
    bump_learner_state(user_ids=[getattr(instance, "pk", None)])


#: Campaign columns embedded in the learner value.  A campaign save that
#: names none of these (``update_fields``) moves no learner stamp.
_CAMPAIGN_WATCHED_FIELDS = frozenset(
    {
        "current_course",
        "current_course_id",
        "requires_approval",
    }
)


def _bump_for_campaign(instance: Any, **kwargs: Any) -> None:
    """A campaign write moves every registration on it: bump those learners."""

    update_fields = kwargs.get("update_fields") or ()
    if update_fields and not (_CAMPAIGN_WATCHED_FIELDS & set(update_fields)):
        # A title/marketing save: the shared value holds none of it.
        return
    try:
        from courses.models.cohort import CourseRegistration

        rows = list(
            CourseRegistration.objects.filter(campaign_id=instance.pk).values_list(
                "user_id", "email_normalized"
            )
        )
    except Exception:
        logger.warning("learner state campaign lookup failed", exc_info=True)
        return
    bump_learner_state(
        user_ids=[user_id for user_id, _ in rows],
        emails=[email for _, email in rows],
    )


_RECEIVERS: tuple[tuple[str, str, str | None], ...] = (
    # (app label, model name, field holding the learner's id, or None when
    # the row needs its own handler below).
    ("courses", "Enrollment", "student_id"),
    ("courses", "CourseRegistration", None),
    ("courses", "InviteCode", "user_id"),
    ("courses", "Submission", "student_id"),
    ("courses", "Answer", None),
    ("courses", "ProjectSubmission", "student_id"),
    ("courses", "UnitReadState", "user_id"),
    ("courses", "SharedLessonReadState", "user_id"),
    ("cb_homework_steps", "HomeworkDraft", "user_id"),
    ("slack_access", "Membership", "user_id"),
    ("slack_access", "Application", "user_id"),
)

#: Rows needing more than their own user id to find the affected learners.
_SPECIAL_HANDLERS: dict[str, Any] = {
    "CourseRegistration": _bump_for_registration,
    "Answer": _bump_for_answer,
}

#: Every model the receivers watch, with its learner-id field and its special
#: handler (``None`` when the field suffices).  Keyed by the model itself so
#: the module-level receiver below — which the signals hold weakly, like
#: ``member_home_cache`` — never depends on a loop-local closure.
_MODEL_HANDLERS: dict[Any, tuple[str | None, Any]] = {}


def _on_learner_row_write(sender: Any, instance: Any, **kwargs: Any) -> None:
    del kwargs
    entry = _MODEL_HANDLERS.get(sender)
    if entry is None:
        return
    user_field, special = entry
    if special is not None:
        special(instance)
    elif user_field is not None:
        bump_learner_state(user_ids=[getattr(instance, user_field, None)])


def connect_learner_state_invalidation() -> None:
    """Bump learner stamps on every instance write to a row the value holds."""

    from django.apps import apps
    from django.contrib.auth import get_user_model
    from django.db.models.signals import post_delete, post_save

    for app_label, model_name, user_field in _RECEIVERS:
        try:
            model = apps.get_model(app_label, model_name)
        except LookupError:
            continue
        _MODEL_HANDLERS[model] = (user_field, _SPECIAL_HANDLERS.get(model_name))
        for signal in (post_save, post_delete):
            signal.connect(
                _on_learner_row_write,
                sender=model,
                dispatch_uid=f"learner-state:{signal is post_save}:{app_label}.{model_name}",
            )
    user_model = get_user_model()
    for signal in (post_save, post_delete):
        signal.connect(
            _bump_for_user,
            sender=user_model,
            dispatch_uid=f"learner-state:{signal is post_save}:user",
        )
    from courses.models.cohort import RegistrationCampaign

    for signal in (post_save, post_delete):
        signal.connect(
            _bump_for_campaign,
            sender=RegistrationCampaign,
            dispatch_uid=f"learner-state:{signal is post_save}:campaign",
        )
