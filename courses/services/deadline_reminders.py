"""DTC's live cohort recipients for the shared coursework reminder schedule."""

from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from community_base.coursework.deadline_reminders import ReminderCheckpoint, ReminderTarget
from community_base.coursework.deadlines import DeadlineStage
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import Q, QuerySet
from django.utils import timezone

from accounts.services.timezones import format_deadline_for_user
from core.mail_context import greeting_name, site_name
from course_management.mail_payloads import normalized_user_email
from course_management.package_mail import PURPOSE_DEADLINE_REMINDER
from course_management.public_urls import cohort_route_kwargs, public_route_url
from course_management.relay_campaigns import RelayCampaignError, submit_transient_list
from courses.deadline_reminder_queries import (
    pending_homework_enrollments,
    pending_peer_review_submissions,
    pending_project_submission_enrollments,
)
from courses.deadline_reminder_specs import (
    HOMEWORK_REMINDER_SPEC,
    PEER_REVIEW_REMINDER_SPEC,
    PROJECT_SUBMISSION_REMINDER_SPEC,
)
from courses.models.cohort import CurriculumSource, DeliveryMode, Enrollment
from courses.models.homework import Homework, HomeworkState
from courses.models.project import Project, ProjectState, ProjectSubmission

REMINDER_CATEGORY_TAG = "deadline-reminders"
_LIVE_COHORT = {
    "course__delivery_mode": DeliveryMode.LIVE,
    "course__curriculum_source": CurriculumSource.CURRENT,
    "course__finished": False,
}


def _open_homework(now: datetime) -> QuerySet[Homework]:
    return Homework.objects.filter(
        state=HomeworkState.OPEN.value,
        due_date__gt=now,
        **_LIVE_COHORT,
    ).filter(Q(starts_at__isnull=True) | Q(starts_at__lte=now))


def _open_projects(stage: DeadlineStage, now: datetime) -> QuerySet[Project]:
    projects = Project.objects.filter(**_LIVE_COHORT)
    if stage == DeadlineStage.PROJECT_REVIEW:
        return projects.filter(
            state=ProjectState.PEER_REVIEWING.value, peer_review_due_date__gt=now
        ).filter(Q(peer_review_opened_at__isnull=True) | Q(peer_review_opened_at__lte=now))
    return projects.filter(
        state=ProjectState.COLLECTING_SUBMISSIONS.value, submission_due_date__gt=now
    ).filter(Q(starts_at__isnull=True) | Q(starts_at__lte=now))


def _reminder_members(
    recipients: QuerySet[Enrollment] | QuerySet[ProjectSubmission], deadline: datetime
) -> list[dict[str, Any]]:
    eligible = recipients.filter(student__is_active=True).exclude(
        student__email_deadline_reminders=False
    )
    members = []
    seen = set()
    for recipient in eligible:
        email = normalized_user_email(recipient.student)
        if not email or email in seen:
            continue
        try:
            validate_email(email)
        except ValidationError:
            continue
        seen.add(email)
        members.append(
            {
                "source_object_key": f"learner-{recipient.student_id}",
                "email": email,
                "metadata": {
                    "user_name": greeting_name(recipient.student),
                    "deadline": format_deadline_for_user(deadline, recipient.student)[
                        "deadline_summary"
                    ],
                },
            }
        )
    return members


def _submit_reminders(
    *, reference: str, name: str, title: str, url: str, members: list[dict[str, Any]]
) -> None:
    receipt = submit_transient_list(
        list_key=reference,
        name=name,
        template_key=PURPOSE_DEADLINE_REMINDER,
        idempotency_key=reference,
        context={"course_title": title, "course_url": url, "site_name": site_name()},
        members=members,
        category=REMINDER_CATEGORY_TAG,
    )
    transient_list = receipt.get("transient_recipient_list")
    if (
        receipt.get("idempotency_key") != reference
        or receipt.get("template_key") != PURPOSE_DEADLINE_REMINDER
        or not isinstance(transient_list, dict)
        or transient_list.get("key") != reference
        or transient_list.get("member_count") != len(members)
    ):
        raise RelayCampaignError("Relay did not acknowledge the coursework reminder batch.")


class ReminderBackend:
    def candidates(self, stage: DeadlineStage, now: datetime) -> Iterable[ReminderTarget]:
        one_day_away = now + timedelta(days=1)
        if stage == DeadlineStage.HOMEWORK:
            return (
                ReminderTarget(target_id, deadline)
                for target_id, deadline in _open_homework(now)
                .filter(due_date__lte=one_day_away)
                .values_list("pk", "due_date")
            )
        projects = _open_projects(stage, now)
        if stage == DeadlineStage.PROJECT_SUBMISSION:
            return (
                ReminderTarget(target_id, deadline)
                for target_id, deadline in projects.filter(
                    submission_due_date__lte=one_day_away
                ).values_list("pk", "submission_due_date")
            )
        return (
            ReminderTarget(target_id, deadline, opened_at)
            for target_id, deadline, opened_at in projects.values_list(
                "pk", "peer_review_due_date", "peer_review_opened_at"
            )
        )

    def send_reminder(
        self,
        stage: DeadlineStage,
        target_id: int,
        deadline: datetime,
        checkpoint: ReminderCheckpoint,
        reference: str,
    ) -> None:
        now = timezone.now()
        if stage == DeadlineStage.HOMEWORK:
            homework = (
                _open_homework(now)
                .select_related("course__course")
                .filter(pk=target_id, due_date=deadline)
                .first()
            )
            if homework is None:
                return
            item: Homework | Project = homework
            spec = HOMEWORK_REMINDER_SPEC
            recipients = pending_homework_enrollments(homework)
        else:
            projects = _open_projects(stage, now).select_related("course__course")
            if stage == DeadlineStage.PROJECT_SUBMISSION:
                project = projects.filter(pk=target_id, submission_due_date=deadline).first()
                if project is None:
                    return
                spec = PROJECT_SUBMISSION_REMINDER_SPEC
                recipients = pending_project_submission_enrollments(project)
            else:
                project = projects.filter(pk=target_id, peer_review_due_date=deadline).first()
                if project is None:
                    return
                spec = PEER_REVIEW_REMINDER_SPEC
                recipients = pending_peer_review_submissions(project)
            item = project

        members = _reminder_members(recipients, deadline)
        if not members:
            return
        name = f"{item.title} {checkpoint.value.replace('_', ' ')} {spec.list_name_suffix}"
        item_title = (
            f"Peer review for {item.title}" if stage == DeadlineStage.PROJECT_REVIEW else item.title
        )
        url = public_route_url(
            spec.route_name, cohort_route_kwargs(item.course) | {spec.route_slug_kwarg: item.slug}
        )
        _submit_reminders(
            reference=reference,
            name=name,
            title=f"{item_title} in {item.course.title}",
            url=url,
            members=members,
        )
