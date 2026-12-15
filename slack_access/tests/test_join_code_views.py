"""The join-code page (``slack-access:join-code``): who sees what, and what a POST does."""

from datetime import timedelta
from unittest.mock import patch

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from slack_access.models import Application, Membership, SlackJoinCodeUse
from slack_access.tests.test_join_codes import CODE, JoinCodeBase, roster_member

URL = reverse("slack-access:join-code")
REQUEST_URL = reverse("slack-access:application")
PRIVATE_HEADERS = ("no-store", "same-origin", "noindex, nofollow")
RULES_FIELDS = ("rules_guidelines", "rules_asking", "rules_promotion")


class PageTests(JoinCodeBase):
    def assertPrivate(self, response):
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response["Referrer-Policy"], "same-origin")
        self.assertEqual(response["X-Robots-Tag"], "noindex, nofollow")

    def test_signed_out_offers_the_account_round_trip_and_no_form(self):
        response = self.client.get(URL, {"code": "dtc-live-26"})
        self.assertEqual(response.status_code, 200)
        self.assertPrivate(response)
        self.assertNotContains(response, "<form")
        self.assertContains(response, "Create a free account")
        back = "next=%2Fcommunity%2Fslack%2Fjoin%2Fcode%2F%3Fcode%3DDTCLIVE26"
        self.assertContains(response, f'href="/accounts/signup/?{back}"')
        self.assertContains(response, f'href="/accounts/login/?{back}"')
        self.assertContains(response, "Sign in")
        self.assertContains(response, 'href="/community/slack/join/"')
        self.assertContains(response, "Choose another way to join")

    def test_signed_out_without_a_code_returns_to_the_plain_page(self):
        response = self.client.get(URL)
        self.assertContains(response, "next=%2Fcommunity%2Fslack%2Fjoin%2Fcode%2F")

    def test_signed_in_sees_the_form_with_the_carried_code(self):
        user = self.person("view-signed-in")
        self.client.force_login(user)
        response = self.client.get(URL, {"code": "dtc-live-26"})
        self.assertContains(response, "Send my Slack invitation")
        self.assertContains(response, 'name="csrfmiddlewaretoken"')
        self.assertContains(response, 'name="code"')
        self.assertContains(response, 'value="DTCLIVE26"')
        self.assertContains(response, "data-join-code")
        self.assertNotContains(response, "action=")
        self.assertPrivate(response)
        self.assertFalse(Application.objects.exists())
        for name in RULES_FIELDS:
            with self.subTest(rules=name):
                self.assertContains(response, f'name="{name}"')

    def test_the_rules_are_asked_once(self):
        from slack_access.forms import RULES_DOCUMENT_PATHS
        from slack_access.models import RulesAcknowledgement

        user = self.person("view-rules-once")
        RulesAcknowledgement.objects.create(
            user=user, acknowledged_at=timezone.now(), documents=list(RULES_DOCUMENT_PATHS)
        )
        self.client.force_login(user)
        response = self.client.get(URL)
        self.assertContains(response, 'name="code"')
        for name in RULES_FIELDS:
            with self.subTest(rules=name):
                self.assertNotContains(response, f'name="{name}"')

    def test_get_never_approves(self):
        user = self.person("view-get")
        self.client.force_login(user)
        self.client.get(URL, {"code": CODE})
        self.assertFalse(Application.objects.filter(user=user).exists())
        self.assertEqual(self.deliveries().count(), 0)

    def test_other_methods_are_refused(self):
        self.assertEqual(self.client.put(URL).status_code, 405)
        self.assertEqual(self.client.head(URL).status_code, 200)

    @override_settings(SLACK_WORKSPACE_ID="TTESTWP")
    def test_a_current_member_sees_workspace_access(self):
        user = self.person("view-member")
        roster_member(user)
        self.client.force_login(user)
        response = self.client.get(URL)
        self.assertContains(response, "already in Slack")
        self.assertNotContains(response, "<form")


class SubmitTests(JoinCodeBase):
    def setUp(self):
        super().setUp()
        self.user = self.person("view-submit")
        self.client.force_login(self.user)

    def post(self, code=CODE, *, with_rules=True):
        data = {"code": code}
        if with_rules:
            data.update({name: "on" for name in RULES_FIELDS})
        return self.client.post(URL, data)

    def assertRefused(self, response, text):
        self.assertContains(response, text, status_code=403)
        self.assertIn("no-store", response["Cache-Control"])

    def test_anonymous_post_is_refused_before_any_write(self):
        self.client.logout()
        self.assertEqual(self.post().status_code, 403)
        self.assertFalse(Application.objects.exists())
        self.assertEqual(self.deliveries().count(), 0)

    def test_post_needs_the_csrf_token(self):
        fresh = self.client_class(enforce_csrf_checks=True)
        fresh.force_login(self.user)
        self.assertEqual(fresh.post(URL, {"code": CODE}).status_code, 403)
        self.assertEqual(self.deliveries().count(), 0)

    def test_success_goes_to_the_request_page_with_one_email(self):
        response = self.post(code="dtc live 26")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], REQUEST_URL)
        self.assertIn("no-store", response["Cache-Control"])
        application = Application.objects.get(user=self.user)
        self.assertEqual(application.state, Application.State.APPROVED)
        self.assertEqual(application.approval_source, "join_code")
        self.assertEqual(self.deliveries().count(), 1)
        self.assertEqual(SlackJoinCodeUse.objects.get(application=application).state, "reserved")

    def test_empty_code_shows_the_field_error(self):
        response = self.post(code="")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Enter the code you were given.")
        self.assertFalse(Application.objects.exists())

    def test_the_rules_are_required_and_persisted_with_success(self):
        from slack_access.forms import RULES_DOCUMENT_PATHS
        from slack_access.models import RulesAcknowledgement

        unticked = self.post(with_rules=False)
        self.assertEqual(unticked.status_code, 200)
        self.assertContains(unticked, "Confirm that you have read the community guidelines.")
        self.assertFalse(Application.objects.exists())
        self.assertFalse(RulesAcknowledgement.objects.exists())
        self.assertEqual(self.deliveries().count(), 0)
        self.assertEqual(self.post().status_code, 302)
        self.assertEqual(Application.objects.get(user=self.user).approval_source, "join_code")
        accepted = RulesAcknowledgement.objects.get(user=self.user)
        self.assertEqual(accepted.documents, list(RULES_DOCUMENT_PATHS))

    def test_refused_codes_persist_no_acknowledgement(self):
        from slack_access.models import RulesAcknowledgement

        self.assertRefused(self.post(code="NOPE00001"), "That code isn&#x27;t valid.")
        self.assertFalse(RulesAcknowledgement.objects.exists())
        self.assertFalse(Application.objects.exists())

    def test_an_already_accepted_submitter_is_not_asked_again(self):
        from slack_access.forms import RULES_DOCUMENT_PATHS
        from slack_access.models import RulesAcknowledgement

        RulesAcknowledgement.objects.create(
            user=self.user, acknowledged_at=timezone.now(), documents=list(RULES_DOCUMENT_PATHS)
        )
        self.assertEqual(self.post(with_rules=False).status_code, 302)
        self.assertEqual(Application.objects.get(user=self.user).approval_source, "join_code")
        self.assertEqual(RulesAcknowledgement.objects.filter(user=self.user).count(), 1)

    def test_friendly_error_per_reason(self):
        from slack_access.join_code_approval import join_with_code

        self.code(max_joins=1, code="CODEFULL1")
        join_with_code(self.person("view-took-the-seat"), code="CODEFULL1")
        self.disable(self.code_row)
        past = timezone.now() - timedelta(seconds=1)
        self.code(code="CODEOLD01", expires_at=past, starts_at=past - timedelta(hours=1))
        self.code(code="CODENEW02", starts_at=timezone.now() + timedelta(hours=1))
        cases = (
            ("NOPE00001", "That code isn&#x27;t valid."),
            (CODE, "This code is no longer available."),
            ("CODEFULL1", "This code has reached its limit of joins."),
            ("CODEOLD01", "This code has expired."),
            ("CODENEW02", "This code isn&#x27;t active yet."),
        )
        for code, text in cases:
            with self.subTest(code=code):
                self.assertRefused(self.post(code), text)
        self.assertFalse(Application.objects.filter(user=self.user).exists())
        self.assertEqual(self.deliveries().count(), 1)

    def test_unverified_email_offers_the_verification_round_trip(self):
        user = self.person("view-unverified", verified=False)
        self.client.force_login(user)
        response = self.post()
        self.assertRefused(response, "Confirm your email address")
        self.assertContains(response, "verify=account", status_code=403)
        self.assertContains(response, "next=%2Fcommunity%2Fslack%2Fjoin%2Fcode%2F", status_code=403)
        self.assertFalse(Application.objects.exists())

    def test_banned_account_is_refused(self):
        Membership.objects.create(
            user=self.user, slack_user_id="UVIEWBAN1", banned_at=timezone.now()
        )
        self.assertRefused(self.post(), "revoked")
        self.assertEqual(self.deliveries().count(), 0)

    def test_rate_limit(self):
        with patch("slack_access.rate_limits.LIMIT", 2):
            self.assertEqual(self.post("NOPE00001").status_code, 403)
            self.assertEqual(self.post("NOPE00001").status_code, 403)
            denied = self.post("NOPE00001")
        self.assertEqual(denied.status_code, 429)
        self.assertTrue(denied["Retry-After"])
        self.assertEqual(self.deliveries().count(), 0)
