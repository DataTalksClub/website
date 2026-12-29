"""Verify moderator decisions with synthetic applicants and durable mail jobs."""

from datetime import timedelta
from unittest.mock import patch

from community_base.mail import jobs as mail_jobs
from community_base.mail.models import EmailDelivery
from community_base.mail.relay import RelayMailClient
from community_base.testing import FakeRelay
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.studio_test_support import authenticated_studio_client
from slack_access import services
from slack_access.decision_delivery import PURPOSE
from slack_access.models import Application, Decision, LinkedInEvidence, Membership

from .test_invite import Base

POST = "https://www.linkedin.com/posts/synthetic-member_dtc-activity-7100000000000000000"


class ModeratorMailTests(Base):
    def _mail(self):
        return EmailDelivery.objects.filter(recipient_user=self.applicant)

    def _assert_outcome(
        self, application, state, action, details, *, request_route="slack-access:application"
    ):
        application.refresh_from_db()
        self.assertEqual(application.state, state)
        decision = Decision.objects.get(application=application, action=action)
        delivery = self._mail().get(purpose=PURPOSE, idempotency_key=f"{PURPOSE}:{decision.pk}")
        self.assertEqual(delivery.recipient_email, self.applicant.email)
        self.assertEqual(delivery.job.payload, {"delivery_id": str(delivery.pk)})
        self.assertIn(details, delivery.context_data["details"])
        self.assertTrue(delivery.context_data["request_url"].endswith(reverse(request_route)))
        self.assertNotIn("invite_url", delivery.context_data)
        return delivery

    def test_submit_open_verify_and_approve(self):
        application = self.apply(sponsor=False)
        services.submit_linkedin(self.applicant, post_url=POST)
        self.client.force_login(self.applicant)
        self.assertContains(
            self.client.get(reverse("slack-access:application")), "Awaiting approval"
        )
        services.review_linkedin(self.staff, application.pk, outcome="verify", confirmed=True)
        self.assertFalse(self._mail().exists())
        services.review(self.staff, application.pk, approve=True)
        with self.assertRaises(PermissionDenied):
            services.review(self.staff, application.pk, approve=True)
        delivery = self._mail().get()
        self.assertEqual(delivery.template_key, "slack-access")
        self.assertEqual(delivery.recipient_email, self.applicant.email)
        self.assertContains(
            self.client.get(reverse("slack-access:application")), "Your request is approved"
        )

    def test_correction_is_once_per_review_of_a_submission(self):
        application = self.apply(sponsor=False)
        for suffix in ("", "-replacement"):
            services.submit_linkedin(self.applicant, post_url=POST + suffix)
            services.review_linkedin(
                self.staff, application.pk, outcome="mismatch", issue=LinkedInEvidence.Issue.PRIVATE
            )
            services.review_linkedin(
                self.staff, application.pk, outcome="mismatch", issue=LinkedInEvidence.Issue.PRIVATE
            )
        self.assertEqual(
            Decision.objects.filter(application=application, action="linkedin_mismatch").count(),
            4,
        )
        self.assertEqual(self._mail().filter(purpose=PURPOSE).count(), 2)
        self.assertEqual(
            set(self._mail().values_list("context_data__details", flat=True)),
            {"The post is not public."},
        )
        self.client.force_login(self.applicant)
        self.assertContains(self.client.get(reverse("slack-access:application")), "Submit again")
        self.assertEqual(self._mail().count(), 2)

    def test_missing_linkedin_identity_proof_emails_the_specific_next_step(self):
        application = self.apply(sponsor=False)
        services.submit_linkedin(self.applicant, post_url=POST)
        services.review_linkedin(
            self.staff, application.pk, outcome="mismatch", issue=LinkedInEvidence.Issue.UNVERIFIED
        )
        delivery = self._assert_outcome(
            application,
            Application.State.PENDING,
            "linkedin_mismatch",
            "identity verification",
            request_route="slack-access:join-vouch",
        )
        self.assertIn("reviewed your post", delivery.context_data["details"])
        self.assertEqual(
            delivery.context_data["outcome"], "We declined your Slack application through LinkedIn"
        )
        self.assertIn("once LinkedIn verifies your identity", delivery.context_data["next_step"])
        self.assertIn("Slack member to vouch for you", delivery.context_data["next_step"])

    def test_rejection_commits_with_outbox_and_leaves_no_invite(self):
        application = self.apply(sponsor=False)
        with self.assertRaisesRegex(RuntimeError, "rollback"), transaction.atomic():
            services.review(self.staff, application.pk, approve=False)
            raise RuntimeError("rollback")
        self.assertFalse(self._mail().exists())
        self.assertFalse(Decision.objects.filter(application=application, action="reject").exists())
        services.review(self.staff, application.pk, approve=False)
        with self.assertRaises(PermissionDenied):
            services.review(self.staff, application.pk, approve=False)
        self._assert_outcome(application, Application.State.REJECTED, "reject", "requirements")
        self.assertEqual(self._mail().count(), 1)
        self.assertEqual(application.redirect_digest, "")
        self.client.force_login(self.applicant)
        self.assertContains(
            self.client.get(reverse("slack-access:application")), "Your application was declined"
        )

    def test_renewal_approval_detects_existing_membership_before_mint(self):
        application = self.apply(sponsor=False)
        services.vouch(self.sponsor_user, application.vouch_key)
        Application.objects.filter(pk=application.pk).update(
            redirect_issued_at=timezone.now() - timedelta(hours=25)
        )
        services.request_manual_renewal(self.applicant)
        self.assertEqual(self._mail().get().template_key, "slack-access")
        Membership.objects.create(user=self.applicant, slack_user_id="UDECISION01")
        services.review(self.staff, application.pk, approve=True)
        self._assert_outcome(application, Application.State.JOINED, "confirm_joined", "already")
        self.assertTrue(application.joined_at)
        self.assertEqual(application.redirect_digest, "")
        self.assertEqual(self.deliveries().count(), 1)
        self.client.force_login(self.applicant)
        self.assertContains(
            self.client.get(reverse("slack-access:application")), "You have joined Slack"
        )

    def test_existing_member_can_be_reviewed_in_studio_without_new_evidence(self):
        application = self.apply(sponsor=False)
        Membership.objects.create(user=self.applicant, slack_user_id="UDECISION02")
        studio = authenticated_studio_client(self.staff)
        self.assertContains(
            studio.get(reverse("studio:slack-review")), "Approve or confirm membership"
        )
        self.assertFalse(self._mail().exists())
        payload = {
            "application_id": str(application.public_id),
            "action": "approve",
            "expected_state": "pending",
            "idempotency_key": "synthetic-member-review",
        }
        for _attempt in range(2):
            self.assertEqual(
                studio.post(reverse("studio:slack-review-action"), payload).status_code, 302
            )
        self._assert_outcome(application, Application.State.JOINED, "confirm_joined", "already")
        self.assertEqual(self._mail().count(), 1)

    def test_replaying_the_mail_job_uses_one_relay_message(self):
        application = self.apply(sponsor=False)
        services.review(self.staff, application.pk, approve=False)
        delivery = self._mail().get()
        transport = FakeRelay()
        relay = RelayMailClient("https://relay.invalid", "relay-test-key", transport=transport)
        with (
            override_settings(COMMUNITY_BASE={**settings.COMMUNITY_BASE, "MAIL_BACKEND": "relay"}),
            patch("community_base.mail.backends.relay.configured_client", return_value=relay),
        ):
            for _attempt in range(2):
                mail_jobs.deliver(None, delivery.job.payload)
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(len(transport.messages), 1)
        self.assertEqual(list(transport.idempotency_keys), [delivery.idempotency_key])
        delivery.refresh_from_db()
        self.assertEqual(delivery.state, EmailDelivery.State.PROVIDER_ACCEPTED)

    def test_email_includes_only_the_reason_the_moderator_entered_for_the_applicant(self):
        application = self.apply(sponsor=False)
        from slack_access import request_details

        request_details.save_profile(self.applicant, {"about_me": "Private bio"})
        studio = authenticated_studio_client(self.staff)
        reason = "The submitted post did not include your request code."
        response = studio.post(
            reverse("studio:slack-review-action"),
            {
                "application_id": str(application.public_id),
                "action": "reject",
                "expected_state": "pending",
                "idempotency_key": "synthetic-decline-reason",
                "reason": reason,
            },
        )
        self.assertEqual(response.status_code, 302)
        delivery = self._assert_outcome(application, Application.State.REJECTED, "reject", reason)
        self.assertEqual(delivery.context_data["details"], reason)
        self.assertNotIn("Private bio", str(delivery.context_data))

    def test_address_changes_require_verification_before_correction(self):
        application = self.apply(sponsor=False)
        services.submit_linkedin(self.applicant, post_url=POST)
        self.applicant.email = "dev+decision-unverified@dtcdev.click"
        self.applicant.save(update_fields=["email"])
        with self.assertRaises(PermissionDenied):
            services.review_linkedin(
                self.staff, application.pk, outcome="mismatch", issue="private"
            )
        self.assertFalse(self._mail().exists())
        application.refresh_from_db()
        self.assertEqual(application.linkedin_evidence.status, LinkedInEvidence.Status.SUBMITTED)
