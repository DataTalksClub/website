"""The join-code page (``slack-access:join-code``): who sees what, and what a POST does.

The page is the code-first journey's front door: a visitor enters the code
(and the community rules), an anonymous valid submit keeps only the digest and
sends them to the account step, and a signed-in return completes with one
confirm. The receivers and the sign-in auto-resume live in
``test_join_code_pending.py``.
"""

from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from slack_access import join_code_pending
from slack_access.models import Application, Membership, SlackJoinCodeUse, SlackPendingCodeJoin
from slack_access.tests.test_join_codes import CODE, JoinCodeBase, roster_member

URL = reverse("slack-access:join-code")
REQUEST_URL = reverse("slack-access:application")
LOGIN_URL = reverse("account_login")
PRIVATE_HEADERS = ("no-store", "same-origin", "noindex, nofollow")
RULES_FIELDS = ("rules_guidelines", "rules_asking", "rules_promotion")
PASSWORD = "pw-join-code-42"


def with_password(user):
    user.set_password(PASSWORD)
    user.save(update_fields=["password"])
    return user


def carry(client, code_row, *, rules=True):
    """Put the code-first intent in the client's session (saved, so it persists)."""

    session = client.session
    session[join_code_pending.SESSION_KEY] = {"digest": code_row.digest, "rules": rules}
    session.save()


class PageTests(JoinCodeBase):
    def assertPrivate(self, response):
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response["Referrer-Policy"], "same-origin")
        self.assertEqual(response["X-Robots-Tag"], "noindex, nofollow")

    def test_signed_out_get_is_the_code_form(self):
        response = self.client.get(URL, {"code": "dtc-live-26"})
        self.assertEqual(response.status_code, 200)
        self.assertPrivate(response)
        self.assertContains(response, "<form")
        self.assertContains(response, 'name="code"')
        self.assertContains(response, 'value="DTCLIVE26"')
        self.assertContains(response, "Continue")
        self.assertContains(response, 'href="/community/slack/join/"')
        self.assertContains(response, "Choose another way to join")
        for name in RULES_FIELDS:
            with self.subTest(rules=name):
                self.assertContains(response, f'name="{name}"')

    def test_signed_out_plain_get_offers_the_form(self):
        response = self.client.get(URL)
        self.assertContains(response, 'name="code"')
        self.assertContains(response, "Continue")
        self.assertNotContains(response, "Your code is saved")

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
        outside = self.client_class()
        outside.get(URL, {"code": CODE})
        self.assertFalse(Application.objects.exists())
        self.assertEqual(SlackPendingCodeJoin.objects.count(), 0)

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
    """A signed-in submit: the direct route, unchanged by the code-first front door."""

    def setUp(self):
        super().setUp()
        self.user = self.person("view-submit")
        self.client.force_login(self.user)

    def post(self, code=CODE, *, with_rules=True, **extra):
        data = {"code": code}
        if with_rules:
            data.update({name: "on" for name in RULES_FIELDS})
        data.update(extra)
        return self.client.post(URL, data)

    def assertRefused(self, response, text):
        self.assertContains(response, text, status_code=403)
        self.assertIn("no-store", response["Cache-Control"])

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
        from slack_access.models import RulesAcknowledgement

        user = self.person("view-unverified", verified=False)
        self.client.force_login(user)
        response = self.post()
        self.assertRefused(response, "Confirm your email address")
        self.assertContains(response, "verify=account", status_code=403)
        self.assertContains(response, "next=%2Fcommunity%2Fslack%2Fjoin%2Fcode%2F", status_code=403)
        # The intent survives for the account, and the session keeps the
        # resume: confirming the address (any browser) completes the join.
        intent = join_code_pending.carried(self.client)
        self.assertEqual(intent, {"digest": self.code_row.digest, "rules": True})
        row = SlackPendingCodeJoin.objects.get(user=user)
        self.assertEqual(row.digest, self.code_row.digest)
        self.assertTrue(row.rules_accepted)
        self.assertFalse(RulesAcknowledgement.objects.exists())
        self.assertFalse(Application.objects.exists())
        self.assertEqual(self.deliveries().count(), 0)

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


class AnonymousTests(JoinCodeBase):
    """A visitor enters the code once; the account step is what follows."""

    def enter(self, code=CODE, *, with_rules=True):
        data = {"code": code}
        if with_rules:
            data.update({name: "on" for name in RULES_FIELDS})
        return self.client.post(URL, data)

    def with_password_person(self, name, *, verified=True):
        return with_password(self.person(name, verified=verified))

    def test_a_valid_code_stashes_the_digest_and_shows_the_account_step(self):
        response = self.enter()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], URL)
        self.assertNotIn(CODE, response["Location"])
        self.assertNotIn("DTCLIVE26", response["Location"])
        page = self.client.get(URL)
        self.assertContains(page, "Your code is saved")
        self.assertContains(page, "Create a free account")
        self.assertContains(page, "Sign in")
        self.assertContains(page, "data-join-code-signup")
        self.assertContains(page, "data-join-code-signin")
        self.assertContains(page, "/accounts/signup/?next=%2Fcommunity%2Fslack%2Fjoin%2Fcode%2F")
        self.assertContains(page, "/accounts/login/?next=%2Fcommunity%2Fslack%2Fjoin%2Fcode%2F")
        self.assertNotContains(page, "<form")
        self.assertNotContains(page, 'name="code"')
        self.assertNotContains(page, CODE)
        self.assertNotContains(page, "DTCLIVE26")
        self.assertEqual(
            join_code_pending.carried(self.client),
            {"digest": self.code_row.digest, "rules": True},
        )
        # Nothing is granted by entering the code: no request, no seat, no
        # acknowledgement yet, no email.
        self.assertFalse(Application.objects.exists())
        self.assertEqual(SlackJoinCodeUse.objects.count(), 0)
        self.assertEqual(self.deliveries().count(), 0)
        from slack_access.models import RulesAcknowledgement

        self.assertFalse(RulesAcknowledgement.objects.exists())

    def test_anonymous_post_without_the_rules_is_refused(self):
        response = self.enter(with_rules=False)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Confirm that you have read the community guidelines.")
        self.assertIsNone(join_code_pending.carried(self.client))
        self.assertFalse(Application.objects.exists())

    def test_anonymous_post_with_a_dead_code_is_refused(self):
        self.disable(self.code_row)
        response = self.enter()
        self.assertContains(response, "This code is no longer available.", status_code=403)
        self.assertIsNone(join_code_pending.carried(self.client))
        self.assertFalse(Application.objects.exists())
        self.assertEqual(SlackJoinCodeUse.objects.count(), 0)

    def test_anonymous_csrf_is_required(self):
        fresh = self.client_class(enforce_csrf_checks=True)
        self.assertEqual(fresh.post(URL, {"code": CODE}).status_code, 403)

    def test_anonymous_submission_rate_limit(self):
        cache.clear()
        with patch("slack_access.join_code_views.ANONYMOUS_CODE_LIMIT", 2):
            self.enter("NOPE00001")
            self.enter("NOPE00001")
            denied = self.enter("NOPE00001")
        self.assertEqual(denied.status_code, 429)
        self.assertTrue(denied["Retry-After"])
        self.assertIsNone(join_code_pending.carried(self.client))

    def test_the_code_never_travels_in_a_url(self):
        self.enter()
        page = self.client.get(URL)
        self.assertContains(page, "Create a free account")
        self.assertNotIn(CODE, page.content.decode())
        self.assertNotIn("DTCLIVE26", page.content.decode())
        signed = self.with_password_person("travel-check")
        signed_page = self.client.post(
            LOGIN_URL,
            {"login": signed.email, "password": PASSWORD, "next": URL},
            follow=True,
        )
        self.assertEqual(signed_page.status_code, 200)
        self.assertContains(signed_page, "Your invitation is ready")
        self.assertNotIn(CODE, signed_page.content.decode())
        self.assertNotIn("DTCLIVE26", signed_page.content.decode())


class ResumeTests(JoinCodeBase):
    """A signed-in return to a code entered before the account step: one confirm."""

    def stash(self, *, rules=True):
        session = self.client.session
        session[join_code_pending.SESSION_KEY] = {
            "digest": self.code_row.digest,
            "rules": rules,
        }
        session.save()

    def test_the_resume_page_offers_one_click_confirm(self):
        self.client.force_login(self.person("resume-view"))
        self.stash()
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Your code from earlier is applied")
        self.assertContains(response, 'name="resume" value="1"')
        self.assertContains(response, "Send my Slack invitation")
        self.assertNotContains(response, 'name="code"')
        self.assertEqual(Application.objects.count(), 0)

    def test_the_confirm_post_completes_the_join(self):
        user = with_password(self.person("resume-join"))
        self.client.force_login(user)
        self.stash()
        response = self.client.post(URL, {"resume": "1"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], REQUEST_URL)
        application = Application.objects.get(user=user)
        self.assertEqual(application.state, Application.State.APPROVED)
        self.assertEqual(self.deliveries().count(), 1)
        self.assertEqual(SlackJoinCodeUse.objects.get(application=application).state, "reserved")
        self.assertIsNone(join_code_pending.carried(self.client))
        self.assertFalse(SlackPendingCodeJoin.objects.exists())

    def test_the_rules_are_asked_when_still_owed(self):
        from slack_access.forms import RULES_DOCUMENT_PATHS
        from slack_access.models import RulesAcknowledgement

        user = with_password(self.person("resume-rules"))
        self.client.force_login(user)
        self.stash(rules=False)
        response = self.client.get(URL)
        self.assertContains(response, 'name="rules_guidelines"')
        self.assertContains(response, "Send my Slack invitation")
        unticked = self.client.post(URL, {"resume": "1"})
        self.assertEqual(unticked.status_code, 200)
        self.assertContains(unticked, "Confirm that you have read the community guidelines.")
        self.assertEqual(Application.objects.count(), 0)
        self.assertEqual(RulesAcknowledgement.objects.count(), 0)
        ticked = self.client.post(
            URL,
            {
                "resume": "1",
                "rules_guidelines": "on",
                "rules_asking": "on",
                "rules_promotion": "on",
            },
        )
        self.assertEqual(ticked.status_code, 302)
        self.assertEqual(Application.objects.get(user=user).state, Application.State.APPROVED)
        accepted = RulesAcknowledgement.objects.get(user=user)
        self.assertEqual(accepted.documents, list(RULES_DOCUMENT_PATHS))

    def test_unverified_resume_is_sent_to_verification(self):
        user = with_password(self.person("resume-unverified", verified=False))
        self.client.force_login(user)
        self.stash()
        response = self.client.post(URL, {"resume": "1"})
        self.assertEqual(response.status_code, 302)
        self.assertIn("verify=account", response["Location"])
        self.assertIn("next=%2Fcommunity%2Fslack%2Fjoin%2Fcode%2F", response["Location"])
        row = SlackPendingCodeJoin.objects.get(user=user)
        self.assertEqual(row.digest, self.code_row.digest)
        self.assertTrue(row.rules_accepted)
        # The session keeps the intent so this browser still resumes; the row
        # drives the cross-browser completion at verification.
        self.assertEqual(
            join_code_pending.carried(self.client),
            {"digest": self.code_row.digest, "rules": True},
        )
        self.assertEqual(Application.objects.count(), 0)
        self.assertEqual(self.deliveries().count(), 0)

    def test_a_lapsed_code_refuses_and_clears(self):
        user = with_password(self.person("resume-lapsed"))
        self.client.force_login(user)
        self.stash()
        self.disable(self.code_row)
        response = self.client.post(URL, {"resume": "1"})
        self.assertContains(response, "This code is no longer available.", status_code=403)
        self.assertIsNone(join_code_pending.carried(self.client))
        self.assertFalse(SlackPendingCodeJoin.objects.exists())
        self.assertEqual(Application.objects.count(), 0)
        self.assertEqual(self.deliveries().count(), 0)

    def test_an_unrelated_sign_in_does_not_auto_complete(self):
        user = with_password(self.person("resume-unrelated"))
        self.client.force_login(user)
        self.stash()
        self.client.get("/")
        session = self.client.session
        session.save()
        # A sign-in that does not come back to the join-code page leaves the
        # intent alone: no approval anywhere, and the page still asks.
        self.assertEqual(Application.objects.count(), 0)
        response = self.client.get(URL)
        self.assertContains(response, "Your code from earlier is applied")
        self.assertEqual(Application.objects.count(), 0)
        self.assertEqual(self.deliveries().count(), 0)
