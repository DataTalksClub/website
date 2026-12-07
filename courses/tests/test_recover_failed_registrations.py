"""Tests for ``manage.py recover_failed_registrations``."""

from __future__ import annotations

import tempfile
from datetime import date, timedelta
from io import StringIO
from pathlib import Path
from unittest import mock

from community_base.mail.models import EmailDelivery
from django.core.management import CommandError, call_command
from django.test import TestCase
from django.utils import timezone

from courses.models.cohort import Cohort, Course, CourseRegistration, RegistrationCampaign
from courses.models.pending_registration import PendingCourseRegistration
from courses.services.registration_flow import (
    _issue_pending_token,
    _token_hash,
    complete_pending_registration,
    start_pending_registration,
)


class RecoverFailedRegistrationsCommandTests(TestCase):
    def setUp(self):
        self.course_family = Course.objects.create(
            slug="de-zoomcamp",
            title="Data Engineering Zoomcamp",
        )
        self.cohort = Cohort.objects.create(
            course=self.course_family,
            slug="de-zoomcamp-2027",
            title="Data Engineering Zoomcamp 2027",
            description="x",
            year=2027,
            start_date=date(2027, 1, 15),
        )
        self.campaign = RegistrationCampaign.objects.create(
            slug="de-zoomcamp",
            title="Data Engineering Zoomcamp",
            is_active=True,
            current_course=self.cohort,
        )

    def _make_pending(
        self,
        email: str,
        *,
        name: str = "Test Learner",
        campaign: RegistrationCampaign | None = None,
        expired: bool = False,
    ):
        target_campaign = campaign or self.campaign
        pending = start_pending_registration(
            target_campaign,
            email=email,
            cleaned_data={
                "name": name,
                "country": "Germany",
                "role": CourseRegistration.Role.DATA_ENGINEER,
                "accepted_newsletter": True,
            },
        )
        token = _issue_pending_token(pending, timezone.now())
        if expired:
            pending.expires_at = timezone.now() - timedelta(minutes=1)
        pending.save()
        return pending, token

    def _write_tokens_file(self, tokens: list[str]) -> str:
        handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, suffix=".txt")
        self.addCleanup(lambda: Path(handle.name).unlink(missing_ok=True))
        handle.write("\n".join(tokens) + "\n")
        handle.close()
        return handle.name

    def _run_command(self, *args: str) -> str:
        out = StringIO()
        call_command("recover_failed_registrations", *args, stdout=out)
        return out.getvalue()

    def test_dry_run_is_default_and_prints_no_pii(self):
        _, token = self._make_pending("alice.pii@example.com", name="Alice SecretName")
        tokens_file = self._write_tokens_file([token])

        output = self._run_command("--tokens-file", tokens_file)

        self.assertIn("Mode: dry-run", output)
        self.assertIn("Usable: 1", output)
        self.assertIn("Completed: 0", output)
        self.assertIn("Mailed: 0", output)
        self.assertNotIn(token, output)
        self.assertNotIn("alice.pii@example.com", output)
        self.assertNotIn("Alice SecretName", output)
        self.assertEqual(CourseRegistration.objects.count(), 0)
        self.assertEqual(EmailDelivery.objects.count(), 0)

    def test_apply_completes_once_mails_once_and_second_run_sends_nothing(self):
        approval_family = Course.objects.create(
            slug="ai-bootcamp",
            title="AI Bootcamp",
        )
        approval_cohort = Cohort.objects.create(
            course=approval_family,
            slug="ai-bootcamp-2027",
            title="AI Bootcamp 2027",
            description="x",
            year=2027,
        )
        approval_campaign = RegistrationCampaign.objects.create(
            slug="ai-bootcamp",
            title="AI Bootcamp",
            is_active=True,
            requires_approval=True,
            current_course=approval_cohort,
        )
        pending1, token1 = self._make_pending("bob@example.com", name="Bob Example")
        pending2, token2 = self._make_pending(
            "carol@example.com", name="Carol Example", campaign=approval_campaign
        )
        tokens_file = self._write_tokens_file([token1, token2])

        with (
            mock.patch("courses.services.registration_flow.queue_registration_contacts") as contacts,
            self.captureOnCommitCallbacks(execute=True),
        ):
            first_output = self._run_command("--tokens-file", tokens_file, "--apply")

        self.assertIn("Mode: apply", first_output)
        self.assertIn("Usable: 2", first_output)
        self.assertIn("Completed: 2", first_output)
        self.assertIn("Mailed: 2", first_output)
        self.assertNotIn("bob@example.com", first_output)
        self.assertNotIn("carol@example.com", first_output)
        self.assertNotIn(token1, first_output)
        self.assertNotIn(token2, first_output)

        pending1.refresh_from_db()
        pending2.refresh_from_db()
        self.assertIsNotNone(pending1.completed_at)
        self.assertIsNotNone(pending2.completed_at)
        self.assertEqual(CourseRegistration.objects.count(), 2)
        self.assertEqual(contacts.call_count, 2)

        self.assertFalse(EmailDelivery.objects.filter(template_key="course-registered").exists())
        recovered = EmailDelivery.objects.filter(template_key="course-registration-recovered")
        self.assertEqual(recovered.count(), 2)
        self.assertEqual(
            set(recovered.values_list("recipient_email", flat=True)),
            {"bob@example.com", "carol@example.com"},
        )

        second_output = self._run_command("--tokens-file", tokens_file, "--apply")
        self.assertIn("Usable: 0", second_output)
        self.assertIn("Completed: 0", second_output)
        self.assertIn("Mailed: 0", second_output)
        self.assertIn("Skipped (already completed): 2", second_output)
        self.assertEqual(EmailDelivery.objects.count(), 2)

    def test_dedupes_duplicate_tokens_and_duplicate_person(self):
        _, token1 = self._make_pending("dup.person@example.com", name="Dup Person")
        token2 = "second-token-for-dup-person"
        PendingCourseRegistration.objects.create(
            campaign=self.campaign,
            email="dup.person@example.com",
            email_normalized="dup.person@example.com",
            token_hash=_token_hash(token2),
            payload={
                "name": "Dup Person",
                "country": "Germany",
                "role": CourseRegistration.Role.DATA_ENGINEER,
                "accepted_newsletter": True,
            },
            expires_at=timezone.now() + timedelta(days=7),
        )
        tokens_file = self._write_tokens_file([token1, token1, token2])

        dry_output = self._run_command("--tokens-file", tokens_file)
        self.assertIn("Tokens read: 3", dry_output)
        self.assertIn("Unique tokens: 2", dry_output)
        self.assertIn("Usable: 1", dry_output)
        self.assertIn("Skipped (duplicate token): 1", dry_output)
        self.assertIn("Skipped (duplicate person): 1", dry_output)

        apply_output = self._run_command("--tokens-file", tokens_file, "--apply")
        self.assertIn("Completed: 1", apply_output)
        self.assertIn("Mailed: 1", apply_output)
        self.assertIn("Skipped (duplicate token): 1", apply_output)
        self.assertIn("Skipped (duplicate person): 1", apply_output)
        self.assertEqual(CourseRegistration.objects.count(), 1)
        self.assertEqual(
            EmailDelivery.objects.filter(template_key="course-registration-recovered").count(), 1
        )

    def test_skips_expired_inactive_missing_and_already_registered(self):
        inactive_campaign = RegistrationCampaign.objects.create(
            slug="old-campaign",
            title="Old Campaign",
            is_active=False,
        )
        _, inactive_token = self._make_pending("inactive@example.com", campaign=inactive_campaign)

        already_pending, _ = self._make_pending("already@example.com")
        complete_pending_registration(already_pending, send_registered=False)
        EmailDelivery.objects.all().delete()
        _, second_for_already_token = self._make_pending("already@example.com")
        _, expired_token = self._make_pending("expired@example.com", expired=True)

        tokens_file = self._write_tokens_file(
            [expired_token, inactive_token, "nonexistent-token", second_for_already_token]
        )

        output = self._run_command("--tokens-file", tokens_file, "--apply")
        self.assertIn("Usable: 0", output)
        self.assertIn("Completed: 0", output)
        self.assertIn("Mailed: 0", output)
        self.assertIn("Skipped (expired): 1", output)
        self.assertIn("Skipped (inactive campaign): 1", output)
        self.assertIn("Skipped (not found): 1", output)
        self.assertIn("Skipped (already registered): 1", output)
        self.assertEqual(EmailDelivery.objects.count(), 0)

    def test_no_mail_completes_without_sending_mail(self):
        _, token = self._make_pending("nomail@example.com")
        tokens_file = self._write_tokens_file([token])

        output = self._run_command("--tokens-file", tokens_file, "--apply", "--no-mail")
        self.assertIn("Completed: 1", output)
        self.assertIn("Mailed: 0", output)
        self.assertEqual(CourseRegistration.objects.count(), 1)
        self.assertEqual(EmailDelivery.objects.count(), 0)

    def test_send_sample_to_sends_one_mail_without_completing_pending(self):
        pending, token = self._make_pending("real.user@example.com")
        tokens_file = self._write_tokens_file([token])

        output = self._run_command(
            "--tokens-file", tokens_file, "--send-sample-to", "operator@example.com"
        )
        self.assertIn("Sample sent: 1", output)
        self.assertNotIn("operator@example.com", output)
        self.assertNotIn("real.user@example.com", output)
        pending.refresh_from_db()
        self.assertIsNone(pending.completed_at)
        self.assertEqual(CourseRegistration.objects.count(), 0)
        self.assertEqual(
            EmailDelivery.objects.filter(
                template_key="course-registration-recovered",
                recipient_email="operator@example.com",
            ).count(),
            1,
        )

        with self.assertRaises(CommandError):
            self._run_command(
                "--tokens-file", tokens_file, "--apply", "--send-sample-to", "operator@example.com"
            )
