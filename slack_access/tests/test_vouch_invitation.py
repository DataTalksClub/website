"""Automatic approval and explicit renewal of an unused vouch invitation."""

from datetime import timedelta
from unittest.mock import patch

from allauth.account.models import EmailAddress
from django.core.exceptions import PermissionDenied
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.studio_test_support import authenticated_studio_client
from slack_access import services
from slack_access.models import DTC_INVITE_LIFETIME, Application, Decision

from .test_invite import ENV_URL, Base


@override_settings(SLACK_INVITE_URL=ENV_URL)
class VouchInvitationTests(Base):
    def vouch(self, application):
        return services.vouch(self.sponsor_user, application.vouch_key)

    def expire(self, application):
        Application.objects.filter(pk=application.pk).update(
            redirect_issued_at=timezone.now() - DTC_INVITE_LIFETIME
        )

    def test_first_explicit_vouch_delivers_one_account_bound_single_use_invite(self):
        application = self.apply(sponsor=False)
        url = reverse("slack-access:vouch", args=[application.vouch_key])
        self.client.force_login(self.sponsor_user)
        self.assertContains(
            self.client.post(url, {"acknowledge": "on"}),
            "The applicant's invitation was issued.",
        )
        self.assertContains(
            self.client.post(url, {"acknowledge": "on"}),
            "This vouching link is no longer valid.",
        )
        application.refresh_from_db()
        self.assertIsNone(application.vouch_key)
        self.assertEqual(application.state, Application.State.APPROVED)
        self.assertEqual(application.approval_source, Application.VOUCH_APPROVAL)
        self.assertEqual(application.approved_by, self.sponsor_user)
        self.assertEqual(
            application.invite_expires_at - application.redirect_issued_at, timedelta(hours=24)
        )
        self.assertEqual(self.deliveries().get().recipient_user, self.applicant)
        redeem = reverse("slack-access:redeem", args=[self.token()])
        self.assertEqual(self.client.post(redeem).status_code, 403)
        self.client.force_login(self.applicant)
        self.assertEqual(self.client.get(redeem).status_code, 200)
        self.assertStaysOnSite(self.client.post(redeem))
        application.refresh_from_db()
        self.assertTrue(application.invite_review_requested)
        services.observe_join("UVOUCHJOIN", email=self.applicant.email, joined_at=timezone.now())
        self.assertEqual(self.client.post(redeem).status_code, 403)
        self.assertEqual(self.deliveries().count(), 1)

    def test_expired_invite_requires_one_manual_request_then_studio_approval(self):
        application = self.vouch(self.apply(sponsor=False))
        url = reverse("slack-access:application")
        old = reverse("slack-access:redeem", args=[self.token()])
        self.client.force_login(self.applicant)
        self.assertEqual(self.client.post(url, {"action": "manual_renewal"}).status_code, 403)
        self.expire(application)
        self.assertContains(self.client.get(url), "Request manual addition")
        self.assertEqual(self.client.post(old).status_code, 403)
        self.assertEqual(self.client.post(url, {"action": "reissue"}).status_code, 403)
        with self.assertRaises(PermissionDenied):
            services.review(self.staff, application.pk, approve=True)
        for _ in range(2):
            self.assertEqual(self.client.post(url, {"action": "manual_renewal"}).status_code, 302)
        with self.assertRaises(services.VouchUnavailable):
            self.vouch(application)
        self.assertEqual(self.deliveries().count(), 1)
        self.assertEqual(Decision.objects.filter(action="request_vouch_renewal").count(), 1)
        self.assertContains(
            self.client.get(url), "Your request for manual addition is awaiting review"
        )
        self.approve_in_studio(application)
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.APPROVED)
        self.assertEqual(application.approval_source, Application.VOUCH_RENEWAL)
        self.assertEqual(application.sponsor, self.sponsor)
        self.assertEqual(self.deliveries().count(), 2)
        self.assertEqual(self.client.post(old).status_code, 403)
        self.expire(application)
        self.assertEqual(self.client.post(url, {"action": "manual_renewal"}).status_code, 403)
        self.assertEqual(self.client.post(url, {"action": "reissue"}).status_code, 403)

    def test_confirmed_invite_is_one_invitation_request_until_join(self):
        application = self.vouch(self.apply(sponsor=False))
        redeem = reverse("slack-access:redeem", args=[self.token()])
        self.client.force_login(self.applicant)
        self.assertStaysOnSite(self.client.post(redeem))
        application.refresh_from_db()
        consumed_at = application.redirect_consumed_at
        self.assertIsNotNone(consumed_at)
        digest = application.redirect_digest
        url = reverse("slack-access:application")
        # The confirmation opened the request: nothing is left to ask for.
        self.assertTrue(application.invite_review_requested)
        self.assertNotContains(self.client.get(url), "Request manual addition")
        for _ in range(2):
            self.assertEqual(
                self.client.post(url, {"action": "request_invite_review"}).status_code, 302
            )
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.APPROVED)
        self.assertEqual(application.redirect_consumed_at, consumed_at)
        self.assertEqual(application.redirect_digest, digest)
        self.assertEqual(application.sponsor, self.sponsor)
        self.assertTrue(application.invite_review_requested)
        status = self.client.get(url)
        self.assertContains(status, "Your Slack invitation is on its way")
        self.assertContains(status, self.applicant.email)
        self.assertNotContains(status, "Send my Slack invitation")
        self.assertNotContains(status, 'value="request_invite_review"')
        self.assertNotContains(status, 'value="redeem"')
        self.assertEqual(
            Decision.objects.filter(
                action="request_invite_review", created_at__gte=consumed_at
            ).count(),
            1,
        )
        self.assertEqual(self.deliveries().count(), 1)
        # Another confirmation is allowed and leaves the one request open.
        self.assertStaysOnSite(self.client.post(redeem))
        application.refresh_from_db()
        self.assertEqual(application.redirect_consumed_at, consumed_at)
        self.assertTrue(application.invite_review_requested)
        self.assertEqual(Decision.objects.filter(action="request_invite_review").count(), 1)
        self.assertEqual(Decision.objects.filter(action="redeem").count(), 1)
        studio = authenticated_studio_client(self.staff)
        queue = studio.get(reverse("studio:slack-review"))
        self.assertContains(queue, str(application.public_id))
        self.assertContains(queue, "Invite review requested")
        self.assertNotContains(queue, 'name="action" value="approve"')
        self.assertNotContains(queue, 'name="action" value="reject"')
        Application.objects.filter(pk=application.pk).update(joined_at=timezone.now())
        queue = studio.get(reverse("studio:slack-review"))
        self.assertNotContains(queue, str(application.public_id))

    def test_invite_review_request_is_refused_for_unused_and_banned_applications(self):
        application = self.vouch(self.apply(sponsor=False))
        url = reverse("slack-access:application")
        self.client.force_login(self.applicant)
        self.assertEqual(
            self.client.post(url, {"action": "request_invite_review"}).status_code, 403
        )
        self.assertFalse(Decision.objects.filter(action="request_invite_review").exists())
        redeem = reverse("slack-access:redeem", args=[self.token()])
        self.assertStaysOnSite(self.client.post(redeem))
        # The confirmation's own request is the only one: a ban refuses another
        # and closes the one that was open.
        self.assertEqual(Decision.objects.filter(action="request_invite_review").count(), 1)
        Application.objects.filter(pk=application.pk).update(state=Application.State.BANNED)
        self.assertEqual(
            self.client.post(url, {"action": "request_invite_review"}).status_code, 403
        )
        self.assertEqual(self.client.post(redeem).status_code, 403)
        self.assertEqual(Decision.objects.filter(action="request_invite_review").count(), 1)
        application.refresh_from_db()
        self.assertFalse(application.invite_review_requested)

    def approve_in_studio(self, application):
        studio = authenticated_studio_client(self.staff)
        queue = studio.get(reverse("studio:slack-review"))
        self.assertContains(queue, "Manual addition requested.", count=1)
        result = studio.post(
            reverse("studio:slack-review-action"),
            {
                "application_id": str(application.public_id),
                "action": "approve",
                "expected_state": "pending",
                "idempotency_key": "synthetic-renewal",
            },
        )
        self.assertEqual(result.status_code, 302)

    def test_existing_sponsored_request_keeps_its_staff_review(self):
        application = self.apply()
        self.assertIsNone(application.vouch_key)
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.PENDING)
        self.assertEqual(self.deliveries().count(), 0)
        self.assertEqual(
            services.review(self.staff, application.pk, approve=True).state, "approved"
        )

    def test_observed_join_blocks_a_first_invite_and_a_pending_renewal(self):
        application = self.apply(sponsor=False)
        row = Application.objects.filter(pk=application.pk)
        row.update(joined_at=timezone.now())
        with self.assertRaises(PermissionDenied):
            self.vouch(application)
        row.update(joined_at=None)
        application = self.vouch(application)
        self.expire(application)
        services.request_manual_renewal(self.applicant)
        row.update(joined_at=timezone.now())
        with self.assertRaises(PermissionDenied):
            services.review(self.staff, application.pk, approve=True)
        self.assertEqual(self.deliveries().count(), 1)

    def test_unverified_applicant_and_failed_delivery_leave_no_new_vouch(self):
        application = self.apply(sponsor=False)
        verified = EmailAddress.objects.filter(user=self.applicant)
        verified.update(verified=False)
        with self.assertRaises(PermissionDenied):
            self.vouch(application)
        verified.update(verified=True)
        with (
            patch("slack_access.services.issue_invite", side_effect=ValueError("test rollback")),
            self.assertRaisesMessage(ValueError, "test rollback"),
        ):
            self.vouch(application)
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.PENDING)
        self.assertIsNone(application.sponsor_id)
        self.assertFalse(Decision.objects.filter(action="vouch").exists())
        self.assertEqual(self.deliveries().count(), 0)
