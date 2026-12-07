"""recover_failed_registrations: complete failed confirms and mail each person once."""

from __future__ import annotations

import os
import tempfile
from io import StringIO

from community_base.mail.models import EmailDelivery
from django.core.management import call_command
from django.test import TestCase

from courses.models import CourseRegistration
from courses.models.pending_registration import PendingCourseRegistration
from courses.services.registration_flow import (
    complete_pending_registration,
    start_pending_registration,
)
from courses.tests.test_registration_flow import RegistrationFlowBase


def _pending(campaign, email):
    return start_pending_registration(
        campaign,
        email=email,
        cleaned_data={
            "name": "Some Person",
            "country": "Germany",
            "role": CourseRegistration.Role.DATA_ENGINEER,
            "accepted_newsletter": False,
        },
    )


class SendRegisteredFlagTests(RegistrationFlowBase):
    def test_default_sends_registered_mail_and_flag_suppresses_it(self):
        a = _pending(self.campaign, "a.person@example.com")
        b = _pending(self.campaign, "b.person@example.com")
        with self.captureOnCommitCallbacks(execute=True):
            complete_pending_registration(a)
            complete_pending_registration(b, send_registered=False)
        self.assertTrue(
            EmailDelivery.objects.filter(
                template_key="course-registered", recipient_email="a.person@example.com"
            ).exists()
        )
        self.assertFalse(
            EmailDelivery.objects.filter(
                template_key="course-registered", recipient_email="b.person@example.com"
            ).exists()
        )
        self.assertTrue(
            CourseRegistration.objects.filter(email_normalized="b.person@example.com").exists()
        )


class RecoverCommandTests(RegistrationFlowBase):
    def _tokens_file(self, tokens):
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as handle:
            handle.write("\n".join(tokens) + "\n")
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    def _issue(self, email):
        from django.utils import timezone

        from courses.models.pending_registration import PendingCourseRegistration
        from courses.services import registration_flow as flow

        pending = PendingCourseRegistration(
            campaign=self.campaign, email=email, email_normalized=email
        )
        pending.payload = {"name": "Some Person", "accepted_newsletter": False}
        token = flow._issue_pending_token(pending, timezone.now())
        pending.save()
        return token

    def _run(self, tokens, *args):
        out = StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command(
                "recover_failed_registrations",
                *args,
                tokens_file=self._tokens_file(tokens),
                stdout=out,
            )
        return out.getvalue()

    def test_dry_run_changes_nothing(self):
        token = self._issue("one@example.com")
        output = self._run([token])
        self.assertIn("DRY-RUN", output)
        self.assertIn("eligible=1", output)
        self.assertFalse(CourseRegistration.objects.exists())
        self.assertFalse(
            EmailDelivery.objects.filter(template_key="course-registration-recovered").exists()
        )

    def test_apply_registers_mails_once_dedupes_and_skips(self):
        t1 = self._issue("one@example.com")
        t2 = self._issue("two@example.com")
        # someone who registered by another route after their confirm failed
        earlier = self._issue("done@example.com")
        with self.captureOnCommitCallbacks(execute=True):
            complete_pending_registration(
                PendingCourseRegistration.objects.get(email_normalized="done@example.com")
            )
        del earlier
        again = self._issue("done@example.com")
        output = self._run([t1, t1, t2, again, "no-such-token"], "--apply", "--verify")
        self.assertIn("completed=2", output)
        self.assertIn("mailed=2", output)
        self.assertIn("skipped_already_registered=1", output)
        self.assertIn("skipped_unknown_token=1", output)
        self.assertIn("VERIFY processed=2 completed_with_registration=2", output)
        deliveries = EmailDelivery.objects.filter(template_key="course-registration-recovered")
        self.assertEqual(deliveries.filter(recipient_email="one@example.com").count(), 1)
        self.assertEqual(deliveries.filter(recipient_email="two@example.com").count(), 1)
        self.assertFalse(deliveries.filter(recipient_email="done@example.com").exists())
        self.assertFalse(
            EmailDelivery.objects.filter(
                template_key="course-registered",
                recipient_email__in=["one@example.com", "two@example.com"],
            ).exists(),
            "the normal registered mail must be suppressed",
        )
        before = deliveries.count()
        self._run([t1, t2], "--apply")
        self.assertEqual(
            EmailDelivery.objects.filter(template_key="course-registration-recovered").count(),
            before,
        )

    def test_no_mail_flag_and_sample_goes_only_to_given_address(self):
        token = self._issue("three@example.com")
        self._run([token], "--apply", "--no-mail")
        self.assertTrue(
            CourseRegistration.objects.filter(email_normalized="three@example.com").exists()
        )
        self.assertFalse(
            EmailDelivery.objects.filter(template_key="course-registration-recovered").exists()
        )
        out = StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command(
                "recover_failed_registrations", send_sample_to="dev@example.org", stdout=out
            )
        recipients = list(
            EmailDelivery.objects.filter(template_key="course-registration-recovered").values_list(
                "recipient_email", flat=True
            )
        )
        self.assertEqual(recipients, ["dev@example.org"])


class TemplateTests(TestCase):
    def test_template_file_has_both_variants(self):
        from pathlib import Path

        text = (
            Path(__file__).resolve().parents[2] / "email_templates/course-registration-recovered.md"
        ).read_text()
        self.assertIn("requires_approval", text)
        self.assertIn("Sorry for the inconvenience", text)
        self.assertIn("{{ course_url }}", text)
