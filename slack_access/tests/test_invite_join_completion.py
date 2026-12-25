"""The confirmed invite asks for a Slack invitation by email; it never leads to Slack.

Owner rule, 25 December 2026: a shared Slack invite link is a bearer URL, so
the DTC invite must not hand it to a browser. The confirmed click of the bound,
approved account opens one request an operator answers by inviting that
account's email address in Slack; only the join (intake 62522b65) ends it.
"""

from unittest.mock import patch

from community_base.mail.models import EmailDelivery
from django.core.exceptions import PermissionDenied
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from slack_access import services
from slack_access.invitation_delivery import invite_digest
from slack_access.models import DTC_INVITE_LIFETIME, Application, Decision

from .test_invite import ENV_URL, REQUEST_ACTIONS, STUDIO_URL, Base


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

    def recorded(self):
        return list(
            Decision.objects.filter(action__in=REQUEST_ACTIONS)
            .order_by("pk")
            .values_list("action", "actor")
        )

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
        self.assertFalse(application.invite_review_requested)

    def test_a_signed_in_get_or_head_of_the_emailed_link_changes_nothing(self):
        """The bound account's own browser, or its mail app's preview: reads only."""

        self.client.force_login(self.applicant)
        before = (self.fresh().redirect_digest, Decision.objects.count())
        for method in (self.client.get, self.client.head):
            self.assertEqual(method(self.email_link).status_code, 200)
        application = self.fresh()
        self.assertIsNone(application.redirect_consumed_at)
        self.assertEqual((application.redirect_digest, Decision.objects.count()), before)
        self.assertFalse(application.invite_review_requested)

    def test_a_wrong_token_or_a_wrong_account_is_refused_and_records_nothing(self):
        before = (self.fresh().redirect_digest, Decision.objects.count())
        self.client.force_login(self.applicant)
        wrong = reverse("slack-access:redeem", args=["not-the-emailed-token"])
        self.assertEqual(self.client.post(wrong).status_code, 403)
        with self.assertRaises(PermissionDenied):
            services.redeem(self.applicant, "not-the-emailed-token")
        self.client.force_login(self.sponsor_user)
        for response in (
            self.client.post(self.email_link),
            self.client.post(self.request_page, {"action": "redeem"}),
        ):
            self.assertEqual(response.status_code, 403)
            self.assertNotIn("Location", response)
        with self.assertRaises(PermissionDenied):
            services.redeem(self.staff, self.token_value)
        application = self.fresh()
        self.assertIsNone(application.redirect_consumed_at)
        self.assertEqual((application.redirect_digest, Decision.objects.count()), before)
        self.assertEqual(self.recorded(), [])

    def test_a_confirmed_click_never_exposes_a_slack_link(self):
        """A destination in both the database and the settings changes nothing.

        The confirmed POST answers with the request page: no ``Location`` on a
        Slack host, and no trace of the shared invite link in a header or the
        body of the redirect or of the page it lands on.
        """

        services.rotate_destination(self.staff_with_destination(), STUDIO_URL)
        self.assertEqual(services.destination(), STUDIO_URL)
        self.client.force_login(self.applicant)
        answers = [
            self.client.post(self.email_link),
            self.client.post(self.email_link, follow=True),
            self.client.post(self.request_page, {"action": "redeem"}),
            self.client.post(self.request_page, {"action": "redeem"}, follow=True),
            self.client.get(self.email_link),
            self.client.get(self.request_page),
        ]
        for response in answers[:1] + answers[2:3]:
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response["Location"], self.request_page)
        for response in answers[1:2] + answers[3:4]:
            self.assertEqual([target for target, _ in response.redirect_chain], [self.request_page])
        for response in answers:
            self.assertNoSlackLink(
                response, "studio-canary", "synthetic-studio", "env-canary", "synthetic-env"
            )
        self.assertEqual(services.redeem(self.applicant, self.token_value), self.application)
        self.assertEqual(services.redeem_current(self.applicant), self.application)

    def staff_with_destination(self):
        self.grant(self.staff, "manage_invite_destination")
        return type(self.staff).objects.get(pk=self.staff.pk)

    def test_confirmation_opens_exactly_one_request_and_a_repeat_writes_nothing(self):
        self.client.force_login(self.applicant)
        first = self.client.post(self.email_link)
        self.assertEqual(first["Location"], self.request_page)
        confirmed_at = self.fresh().redirect_consumed_at
        self.assertIsNotNone(confirmed_at)
        self.assertTrue(self.fresh().invite_review_requested)
        self.assertEqual(
            self.recorded(),
            [("redeem", self.applicant.pk), ("request_invite_review", self.applicant.pk)],
        )
        written = Decision.objects.count()
        # The same link, the request page and both service entries: nothing more.
        self.assertEqual(self.client.post(self.email_link)["Location"], self.request_page)
        self.assertEqual(
            self.client.post(self.request_page, {"action": "redeem"})["Location"],
            self.request_page,
        )
        services.redeem(self.applicant, self.token_value)
        services.redeem_current(self.applicant)
        self.assertEqual(
            self.client.post(self.request_page, {"action": "request_invite_review"}).status_code,
            302,
        )
        application = self.fresh()
        self.assertEqual(Decision.objects.count(), written)
        self.assertEqual(application.redirect_consumed_at, confirmed_at)
        self.assertEqual(application.redirect_digest, invite_digest(self.token_value))
        self.assertEqual(application.invite_status(), "active")
        self.assertEqual(application.state, Application.State.APPROVED)
        self.assertEqual(EmailDelivery.objects.filter(template_key="slack-access").count(), 1)

    def test_the_join_closes_the_request_exactly_once(self):
        self.client.force_login(self.applicant)
        self.assertEqual(self.client.post(self.email_link)["Location"], self.request_page)
        self.assertTrue(self.fresh().invite_review_requested)
        services.observe_join("UJOINED01", email=self.applicant.email, joined_at=timezone.now())
        application = self.fresh()
        self.assertEqual(application.state, Application.State.JOINED)
        self.assertEqual(application.redirect_digest, "")
        self.assertFalse(application.invite_review_requested)
        written = Decision.objects.count()
        # A second report of the same join, and every later confirmation, is inert.
        services.observe_join("UJOINED01", email=self.applicant.email, joined_at=timezone.now())
        self.assertEqual(self.client.post(self.email_link).status_code, 403)
        self.assertEqual(self.client.post(self.request_page, {"action": "redeem"}).status_code, 403)
        with self.assertRaises(PermissionDenied):
            services.redeem(self.applicant, self.token_value)
        with self.assertRaises(PermissionDenied):
            services.redeem_current(self.applicant)
        with self.assertRaises(PermissionDenied):
            services.request_invite_review(self.applicant)
        self.assertEqual(Decision.objects.count(), written)
        self.assertEqual(self.fresh().state, Application.State.JOINED)
        page = self.client.get(self.request_page)
        self.assertContains(page, "You have joined Slack")
        self.assertNotContains(page, "Send my Slack invitation")
        self.assertNotContains(page, "Your Slack invitation is on its way")

    def test_the_invite_stays_bound_to_its_account(self):
        self.client.force_login(self.applicant)
        self.client.post(self.email_link)
        written = Decision.objects.count()
        self.client.force_login(self.sponsor_user)
        self.assertEqual(self.client.post(self.email_link).status_code, 403)
        with self.assertRaises(PermissionDenied):
            services.redeem(self.staff, self.token_value)
        self.assertEqual(Decision.objects.count(), written)
        self.assertEqual(self.fresh().state, Application.State.APPROVED)

    def test_an_unconfirmed_invite_still_expires_after_24_hours(self):
        issued = self.fresh().redirect_issued_at
        self.client.force_login(self.applicant)
        with patch("django.utils.timezone.now", return_value=issued + DTC_INVITE_LIFETIME):
            self.assertEqual(self.fresh().invite_status(), "expired")
            with self.assertRaises(PermissionDenied):
                services.redeem(self.applicant, self.token_value)
            with self.assertRaises(PermissionDenied):
                services.redeem_current(self.applicant)
            self.assertEqual(self.client.post(self.email_link).status_code, 403)
            self.assertEqual(
                self.client.post(self.request_page, {"action": "redeem"}).status_code, 403
            )
        self.assertIsNone(self.fresh().redirect_consumed_at)
        self.assertEqual(self.recorded(), [])

    def test_a_confirmed_invite_still_expires_after_24_hours_and_keeps_its_request(self):
        self.client.force_login(self.applicant)
        self.client.post(self.email_link)
        written = Decision.objects.count()
        issued = self.fresh().redirect_issued_at
        with patch("django.utils.timezone.now", return_value=issued + DTC_INVITE_LIFETIME):
            self.assertEqual(self.fresh().invite_status(), "used")
            with self.assertRaises(PermissionDenied):
                services.redeem(self.applicant, self.token_value)
            with self.assertRaises(PermissionDenied):
                services.redeem_current(self.applicant)
            self.assertEqual(self.client.post(self.email_link).status_code, 403)
            page = self.client.get(self.request_page)
        # The request outlives the link: the operator still owes the invitation.
        self.assertTrue(self.fresh().invite_review_requested)
        self.assertEqual(Decision.objects.count(), written)
        self.assertContains(page, "Your Slack invitation is on its way")
        self.assertNotContains(page, 'value="request_invite_review"')
        self.assertNotContains(page, 'value="redeem"')

    def test_request_page_states_before_and_after_the_confirmation(self):
        self.client.force_login(self.applicant)
        page = self.client.get(self.request_page)
        self.assertContains(page, "<h2>Your request is approved</h2>", html=True)
        self.assertContains(page, f"<strong>{self.applicant.email}</strong>", html=True)
        self.assertContains(page, "Send my Slack invitation")
        self.assertContains(page, 'value="redeem"')
        self.assertNotContains(page, 'value="request_invite_review"')
        self.assertNotContains(page, "Request manual addition")
        self.client.post(self.request_page, {"action": "redeem"})
        page = self.client.get(self.request_page)
        self.assertContains(page, "<h2>Your Slack invitation is on its way</h2>", html=True)
        self.assertContains(page, f"<strong>{self.applicant.email}</strong>", html=True)
        self.assertNotContains(page, "Your request is approved")
        self.assertNotContains(page, "Send my Slack invitation")
        self.assertNotContains(page, "Request manual addition")
        self.assertNotContains(page, 'value="redeem"')
        self.assertNotContains(page, 'value="request_invite_review"')
        self.assertEqual(Decision.objects.filter(action="request_invite_review").count(), 1)
