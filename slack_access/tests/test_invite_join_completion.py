"""Intake 62522b65: opening an invite is not a join; only the join uses it up."""

from unittest.mock import patch

from community_base.mail.models import EmailDelivery
from django.core.exceptions import PermissionDenied
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from slack_access import services
from slack_access.invitation_delivery import invite_digest
from slack_access.models import DTC_INVITE_LIFETIME, Application, Decision

from .test_invite import ENV_URL, Base


@override_settings(SLACK_INVITE_URL=ENV_URL)
class InviteEndsOnlyWithTheJoinTests(Base):
    def setUp(self):
        super().setUp()
        self.application = self.approve()
        self.token_value = self.token()
        self.email_link = reverse("slack-access:redeem", args=[self.token_value])
        self.request_page = reverse("slack-access:application")

    def fresh(self):
        return Application.objects.get(pk=self.application.pk)

    def test_a_bare_fetch_of_the_emailed_link_changes_nothing(self):
        """A mail scanner or link prefetcher: no session, no CSRF token, any method."""

        before = (self.fresh().redirect_digest, Decision.objects.count())
        for method in (self.client.get, self.client.head, self.client.post):
            response = method(self.email_link)
            self.assertEqual(response.status_code, 302)
            self.assertIn("/login", response["Location"])
        application = self.fresh()
        self.assertIsNone(application.redirect_consumed_at)
        self.assertEqual((application.redirect_digest, Decision.objects.count()), before)
        self.assertEqual(application.invite_status(), "active")

    def test_an_opened_invite_can_be_opened_again_until_the_join(self):
        self.client.force_login(self.applicant)
        first = self.client.post(self.email_link)
        self.assertEqual(first["Location"], ENV_URL)
        opened_at = self.fresh().redirect_consumed_at
        self.assertIsNotNone(opened_at)
        # The browser never reached Slack: the same link and the page still work.
        self.assertEqual(self.client.post(self.email_link)["Location"], ENV_URL)
        self.assertEqual(
            self.client.post(self.request_page, {"action": "redeem"})["Location"], ENV_URL
        )
        application = self.fresh()
        self.assertEqual(application.redirect_consumed_at, opened_at)
        self.assertEqual(application.redirect_digest, invite_digest(self.token_value))
        self.assertEqual(application.invite_status(), "active")
        self.assertEqual(application.state, Application.State.APPROVED)
        self.assertEqual(Decision.objects.filter(action="redeem").count(), 3)
        self.assertEqual(EmailDelivery.objects.filter(template_key="slack-access").count(), 1)

    def test_the_join_uses_the_invite_up_exactly_once(self):
        self.client.force_login(self.applicant)
        self.assertEqual(self.client.post(self.email_link)["Location"], ENV_URL)
        services.observe_join("UJOINED01", email=self.applicant.email, joined_at=timezone.now())
        application = self.fresh()
        self.assertEqual(application.state, Application.State.JOINED)
        self.assertEqual(application.redirect_digest, "")
        self.assertEqual(self.client.post(self.email_link).status_code, 403)
        self.assertEqual(self.client.post(self.request_page, {"action": "redeem"}).status_code, 403)
        with self.assertRaises(PermissionDenied):
            services.redeem(self.applicant, self.token_value)
        self.assertContains(self.client.get(self.request_page), "You have joined Slack")

    def test_the_invite_stays_bound_to_its_account(self):
        self.client.force_login(self.applicant)
        self.client.post(self.email_link)
        self.client.force_login(self.sponsor_user)
        self.assertEqual(self.client.post(self.email_link).status_code, 403)
        with self.assertRaises(PermissionDenied):
            services.redeem(self.staff, self.token_value)

    def test_an_opened_invite_still_expires_after_24_hours(self):
        self.client.force_login(self.applicant)
        self.client.post(self.email_link)
        issued = self.fresh().redirect_issued_at
        with patch("django.utils.timezone.now", return_value=issued + DTC_INVITE_LIFETIME):
            self.assertEqual(self.fresh().invite_status(), "used")
            with self.assertRaises(PermissionDenied):
                services.redeem(self.applicant, self.token_value)
            with self.assertRaises(PermissionDenied):
                services.redeem_current(self.applicant)
            page = self.client.get(self.request_page)
        self.assertContains(page, "Your invitation was opened and no longer works.")
        self.assertContains(page, 'value="request_invite_review"')
        self.assertNotContains(page, 'value="redeem"')

    def test_request_page_offers_another_try_and_one_manual_request(self):
        self.client.force_login(self.applicant)
        self.assertContains(self.client.get(self.request_page), "Your invitation is ready")
        self.client.post(self.request_page, {"action": "redeem"})
        page = self.client.get(self.request_page)
        self.assertContains(page, "Your invitation still works")
        self.assertContains(page, 'value="redeem"')
        self.assertContains(page, 'value="request_invite_review"')
        self.assertEqual(
            self.client.post(self.request_page, {"action": "request_invite_review"}).status_code,
            302,
        )
        # Trying again keeps the request open: it belongs to the first opening.
        self.assertEqual(self.client.post(self.email_link)["Location"], ENV_URL)
        self.assertTrue(self.fresh().invite_review_requested)
        page = self.client.get(self.request_page)
        self.assertContains(page, "Manual addition requested")
        self.assertContains(page, 'value="redeem"')
        self.assertNotContains(page, 'value="request_invite_review"')
        self.assertEqual(Decision.objects.filter(action="request_invite_review").count(), 1)
