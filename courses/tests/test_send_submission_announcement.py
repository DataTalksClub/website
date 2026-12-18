"""send_submission_announcement: one notice per address to the named items' submitters."""

from __future__ import annotations

import tempfile
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from accounts.models import User
from courses.models import Cohort, Enrollment, Homework, Project, ProjectSubmission, Submission

SUBMIT = "courses.management.commands.send_submission_announcement.submit_transient_list"
READBACK = "courses.management.commands.send_submission_announcement.get_transient_batch"
KEY = "score-correction:ml-zoomcamp-2026:20261218"


class SendSubmissionAnnouncementTests(TestCase):
    def setUp(self):
        self.cohort = Cohort.objects.create(
            slug="ml-zoomcamp-2026", title="ML Zoomcamp 2026", description="Machine learning"
        )
        now = timezone.now()
        self.hw08 = Homework.objects.create(
            course=self.cohort, slug="hw08", title="Homework 8", due_date=now - timedelta(days=9)
        )
        self.hw09 = Homework.objects.create(
            course=self.cohort, slug="hw09", title="Homework 9", due_date=now - timedelta(days=5)
        )
        self.other = Homework.objects.create(
            course=self.cohort, slug="hw10", title="Homework 10", due_date=now - timedelta(days=2)
        )
        self.midterm = Project.objects.create(
            course=self.cohort,
            slug="midterm",
            title="Midterm Project",
            submission_due_date=now - timedelta(days=30),
            peer_review_due_date=now - timedelta(days=20),
        )
        self.both = self._user("both@example.com", first_name="Ada")
        self._homework(self.both, self.hw08)
        self._homework(self.both, self.hw09)
        self._project(self.both)
        self.project_only = self._user("project-only@example.com")
        self._project(self.project_only)
        opted_out = self._user("opted-out@example.com")
        opted_out.email_submission_confirmations = False
        opted_out.save(update_fields=["email_submission_confirmations"])
        self._homework(opted_out, self.hw08)
        inactive = self._user("inactive@example.com")
        inactive.is_active = False
        inactive.save(update_fields=["is_active"])
        self._homework(inactive, self.hw09)
        self._homework(self._user("other-item@example.com"), self.other)
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as handle:
            handle.write("We published the scores late.\n\nSorry for the confusion.\n")
        self.body_file = handle.name

    def _user(self, email, first_name=""):
        user = User.objects.create_user(username=email, email=email, password="test")
        user.first_name = first_name
        user.save(update_fields=["first_name"])
        Enrollment.objects.create(student=user, course=self.cohort)
        return user

    def _homework(self, user, homework):
        Submission.objects.create(
            homework=homework,
            student=user,
            enrollment=Enrollment.objects.get(student=user),
            submitted_at=timezone.now(),
        )

    def _project(self, user):
        ProjectSubmission.objects.create(
            project=self.midterm,
            student=user,
            enrollment=Enrollment.objects.get(student=user),
            submitted_at=timezone.now(),
        )

    def _call(self, *extra):
        out = StringIO()
        call_command(
            "send_submission_announcement",
            "--cohort=ml-zoomcamp-2026",
            "--homework=hw08",
            "--homework=hw09",
            "--project=midterm",
            "--subject=Late scores",
            f"--body-file={self.body_file}",
            "--list-key=score-correction-ml-zoomcamp-2026",
            f"--idempotency-key={KEY}",
            *extra,
            stdout=out,
        )
        return out.getvalue()

    def test_dry_run_counts_each_address_once_and_submits_nothing(self):
        with patch(SUBMIT) as submit:
            output = self._call()
        submit.assert_not_called()
        self.assertIn("recipients (one per address): 2", output)
        self.assertIn("dry-run", output)
        self.assertNotIn("@", output)

    def test_send_submits_one_batch_under_the_score_mail_recipient_rule(self):
        with patch(SUBMIT, return_value={"created_count": 2, "enqueued_count": 2}) as submit:
            output = self._call("--send", "--template-version=3")
        submit.assert_called_once()
        kwargs = submit.call_args.kwargs
        self.assertEqual(kwargs["template_key"], "service_announcement")
        self.assertEqual(kwargs["category"], "submission-results")
        self.assertEqual(kwargs["idempotency_key"], KEY)
        self.assertEqual(kwargs["list_key"], "score-correction-ml-zoomcamp-2026")
        self.assertEqual(kwargs["template_version"], 3)
        self.assertEqual(kwargs["context"]["subject"], "Late scores")
        self.assertEqual(
            kwargs["context"]["body"], "We published the scores late.\n\nSorry for the confusion."
        )
        self.assertTrue(kwargs["context"]["site_name"])
        self.assertEqual(
            kwargs["members"],
            [
                {
                    "source_object_key": f"user-{self.both.pk}",
                    "email": "both@example.com",
                    "metadata": {"user_name": "Ada"},
                },
                {
                    "source_object_key": f"user-{self.project_only.pk}",
                    "email": "project-only@example.com",
                    "metadata": {"user_name": "there"},
                },
            ],
        )
        self.assertIn("enqueued_count: 2", output)
        self.assertNotIn("@", output)

    def test_only_email_replaces_the_audience_and_uses_a_separate_key(self):
        with patch(SUBMIT, return_value={"created_count": 1}) as submit:
            self._call("--send", "--only-email=Operator@Example.com")
        kwargs = submit.call_args.kwargs
        self.assertEqual(kwargs["idempotency_key"], f"{KEY}:test")
        self.assertEqual(
            [member["email"] for member in kwargs["members"]], ["operator@example.com"]
        )

    def test_only_email_without_send_submits_nothing(self):
        with patch(SUBMIT) as submit:
            output = self._call("--only-email=operator@example.com")
        submit.assert_not_called()
        self.assertIn("test recipient only: 1", output)

    def test_an_unknown_item_stops_before_anything_is_submitted(self):
        with patch(SUBMIT) as submit, self.assertRaises(CommandError):
            call_command(
                "send_submission_announcement",
                "--cohort=ml-zoomcamp-2026",
                "--homework=hw99",
                "--send",
                stdout=StringIO(),
            )
        submit.assert_not_called()

    def test_send_needs_the_subject_body_and_keys(self):
        with patch(SUBMIT) as submit, self.assertRaises(CommandError):
            call_command(
                "send_submission_announcement",
                "--cohort=ml-zoomcamp-2026",
                "--homework=hw08",
                "--send",
                stdout=StringIO(),
            )
        submit.assert_not_called()

    def test_verify_prints_relay_counts_only(self):
        batch = {
            "idempotency_key": KEY,
            "message_count": 2,
            "pending_count": 0,
            "status_counts": {"sent": 1, "skipped": 1},
            "skip_reasons": {"category_disabled": 1},
        }
        with patch(READBACK, return_value=batch) as readback:
            output = self._call("--verify")
        readback.assert_called_once_with(KEY)
        self.assertIn("message_count: 2", output)
        self.assertIn("status_counts: {'sent': 1, 'skipped': 1}", output)
