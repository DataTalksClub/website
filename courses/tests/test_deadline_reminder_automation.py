from datetime import UTC, datetime, timedelta
from importlib import import_module
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from community_base.coursework.deadline_reminders import (
    REMINDER_HANDLER,
    ReminderCheckpoint,
    queue_due_reminders,
    run_deadline_reminder,
)
from community_base.coursework.deadlines import DeadlineStage
from community_base.jobs.models import JobIntent
from django.apps import apps
from django.conf import settings
from django.db import connection
from django.template import Context, Template
from django.test import TestCase, override_settings

from accounts.models import User
from core import mail_templates
from core.mail_context import site_name, site_url
from core.models import OperationalSetting
from core.runtime_config import reset_runtime_settings_cache
from course_management.relay_campaigns import RelayCampaignError
from courses.deadline_reminder_events import build_reminder_events
from courses.deadline_reminder_items import (
    homework_reminder_item,
    peer_review_reminder_item,
)
from courses.deadline_reminder_members import worker_member_key
from courses.deadline_reminder_payloads import (
    CLOSED,
    EMPTY,
    SUBMITTED,
    build_reminder_event,
    merged_member_context,
    submit_reminder_event,
)
from courses.deadline_reminder_specs import (
    HOMEWORK_REMINDER_SPEC,
    PEER_REVIEW_REMINDER_SPEC,
)
from courses.models.cohort import Cohort, Course, CurriculumSource, DeliveryMode, Enrollment
from courses.models.homework import Homework, Submission
from courses.models.project import (
    PeerReview,
    PeerReviewState,
    Project,
    ProjectState,
    ProjectSubmission,
)
from courses.services import deadline_reminders
from courses.services.deadline_reminders import ReminderBackend

NOW = datetime(2026, 12, 21, 12, tzinfo=UTC)
RELAY_REQUEST = "course_management.relay_campaigns._relay_request"
#: NOW + 1 day, as a learner in Berlin reads it, and in UTC.
BERLIN_DEADLINE = "Tuesday, 22 December 2026, 13:00 Europe/Berlin"
UTC_DEADLINE = "Tuesday, 22 December 2026, 12:00 UTC"
#: What the wording before 2026-12-15 read. A Relay catalog can still hold
#: that version when the deploy's template mirror failed, so it stays sent.
RETIRED_TEMPLATE_KEYS = {"course_title", "course_url", "deadline"}


def _acknowledge(
    _method: str, _path: str, *, payload: dict[str, Any], session: Any, timeout: float
) -> dict:
    return {
        "idempotency_key": payload["idempotency_key"],
        "template_key": payload["template_key"],
        "transient_recipient_list": {
            "key": payload["list"]["key"],
            "member_count": len(payload["members"]),
        },
    }


def render_like_relay(text: str, context: dict[str, Any]) -> str:
    """Relay's ``render_template_string``: a Django template, no autoescape."""

    return Template(text).render(Context(context, autoescape=False))


class DeadlineReminderAutomationTests(TestCase):
    def setUp(self) -> None:
        self.enterContext(
            self.settings(
                COMMUNITY_BASE={
                    **settings.COMMUNITY_BASE,
                    "COURSEWORK_DEADLINE_START_AT": "2026-12-10T00:00:00Z",
                }
            )
        )
        self.clock = self.enterContext(patch("django.utils.timezone.now", return_value=NOW))
        family = Course.objects.create(slug="deadline-course", title="Deadline course")
        self.cohort = Cohort.objects.create(
            course=family,
            slug="deadline-course-2026",
            title="Deadline course 2026",
            year=2026,
        )

    def enroll(self, name: str, **preferences: Any) -> Enrollment:
        user = User.objects.create(username=name, email=f"{name}@example.test", **preferences)
        return Enrollment.objects.create(course=self.cohort, student=user)

    def submit_homework(self, homework: Homework, enrollment: Enrollment) -> None:
        Submission.objects.create(
            homework=homework, enrollment=enrollment, student=enrollment.student
        )

    def project_submission(
        self, project: Project, enrollment: Enrollment, **options: Any
    ) -> ProjectSubmission:
        return ProjectSubmission.objects.create(
            project=project, student=enrollment.student, enrollment=enrollment, **options
        )

    def homework(self, **fields: Any) -> Homework:
        return Homework.objects.create(
            course=self.cohort,
            slug="week-one",
            title="Week one",
            due_date=NOW + timedelta(days=1),
            **fields,
        )

    def project(self, **fields: Any) -> Project:
        defaults: dict[str, Any] = {
            "slug": "capstone",
            "title": "Capstone",
            "submission_due_date": NOW + timedelta(days=1),
            "peer_review_due_date": NOW + timedelta(days=5),
        }
        defaults.update(fields)
        return Project.objects.create(course=self.cohort, **defaults)

    def queue(self, stage: DeadlineStage) -> JobIntent:
        """Queue reminders and return the one intent planned for ``stage``."""

        queue_due_reminders()
        intents = JobIntent.objects.filter(handler=REMINDER_HANDLER, payload__stage=str(stage))
        self.assertEqual(intents.count(), 1, "one reminder intent per item and checkpoint")
        return intents.get()

    def dispatch(self, intent: JobIntent) -> dict[str, Any]:
        """Run one reminder intent and return the request it made to Relay."""

        with patch(RELAY_REQUEST, side_effect=_acknowledge) as relay:
            run_deadline_reminder(None, intent.payload)
        relay.assert_called_once()
        self.assertEqual(
            relay.call_args.args, ("POST", "/api/transient-recipient-lists/transactional-send")
        )
        payload = relay.call_args.kwargs["payload"]
        self.assertEqual(payload["category_tag"], "deadline-reminders")
        self.assertNotIn("category", payload)
        self.assertEqual(payload["context"]["site_name"], "DataTalks.Club")
        # The batch's Relay identity: a replay of the intent sends nothing twice.
        self.assertEqual(payload["list"]["key"], payload["idempotency_key"])
        return payload

    def test_reminders_are_idempotent_and_recheck_submissions_and_preferences(self) -> None:
        homework = self.homework()
        project = self.project()
        completed_later = self.enroll("later")
        pending = self.enroll("pending", preferred_timezone="Europe/Berlin", first_name="Ada")
        self.enroll("optout", email_deadline_reminders=False)
        self.enroll("inactive", is_active=False)
        legacy = self.enroll("legacy")
        User.objects.filter(pk=legacy.student_id).update(email="legacy-invalid-address")
        self.project_submission(project, pending, volunteer_review_only=True)
        self.project_submission(project, completed_later)

        queued = queue_due_reminders()
        self.assertEqual(queued[DeadlineStage.HOMEWORK], 1)
        self.assertEqual(queued[DeadlineStage.PROJECT_SUBMISSION], 1)
        self.assertEqual(sum(queue_due_reminders().values()), 0)
        self.submit_homework(homework, completed_later)

        intents = JobIntent.objects.filter(handler=REMINDER_HANDLER).order_by("id")
        payloads = [self.dispatch(intent) for intent in intents]

        by_item = {payload["context"]["item_title"]: payload for payload in payloads}
        self.assertEqual(set(by_item), {"Week one", "Capstone"})
        for payload in payloads:
            self.assertEqual(payload["context"]["course_title"], "Deadline course 2026")
            self.assertNotIn("deadline", payload["context"])
            (member,) = payload["members"]
            self.assertEqual(member["email"], "pending@example.test")
            self.assertEqual(member["source_object_key"], f"learner-{pending.student_id}")
            self.assertEqual(member["metadata"]["user_name"], "Ada")
            self.assertEqual(member["metadata"]["deadline"], BERLIN_DEADLINE)
            self.assertEqual(
                member["metadata"]["email_subject"],
                f"Deadline course 2026: {payload['context']['item_title']} is due on "
                f"{BERLIN_DEADLINE}",
            )
        homework_payload = by_item["Week one"]
        self.assertEqual(homework_payload["context"]["item_type"], "homework")
        self.assertEqual(
            homework_payload["context"]["action_url"],
            f"{site_url()}/courses/deadline-course/2026/homework/week-one",
        )
        self.assertEqual(homework_payload["context"]["action_text"], "Submit homework")
        self.assertEqual(
            homework_payload["members"][0]["metadata"]["intro_text"],
            "Please submit Week one for Deadline course 2026.",
        )
        self.assertTrue(homework_payload["idempotency_key"].startswith("coursework-reminder-"))
        project_payload = by_item["Capstone"]
        self.assertEqual(project_payload["context"]["item_type"], "project")
        self.assertEqual(
            project_payload["context"]["action_url"],
            f"{site_url()}/courses/deadline-course/2026/project/capstone",
        )
        self.assertEqual(project_payload["context"]["action_text"], "Submit project")
        self.assertEqual(
            project_payload["members"][0]["metadata"]["intro_text"],
            "Please submit your project for Deadline course 2026: Capstone.",
        )

    def test_peer_reminders_follow_actual_opening_and_only_missing_required_reviews(self) -> None:
        project = self.project(
            state=ProjectState.PEER_REVIEWING.value,
            peer_review_opened_at=NOW - timedelta(days=4),
            peer_review_due_date=NOW + timedelta(days=4),
        )
        pending = self.project_submission(project, self.enroll("pending"))
        finished = self.project_submission(project, self.enroll("finished"))
        optional_only = self.project_submission(project, self.enroll("optional"))
        PeerReview.objects.create(reviewer=pending, submission_under_evaluation=finished)
        PeerReview.objects.create(reviewer=pending, submission_under_evaluation=optional_only)
        PeerReview.objects.create(
            reviewer=finished,
            submission_under_evaluation=pending,
            state=PeerReviewState.SUBMITTED.value,
        )
        PeerReview.objects.create(
            reviewer=finished, submission_under_evaluation=optional_only, optional=True
        )

        midpoint = self.queue(DeadlineStage.PROJECT_REVIEW)
        self.assertEqual(midpoint.payload["checkpoint"], ReminderCheckpoint.MIDPOINT)

        midpoint_payload = self.dispatch(midpoint)

        context = midpoint_payload["context"]
        self.assertEqual(
            [member["email"] for member in midpoint_payload["members"]], ["pending@example.test"]
        )
        self.assertEqual(context["item_type"], "peer_review")
        self.assertEqual(context["item_title"], "Capstone")
        self.assertEqual(context["course_title"], "Deadline course 2026")
        self.assertEqual(context["action_text"], "Complete peer reviews")
        self.assertEqual(
            context["action_url"],
            f"{site_url()}/courses/deadline-course/2026/project/capstone/eval",
        )
        metadata = midpoint_payload["members"][0]["metadata"]
        self.assertEqual(metadata["pending_count"], 2)
        self.assertEqual(
            metadata["intro_text"],
            "You have 2 peer reviews left for Capstone in Deadline course 2026.",
        )
        self.assertEqual(
            metadata["email_subject"],
            "Deadline course 2026: peer reviews for Capstone are due on "
            "Friday, 25 December 2026, 12:00 UTC",
        )

        # At the day-before checkpoint the midpoint's window has closed: the
        # planner queues the day-before intent, and one review done in between
        # is named in the singular.
        self.clock.return_value = NOW + timedelta(days=3)
        queue_due_reminders()
        day_before = JobIntent.objects.get(
            handler=REMINDER_HANDLER, payload__checkpoint=ReminderCheckpoint.DAY_BEFORE
        )
        first_review = PeerReview.objects.filter(reviewer=pending).order_by("pk").first()
        assert first_review is not None
        PeerReview.objects.filter(pk=first_review.pk).update(state=PeerReviewState.SUBMITTED.value)
        self.clock.return_value = NOW + timedelta(days=3, hours=1)
        day_before_payload = self.dispatch(day_before)
        self.assertEqual(
            day_before_payload["members"][0]["metadata"]["intro_text"],
            "You have 1 peer review left for Capstone in Deadline course 2026.",
        )
        self.assertEqual(day_before_payload["members"][0]["metadata"]["pending_count"], 1)

    def test_no_submission_after_deadline_changes_and_a_missing_ack_raises(self) -> None:
        homework = self.homework()
        self.enroll("pending")
        original_due = homework.due_date
        homework.due_date += timedelta(days=1)
        homework.save(update_fields=["due_date"])
        backend = ReminderBackend()
        with patch(RELAY_REQUEST, return_value={}) as relay:
            backend.send_reminder(
                DeadlineStage.HOMEWORK,
                homework.pk,
                original_due,
                ReminderCheckpoint.DAY_BEFORE,
                "old",
            )
            relay.assert_not_called()
            with self.assertRaises(RelayCampaignError):
                backend.send_reminder(
                    DeadlineStage.HOMEWORK,
                    homework.pk,
                    homework.due_date,
                    ReminderCheckpoint.DAY_BEFORE,
                    "new",
                )

    def test_schedule_excludes_finished_archived_and_self_paced_cohorts(self) -> None:
        family = self.cohort.course
        excluded_cohorts: dict[str, dict[str, Any]] = {
            "finished": {"finished": True},
            "archived": {
                "curriculum_source": CurriculumSource.GITHUB_ARCHIVE,
                "archive_notice_path": "README.md",
                "archive_url": "https://github.com/example/archive/blob/old/README.md",
                "archive_commit_sha": "a" * 40,
            },
            "self-paced": {"delivery_mode": DeliveryMode.SELF_PACED},
        }
        for year, (identifier, fields) in enumerate(excluded_cohorts.items(), start=2027):
            cohort = Cohort.objects.create(
                course=family,
                slug=f"deadline-{identifier}",
                identifier=identifier,
                year=year,
                **fields,
            )
            Homework.objects.create(
                course=cohort, slug="unmanaged", title="Unmanaged", due_date=NOW + timedelta(days=1)
            )
        self.assertEqual(sum(queue_due_reminders().values()), 0)

    def test_a_submission_between_queue_and_dispatch_removes_the_learner(self) -> None:
        homework = self.homework()
        done = self.enroll("done")
        self.enroll("stays")
        intent = self.queue(DeadlineStage.HOMEWORK)
        self.submit_homework(homework, done)
        payload = self.dispatch(intent)
        self.assertEqual([member["email"] for member in payload["members"]], ["stays@example.test"])

    def test_dispatch_rechecks_who_still_misses_the_action_before_the_batch_leaves(
        self,
    ) -> None:
        """The batch is built when the intent runs and checked once more before
        the request to Relay. Whatever a learner does in between, submitting,
        opting out or deactivating the account, is read again."""

        homework = self.homework()
        submits_late = self.enroll("submits_late")
        self.enroll("opts_out_late")
        self.enroll("deactivates")
        stays = self.enroll("stays")
        intent = self.queue(DeadlineStage.HOMEWORK)
        build = deadline_reminders.build_reminder_event

        def race(item, **kwargs):
            event = build(item, **kwargs)
            assert event is not None
            self.assertEqual(len(event.members), 4)
            self.submit_homework(homework, submits_late)
            User.objects.filter(username="opts_out_late").update(email_deadline_reminders=False)
            User.objects.filter(username="deactivates").update(is_active=False)
            return event

        with (
            patch.object(deadline_reminders, "build_reminder_event", side_effect=race),
            patch(RELAY_REQUEST, side_effect=_acknowledge) as relay,
        ):
            run_deadline_reminder(None, intent.payload)

        payload = relay.call_args.kwargs["payload"]
        self.assertEqual([member["email"] for member in payload["members"]], ["stays@example.test"])
        self.assertEqual(payload["members"][0]["source_object_key"], f"learner-{stays.student_id}")

    def test_nobody_left_sends_nothing(self) -> None:
        homework = self.homework()
        done = self.enroll("done")
        self.queue(DeadlineStage.HOMEWORK)
        self.submit_homework(homework, done)
        with patch(RELAY_REQUEST) as relay:
            ReminderBackend().send_reminder(
                DeadlineStage.HOMEWORK,
                homework.pk,
                homework.due_date,
                ReminderCheckpoint.DAY_BEFORE,
                "ref",
            )
            relay.assert_not_called()
        item = deadline_reminders.planned_item(
            DeadlineStage.HOMEWORK,
            homework.pk,
            homework.due_date,
            ReminderCheckpoint.DAY_BEFORE,
            NOW,
        )
        assert item is not None
        self.assertIsNone(build_reminder_event(item))

    def test_submission_reports_a_closed_item_and_an_empty_batch(self) -> None:
        homework = self.homework()
        pending = self.enroll("pending")
        item = deadline_reminders.planned_item(
            DeadlineStage.HOMEWORK,
            homework.pk,
            homework.due_date,
            ReminderCheckpoint.DAY_BEFORE,
            NOW,
        )
        assert item is not None
        event = build_reminder_event(item)
        assert event is not None
        with patch(RELAY_REQUEST, side_effect=_acknowledge) as relay:
            self.assertEqual(submit_reminder_event(event, now=NOW).status, SUBMITTED)
            self.submit_homework(homework, pending)
            self.assertEqual(submit_reminder_event(event, now=NOW).status, EMPTY)
            homework.due_date += timedelta(hours=1)
            homework.save(update_fields=["due_date"])
            self.assertEqual(submit_reminder_event(event, now=NOW).status, CLOSED)
            self.assertEqual(relay.call_count, 1)

    def test_transactional_dry_run_setting_keeps_the_batch_from_relay(self) -> None:
        self.homework()
        self.enroll("pending")
        intent = self.queue(DeadlineStage.HOMEWORK)
        with override_settings(RELAY_TRANSACTIONAL_DRY_RUN=True):
            with patch(RELAY_REQUEST) as relay:
                run_deadline_reminder(None, intent.payload)
            relay.assert_not_called()
            # A database row is the operator's override and wins over the
            # environment the process booted with.
            OperationalSetting.objects.create(
                key="relay.transactional_dry_run",
                value_type="boolean",
                value=False,
                source="admin_api",
                definition_version=1,
                revision=1,
            )
            reset_runtime_settings_cache()
            with patch(RELAY_REQUEST, side_effect=_acknowledge) as relay:
                run_deadline_reminder(None, intent.payload)
            relay.assert_called_once()

    def test_every_kind_satisfies_the_shipped_template_from_both_paths(self) -> None:
        self.homework()
        self.project()
        review = self.project(
            slug="capstone-review",
            state=ProjectState.PEER_REVIEWING.value,
            peer_review_opened_at=NOW - timedelta(days=1),
            peer_review_due_date=NOW + timedelta(days=1),
        )
        reviewer = self.project_submission(review, self.enroll("reviewer"))
        author = self.project_submission(review, self.enroll("author"))
        PeerReview.objects.create(reviewer=reviewer, submission_under_evaluation=author)
        queue_due_reminders()

        worker_payloads = [
            self.dispatch(intent)
            for intent in JobIntent.objects.filter(handler=REMINDER_HANDLER).order_by("id")
        ]
        self.assertEqual(len(worker_payloads), 3)
        worker_contexts = {
            payload["context"]["item_type"]: payload["context"] | payload["members"][0]["metadata"]
            for payload in worker_payloads
        }
        command_contexts = {
            event.item.spec.item_type: merged_member_context(event, event.members[0])
            for event in build_reminder_events(NOW)
        }
        template = {item.key: item for item in mail_templates.load_templates()}["deadline-reminder"]
        for path, batch in (("worker", worker_contexts), ("command", command_contexts)):
            self.assertEqual(set(batch), {"homework", "project", "peer_review"}, path)
            for kind, context in batch.items():
                with self.subTest(path=path, kind=kind):
                    context = context | {"site_name": site_name()}
                    for key in template.required_context:
                        self.assertNotIn(context.get(key), (None, ""), key)
                    self.assertTrue(RETIRED_TEMPLATE_KEYS <= set(context))
                    subject = render_like_relay(template.subject, context)
                    body = render_like_relay(template.body, context)
                    self.assertNotIn("{{", f"{subject}\n{body}")
                    self.assertNotIn("{%", f"{subject}\n{body}")
                    self.assertEqual(subject, context["email_subject"])
                    self.assertIn(context["intro_text"], body)
                    self.assertEqual(body.count(context["deadline"]), 1)
                    self.assertIn(f">{context['action_text']}</a>", body)
                    self.assertIn(f'href="{context["action_url"]}"', body)
                    for retired in (
                        "has something due",
                        "Go to the course",
                        "already submitted",
                        "This is a reminder",
                        "from you yet",
                        "turn off deadline reminders in your",
                    ):
                        self.assertNotIn(retired, f"{subject}\n{body}")
                    self.assertTrue(body.rstrip().endswith(f"The {site_name()} team"))

    def test_every_kind_names_its_item_course_deadline_and_action(self) -> None:
        self.homework()
        self.project()
        review = self.project(
            slug="capstone-review",
            state=ProjectState.PEER_REVIEWING.value,
            peer_review_opened_at=NOW - timedelta(days=1),
            peer_review_due_date=NOW + timedelta(days=1),
        )
        reviewer = self.project_submission(review, self.enroll("reviewer"))
        author = self.project_submission(review, self.enroll("author"))
        PeerReview.objects.create(reviewer=reviewer, submission_under_evaluation=author)
        queue_due_reminders()

        contexts = {}
        for intent in JobIntent.objects.filter(handler=REMINDER_HANDLER).order_by("id"):
            payload = self.dispatch(intent)
            contexts[payload["context"]["item_type"]] = (
                payload["context"] | payload["members"][0]["metadata"]
            )

        self.assertEqual(
            contexts["homework"]["intro_text"],
            "Please submit Week one for Deadline course 2026.",
        )
        self.assertEqual(
            contexts["homework"]["email_subject"],
            f"Deadline course 2026: Week one is due on {UTC_DEADLINE}",
        )
        self.assertEqual(
            contexts["project"]["intro_text"],
            "Please submit your project for Deadline course 2026: Capstone.",
        )
        self.assertEqual(
            contexts["project"]["email_subject"],
            f"Deadline course 2026: Capstone is due on {UTC_DEADLINE}",
        )
        self.assertEqual(
            contexts["peer_review"]["intro_text"],
            "You have 1 peer review left for Capstone in Deadline course 2026.",
        )
        self.assertEqual(
            contexts["peer_review"]["email_subject"],
            f"Deadline course 2026: peer reviews for Capstone are due on {UTC_DEADLINE}",
        )
        self.assertEqual(
            {kind: context["action_url"].rsplit("/", 2)[-2:] for kind, context in contexts.items()},
            {
                "homework": ["homework", "week-one"],
                "project": ["project", "capstone"],
                "peer_review": ["capstone-review", "eval"],
            },
        )
        self.assertEqual(
            {kind: context["action_text"] for kind, context in contexts.items()},
            {
                "homework": "Submit homework",
                "project": "Submit project",
                "peer_review": "Complete peer reviews",
            },
        )
        for kind, context in contexts.items():
            self.assertEqual(context["course_title"], "Deadline course 2026")
            self.assertEqual(
                context["item_title"], "Week one" if kind == "homework" else "Capstone"
            )

    def test_member_keys_are_stable_across_a_deploy(self) -> None:
        """Relay's message key is the batch key plus the member key.

        The operator command keeps the enrollment and submission keys it used
        before 2026-12-15, so a same-key resubmission after the deploy is an
        idempotent replay on Relay, not a second mail. The worker keeps its
        learner keys; the two paths never share a batch key anyway.
        """

        homework = self.homework()
        pending = self.enroll("pending")
        peer_author = self.enroll("peer-author")
        self.submit_homework(homework, peer_author)
        review_project = self.project(
            state=ProjectState.PEER_REVIEWING.value,
            peer_review_opened_at=NOW - timedelta(days=1),
            peer_review_due_date=NOW + timedelta(days=1),
        )
        reviewer_submission = self.project_submission(review_project, pending)
        PeerReview.objects.create(
            reviewer=reviewer_submission,
            submission_under_evaluation=self.project_submission(review_project, peer_author),
        )

        worker_item = deadline_reminders.planned_item(
            DeadlineStage.HOMEWORK,
            homework.pk,
            homework.due_date,
            ReminderCheckpoint.DAY_BEFORE,
            NOW,
        )
        assert worker_item is not None
        worker_event = build_reminder_event(
            worker_item,
            key="coursework-reminder-homework-1-day-before",
            list_key="coursework-reminder-homework-1-day-before",
            member_key=worker_member_key,
        )
        command_event = build_reminder_event(
            homework_reminder_item(homework, HOMEWORK_REMINDER_SPEC)
        )
        review_event = build_reminder_event(
            peer_review_reminder_item(review_project, PEER_REVIEW_REMINDER_SPEC, reminder_key="24h")
        )
        assert worker_event is not None and command_event is not None
        assert review_event is not None
        (worker_member,) = worker_event.members
        (command_member,) = command_event.members
        (review_member,) = review_event.members
        self.assertEqual(worker_member["source_object_key"], f"learner-{pending.student_id}")
        self.assertEqual(command_member["source_object_key"], f"enrollment:{pending.pk}")
        self.assertEqual(
            review_member["source_object_key"],
            f"project-submission:{reviewer_submission.pk}",
        )
        # Same learner, same address, both paths: the keys differ, the Relay
        # batches do not (different idempotency keys).
        self.assertEqual(worker_member["email"], command_member["email"])

    def test_context_and_member_metadata_never_share_a_key(self) -> None:
        """Relay lets the batch context win over a member's own value."""

        homework = self.homework()
        self.enroll("pending")
        item = deadline_reminders.planned_item(
            DeadlineStage.HOMEWORK,
            homework.pk,
            homework.due_date,
            ReminderCheckpoint.DAY_BEFORE,
            NOW,
        )
        assert item is not None
        event = build_reminder_event(item)
        assert event is not None
        self.assertEqual(len(event.members), 1)
        self.assertEqual(set(event.context) & set(event.members[0]["metadata"]), set())
        self.assertEqual(
            merged_member_context(event, event.members[0]),
            event.members[0]["metadata"] | event.context,
        )

    def test_existing_automatic_assignment_can_recover_its_opening_time(self) -> None:
        project = self.project(state=ProjectState.PEER_REVIEWING.value)
        JobIntent.objects.create(
            handler="coursework.deadline_action",
            key_hash="assignment",
            payload={"action": "peer_assignments", "target_id": project.pk},
            payload_hash="assignment",
            available_at=NOW,
        )
        migration = import_module("courses.migrations.0078_project_peer_review_opened_at")
        migration.restore_opening_times(apps, SimpleNamespace(connection=connection))
        project.refresh_from_db()
        self.assertEqual(project.peer_review_opened_at, NOW)

    def test_durable_reminder_job_recovers_after_cloudfront_504_and_serializes_sibling_batches(
        self,
    ) -> None:
        """Regression for 2026-12-21T00:00Z dead coursework.deadline_reminder job.

        Two homeworks in one cohort shared the 23:59:59 deadline (900 and 1,036
        recipients). CloudFront cut each POST at 30 s (HTTP 504) while Relay's
        outer transaction held Contact row locks for ~112-124 s, and concurrent
        worker threads collided on Relay's lock_timeout (HTTP 409) until one
        intent exhausted its 5 attempts and died with handler_error even though
        Relay finished sending all 1,036 reminders.
        """
        import json
        import threading

        from community_base.jobs.runner import run_intent

        from core.models import RelayRequestFailure
        from course_management import relay_campaigns

        hw_a = self.homework()
        hw_b = Homework.objects.create(
            course=self.cohort,
            slug="module3",
            title="Homework 3",
            due_date=hw_a.due_date,
        )
        self.enroll("learner-1")
        self.enroll("learner-2")
        queued = queue_due_reminders()
        self.assertEqual(queued[DeadlineStage.HOMEWORK], 2)

        intents = list(JobIntent.objects.filter(handler=REMINDER_HANDLER).order_by("id"))
        self.assertEqual(len(intents), 2)

        state_lock = threading.Lock()
        relay_tx_in_flight: str | None = None
        polls_remaining: dict[str, int] = {}
        committed_counts: dict[str, tuple[str, int]] = {}
        events_log: list[tuple[str, str]] = []

        class _FakeCloudFrontRelaySession:
            def request(self, method: str, url: str, **kwargs: Any) -> Any:
                nonlocal relay_tx_in_flight
                with state_lock:
                    if method == "POST" and url.endswith(
                        "/api/transient-recipient-lists/transactional-send"
                    ):
                        body_payload = kwargs["json"]
                        batch_key = body_payload["idempotency_key"]
                        events_log.append(("POST", batch_key))
                        if relay_tx_in_flight is not None:
                            # Exact Relay DatabaseOutageMiddleware response when two
                            # cohort batches overlap on Contact row locks.
                            raw = json.dumps(
                                {
                                    "error": {
                                        "code": "database_lock_timeout",
                                        "message": (
                                            "The request could not acquire a database lock. "
                                            "Please retry."
                                        ),
                                    }
                                }
                            ).encode()
                            return SimpleNamespace(
                                status_code=409,
                                content=raw,
                                text=raw.decode(),
                                headers={},
                                json=lambda: json.loads(raw.decode()),
                            )
                        relay_tx_in_flight = batch_key
                        polls_remaining[batch_key] = 2
                        committed_counts[batch_key] = (
                            body_payload["template_key"],
                            len(body_payload["members"]),
                        )
                        cf_body = b"<html>504 Gateway Timeout</html>"
                        return SimpleNamespace(
                            status_code=504,
                            content=cf_body,
                            text=cf_body.decode(),
                            headers={"x-cache": "Error from cloudfront"},
                            json=lambda: (_ for _ in ()).throw(ValueError("not json")),
                        )

                    assert method == "GET" and "/api/transient-recipient-lists/batches/" in url
                    batch_key = url.rsplit("/", 1)[-1]
                    events_log.append(("GET", batch_key))
                    remaining = polls_remaining.get(batch_key, 1)
                    if remaining > 0:
                        polls_remaining[batch_key] = remaining - 1
                        if polls_remaining[batch_key] == 0 and relay_tx_in_flight == batch_key:
                            relay_tx_in_flight = None
                        not_found = json.dumps(
                            {
                                "error": {
                                    "code": "validation_error",
                                    "fields": {"idempotency_key": "not_found"},
                                }
                            }
                        ).encode()
                        return SimpleNamespace(
                            status_code=404,
                            content=not_found,
                            text=not_found.decode(),
                            headers={},
                            json=lambda: json.loads(not_found.decode()),
                        )
                    template_key, count = committed_counts[batch_key]
                    ok = json.dumps(
                        {
                            "idempotency_key": batch_key,
                            "message_count": count,
                            "status_counts": {"sent": count},
                            "skip_reasons": {},
                            "template_keys": [template_key],
                            "template_versions": [5],
                            "pending_count": 0,
                        }
                    ).encode()
                    return SimpleNamespace(
                        status_code=200,
                        content=ok,
                        text=ok.decode(),
                        headers={},
                        json=lambda: json.loads(ok.decode()),
                    )

        fake_session = _FakeCloudFrontRelaySession()
        with (
            self.settings(
                COMMUNITY_BASE={
                    **settings.COMMUNITY_BASE,
                    "COURSEWORK_DEADLINE_START_AT": "2026-12-10T00:00:00Z",
                    "RELAY_BASE_URL": "https://relay.example.invalid",
                    "RELAY_API_KEY": "test-key",
                }
            ),
            patch(
                "course_management.relay_campaigns.requests.request",
                side_effect=fake_session.request,
            ),
            patch.object(relay_campaigns, "_sleep", return_value=None),
        ):
            # 1. Verify two concurrent threads calling submit_transient_list never overlap on Relay:
            # Thread B's POST waits until Thread A's post-504 readback confirms commit.
            errors: list[BaseException] = []

            def _submit_in_thread(idx: int) -> None:
                try:
                    relay_campaigns.submit_transient_list(
                        list_key=f"thread-batch-{idx}",
                        name=f"Thread batch {idx}",
                        template_key="deadline-reminder",
                        idempotency_key=f"thread-batch-{idx}",
                        members=[
                            {"source_object_key": "learner-1", "email": "l1@example.test"},
                            {"source_object_key": "learner-2", "email": "l2@example.test"},
                        ],
                    )
                except BaseException as exc:
                    errors.append(exc)

            t1 = threading.Thread(target=_submit_in_thread, args=(1,))
            t2 = threading.Thread(target=_submit_in_thread, args=(2,))
            t1.start()
            t2.start()
            t1.join(timeout=5)
            t2.join(timeout=5)
            self.assertEqual(errors, [])

            # 2. Verify both durable coursework.deadline_reminder jobs succeed on Attempt 1
            # through run_intent when CloudFront cuts each POST with HTTP 504.
            for intent in intents:
                outcome = run_intent(intent.id)
                self.assertEqual(outcome, "succeeded")
                intent.refresh_from_db()
                self.assertEqual(intent.status, JobIntent.Status.SUCCEEDED)
                self.assertEqual(intent.attempts, 1)
                self.assertEqual(intent.last_error, "")

        self.assertEqual(RelayRequestFailure.objects.count(), 0)
        self.assertIn(hw_b.slug, "module3")

    def test_unrecovered_cloudfront_504_stamps_specific_job_error_code(self) -> None:
        from community_base.jobs.runner import run_intent

        from core.models import RelayRequestFailure
        from course_management import relay_campaigns

        self.homework()
        self.enroll("pending")
        intent = self.queue(DeadlineStage.HOMEWORK)

        class _AlwaysDroppedAtEdgeSession:
            def request(self, method: str, _url: str, **_kwargs: Any) -> Any:
                if method == "POST":
                    cf_body = b"<html>504 Gateway Timeout</html>"
                    return SimpleNamespace(
                        status_code=504,
                        content=cf_body,
                        text=cf_body.decode(),
                        headers={"x-cache": "Error from cloudfront"},
                        json=lambda: (_ for _ in ()).throw(ValueError("not json")),
                    )
                return SimpleNamespace(
                    status_code=404,
                    content=b'{"error":{"code":"validation_error"}}',
                    text='{"error":{"code":"validation_error"}}',
                    headers={},
                    json=lambda: {"error": {"code": "validation_error"}},
                )

        with (
            self.settings(
                COMMUNITY_BASE={
                    **settings.COMMUNITY_BASE,
                    "COURSEWORK_DEADLINE_START_AT": "2026-12-10T00:00:00Z",
                    "RELAY_BASE_URL": "https://relay.example.invalid",
                    "RELAY_API_KEY": "test-key",
                }
            ),
            patch(
                "course_management.relay_campaigns.requests.request",
                side_effect=_AlwaysDroppedAtEdgeSession().request,
            ),
            patch.object(relay_campaigns, "_sleep", return_value=None),
        ):
            outcome = run_intent(intent.id)

        self.assertEqual(outcome, "failed")
        intent.refresh_from_db()
        self.assertEqual(intent.status, JobIntent.Status.FAILED)
        self.assertEqual(intent.last_error, "relay_gateway_timeout")
        self.assertEqual(RelayRequestFailure.objects.count(), 1)
        failure = RelayRequestFailure.objects.get()
        self.assertEqual(failure.status, 504)
        self.assertIn("Error from cloudfront", failure.detail)
