"""Newsletter signup form on home and /newsletter, wired to Relay dtc-newsletter."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest import skipIf
from unittest.mock import Mock, patch

import requests
from community_base.jobs.models import JobIntent
from community_base.jobs.operations import run_due
from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from core.models import PendingNewsletterSignup
from core.newsletter import (
    MESSAGES,
    NEWSLETTER_REQUEUE_AFTER,
    NEWSLETTER_SUBSCRIBE_HANDLER,
    run_newsletter_subscription,
    subscribe_to_newsletter,
)

RELAY_SETTINGS = {
    "SITE_KEY": "dtc",
    "JOBS_BACKEND": "sync",
    "MAIL_BACKEND": "memory",
    "RELAY_BASE_URL": "https://relay.example.invalid",
    "RELAY_API_KEY": "",
}


@override_settings(COMMUNITY_BASE=RELAY_SETTINGS)
class NewsletterSignupTests(TestCase):
    def setUp(self) -> None:
        cache.clear()

    def answered_member_session(self, email: str = "subscriber@example.invalid") -> None:
        """A verified member with saved answers posts straight to the queue."""

        from accounts.models import User
        from courses.models.email_verification import EmailVerification
        from onboarding.tests.helpers import answered_member

        normalized = email.strip().lower()
        if "@" not in normalized:
            normalized = "subscriber@example.invalid"
        member, _ = User.objects.get_or_create(
            email=normalized,
            defaults={"username": f"nl-{normalized.split('@', 1)[0]}"},
        )
        EmailVerification.objects.get_or_create(
            email_normalized=normalized,
            defaults={"confirmed_at": timezone.now()},
        )
        self.client.force_login(answered_member(member))

    def test_verified_social_member_goes_straight_to_newsletter_queue(self) -> None:
        from allauth.socialaccount.models import SocialAccount

        from accounts.models import User
        from onboarding.tests.helpers import answered_member

        social = User.objects.create_user(username="social-nl", email="social-nl@example.invalid")
        social.set_unusable_password()
        social.save()
        SocialAccount.objects.create(user=social, provider="google", uid="g-nl")
        self.client.force_login(answered_member(social))

        response = self.client.post(
            reverse("newsletter"),
            data=json.dumps({"email": social.email, "company": "", "page": ""}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "subscribed")
        self.assertTrue(PendingNewsletterSignup.objects.exists())

    def test_a_visitor_post_goes_to_the_onboarding_questionnaire(self) -> None:
        response = self.client.post(
            reverse("newsletter"),
            data=json.dumps({"email": "visitor@example.com", "company": "", "page": ""}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )
        self.assertEqual(response.json()["redirect"], "/onboarding/newsletter/")
        self.assertFalse(PendingNewsletterSignup.objects.exists())
        html = self.client.post(reverse("newsletter"), {"email": "visitor@example.com"})
        self.assertEqual(html["Location"], "/onboarding/newsletter/")

    def test_home_renders_newsletter_signup_form_and_stays_cacheable(self) -> None:
        response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn('id="newsletter-heading"', body)
        self.assertIn("data-relay-signup", body)
        self.assertIn('action="/newsletter"', body)
        self.assertIn("core/newsletter_signup.js", body)
        self.assertFalse(response.cookies)
        self.assertNotIn("no-store", response.headers.get("Cache-Control", ""))

    def test_newsletter_page_renders_canonical_csp_and_aliases(self) -> None:
        response = self.client.get(reverse("newsletter"))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn('<link rel="canonical" href="https://datatalks.club/newsletter">', body)
        self.assertIn("data-relay-signup", body)
        self.assertIn("core/newsletter_signup.js", body)
        self.assertIn("form-action 'self'", response.headers["Content-Security-Policy"])
        self.assertIn("connect-src 'self'", response.headers["Content-Security-Policy"])
        self.assertFalse(response.cookies)

        for alias in ("/newsletter/", "/newsletter.html"):
            with self.subTest(alias=alias):
                redirect_response = self.client.get(alias, follow=False)
                self.assertEqual(redirect_response.status_code, 301)
                self.assertEqual(redirect_response.headers["Location"], "/newsletter")

    def test_newsletter_page_is_its_synced_row_with_one_form_pairing(self) -> None:
        from content.models import SyncedDocument
        from core.site_stats import SITE_STATS

        record = SyncedDocument.objects.get(content_kind="newsletter_page").record
        body = self.client.get(reverse("newsletter")).content.decode()
        self.assertIn("<h1>Everything happening in the Club</h1>", body)
        for text in (record["lead"], record["close_title"]):
            self.assertIn(escape(text), body)
        self.assertIn(
            f"Read by {SITE_STATS.newsletter_subscribers} data and AI practitioners.", body
        )
        self.assertIn(f"Join {SITE_STATS.newsletter_subscribers} data and AI practitioners.", body)
        self.assertIn(escape(SITE_STATS.newsletter_archive_url), body)
        self.assertIn(escape(SITE_STATS.newsletter_sample_issue_url), body)
        self.assertIn("Inside a real issue", body)
        self.assertIn("newsletter-issue-top.webp", body)
        self.assertIn("newsletter-issue-events.webp", body)
        for part in record["issue_parts"]:
            self.assertIn(escape(part["title"]), body)
            self.assertIn(escape(part["example_title"]), body)
            self.assertIn(escape(part["example_url"]), body)
        # The hero and the closing panel carry the same shared signup form,
        # and Subscribe is the same button in both.
        self.assertEqual(body.count('class="registration-form newsletter-form"'), 2)
        self.assertEqual(body.count(">Subscribe</button>"), 2)

    def test_newsletter_faq_is_the_shared_section(self) -> None:
        body = self.client.get(reverse("newsletter")).content.decode()
        start = body.index('class="faq newsletter-chapter page-chapter"')
        section = body[start : body.index("</section>", start)]
        self.assertIn('<div class="faq-column">', section)
        self.assertIn('<h2 id="newsletter-faq-heading">', section)
        self.assertIn('class="faq-list"', section)
        self.assertIn('href="/slack">Join Slack</a>', section)

    def test_newsletter_page_is_absent_without_its_row(self) -> None:
        from content.models import SyncedDocument

        SyncedDocument.objects.filter(content_kind="newsletter_page").delete()
        self.assertEqual(self.client.get(reverse("newsletter")).status_code, 404)

    def test_main_sitemap_includes_newsletter(self) -> None:
        response = self.client.get("/sitemaps/main.xml")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<loc>https://datatalks.club/newsletter</loc>")

    def _post_json(self, email: str = "subscriber@example.invalid", **extra: str):
        self.answered_member_session(email)
        return self.client.post(
            reverse("newsletter"),
            data=json.dumps({"email": email, "company": "", **extra}),
            content_type="application/json",
        )

    def _run_due_jobs(self) -> None:
        JobIntent.objects.update(available_at=timezone.now())
        # The worker's outcome is cached on commit; TestCase never commits.
        with self.captureOnCommitCallbacks(execute=True):
            run_due()

    @patch("requests.Session.request")
    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_json_subscribe_answers_without_calling_relay_and_queues_one_job(
        self, mock_request: Mock, session_request: Mock
    ) -> None:
        response = self._post_json(page="https://datatalks.club/")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(
            {key: body[key] for key in ("ok", "status", "message")},
            {"ok": True, "status": "subscribed", "message": MESSAGES["subscribed"]},
        )
        self.assertTrue(body["status_token"])
        self.assertNotIn("subscriber", body["status_token"])
        self.assertIn("no-store", response.headers["Cache-Control"])
        mock_request.assert_not_called()
        session_request.assert_not_called()
        row = PendingNewsletterSignup.objects.get()
        self.assertEqual(row.normalized_email, "subscriber@example.invalid")
        intent = JobIntent.objects.get()
        self.assertEqual(intent.handler, NEWSLETTER_SUBSCRIBE_HANDLER)
        self.assertEqual(intent.payload, {"signup_id": row.pk, "dispatch": 1})
        # A future due time keeps the commit hook from submitting it over HTTP.
        self.assertGreater(intent.available_at, timezone.now())

    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_worker_submits_to_relay_once_and_forgets_the_address(self, mock_request: Mock) -> None:
        mock_request.return_value = Mock(status_code=200)
        mock_request.return_value.json.return_value = {"status": "subscribed"}

        self._post_json(email="Subscriber@Example.invalid", page="https://datatalks.club/")
        self._post_json(email="subscriber@example.invalid")  # double submit
        mock_request.assert_not_called()
        self._run_due_jobs()
        self._run_due_jobs()

        mock_request.assert_called_once_with(
            "POST",
            "https://relay.example.invalid/api/public/lists/dtc-newsletter/subscribe",
            json={
                "email": "subscriber@example.invalid",
                "company": "",
                "page": "https://datatalks.club/",
            },
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            timeout=10,
        )
        self.assertEqual(JobIntent.objects.count(), 1)
        self.assertFalse(PendingNewsletterSignup.objects.exists())

    @patch("accounts.services.newsletter_relay.tag_subscribed_contact")
    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_placement_signup_retries_tagging_without_subscribing_twice(
        self, relay_request: Mock, tag_contact: Mock
    ) -> None:
        from community_base.mail.relay_contacts import RelayContactsError

        relay_request.return_value = Mock(status_code=200)
        relay_request.return_value.json.return_value = {"status": "subscribed"}
        tag_contact.side_effect = [RelayContactsError("relay_failed", retryable=True), "synced"]
        page = "https://datatalks.club/blog/llm-zoomcamp.html"
        tag = "weekly-sweep-in-text"
        self._post_json(page=page, placement_tag=tag)
        self.assertEqual(PendingNewsletterSignup.objects.get().placement_tag, tag)

        self._run_due_jobs()
        self.assertTrue(PendingNewsletterSignup.objects.get().needs_placement_tag)
        self._run_due_jobs()

        relay_request.assert_called_once()
        self.assertEqual(
            relay_request.call_args.kwargs["json"]["page"],
            f"{page}?utm_source=datatalks-club&utm_medium=onsite-block"
            "&utm_campaign=dead-invitation-sweep-2027-01&utm_content=in-text",
        )
        self.assertEqual(tag_contact.call_count, 2)
        tag_contact.assert_called_with("subscriber@example.invalid", [tag])
        self.assertFalse(PendingNewsletterSignup.objects.exists())

    @patch("accounts.services.newsletter_relay.tag_subscribed_contact")
    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_placement_does_not_tag_existing_subscriptions(
        self, relay_request: Mock, tag_contact: Mock
    ) -> None:
        relay_request.return_value = Mock(status_code=200)
        relay_request.return_value.json.return_value = {"status": "already_subscribed"}
        self._post_json(placement_tag="weekly-sweep-mid-page")
        self._run_due_jobs()
        tag_contact.assert_not_called()

    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_worker_keeps_the_signup_and_retries_when_relay_fails(self, mock_request: Mock) -> None:
        mock_request.side_effect = requests.Timeout("timed out")
        self._post_json()

        self._run_due_jobs()

        mock_request.assert_called_once()
        self.assertTrue(PendingNewsletterSignup.objects.exists())
        intent = JobIntent.objects.get()
        self.assertEqual(intent.status, JobIntent.Status.FAILED)

        mock_request.side_effect = None
        mock_request.return_value = Mock(status_code=200)
        mock_request.return_value.json.return_value = {"status": "already_subscribed"}
        self._run_due_jobs()

        self.assertEqual(mock_request.call_count, 2)
        self.assertFalse(PendingNewsletterSignup.objects.exists())

    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_a_stale_pending_signup_is_queued_again(self, mock_request: Mock) -> None:
        self._post_json()
        PendingNewsletterSignup.objects.update(
            queued_at=timezone.now() - NEWSLETTER_REQUEUE_AFTER - timedelta(minutes=1)
        )

        self._post_json()

        self.assertEqual(PendingNewsletterSignup.objects.get().dispatches, 2)
        self.assertEqual(JobIntent.objects.count(), 2)
        mock_request.assert_not_called()

    def _status(self, token: object):
        # The token alone names the signup: the status read needs no session.
        return Client().post(
            reverse("newsletter-status"),
            data=json.dumps({"status_token": token}),
            content_type="application/json",
        )

    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_the_page_reads_relay_s_actual_outcome_with_its_token(self, mock_request: Mock) -> None:
        # The POST answers before Relay decides; the outcomes it used to show
        # (already subscribed, unsubscribed earlier) reach the page afterwards.
        for relay_status, ok in (
            ("subscribed", True),
            ("already_subscribed", True),
            ("not_resubscribed", False),
        ):
            with self.subTest(relay_status=relay_status):
                mock_request.return_value = Mock(status_code=200)
                mock_request.return_value.json.return_value = {"status": relay_status}
                token = self._post_json(email=f"{relay_status}@example.invalid").json()[
                    "status_token"
                ]
                with self.assertNumQueries(0):
                    pending = self._status(token)
                self.assertEqual(pending.json(), {"status": "pending"})

                self._run_due_jobs()

                with self.assertNumQueries(0):
                    answered = self._status(token)
                self.assertEqual(
                    answered.json(),
                    {"ok": ok, "status": relay_status, "message": MESSAGES[relay_status]},
                )
                self.assertIn("no-store", answered.headers["Cache-Control"])

    def test_a_forged_or_malformed_token_reads_as_pending(self) -> None:
        for token in ("forged", 7, None, "x" * 600, signing.dumps([1, 1], salt="other")):
            with self.subTest(token=token):
                response = self._status(token)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"status": "pending"})
        self.assertEqual(self.client.get(reverse("newsletter-status")).status_code, 405)

    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_a_double_submit_shares_one_token_and_one_relay_call(self, mock_request: Mock) -> None:
        mock_request.return_value = Mock(status_code=200)
        mock_request.return_value.json.return_value = {"status": "subscribed"}

        first = self._post_json().json()["status_token"]
        second = self._post_json().json()["status_token"]
        self._run_due_jobs()

        self.assertEqual(self._status(first).json()["status"], "subscribed")
        self.assertEqual(self._status(second).json()["status"], "subscribed")
        mock_request.assert_called_once()

    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_only_the_newest_job_of_a_requeued_signup_calls_relay(self, mock_request: Mock) -> None:
        # The first job is still retrying when a later submission re-queues
        # the stale row: the older job must not submit it as well.
        mock_request.side_effect = requests.Timeout("timed out")
        self._post_json()
        self._run_due_jobs()
        self.assertEqual(mock_request.call_count, 1)
        PendingNewsletterSignup.objects.update(
            queued_at=timezone.now() - NEWSLETTER_REQUEUE_AFTER - timedelta(minutes=1)
        )
        self._post_json()
        mock_request.reset_mock()
        mock_request.side_effect = None
        mock_request.return_value = Mock(status_code=200)
        mock_request.return_value.json.return_value = {"status": "subscribed"}

        stale_job = {"signup_id": PendingNewsletterSignup.objects.get().pk, "dispatch": 1}
        run_newsletter_subscription(Mock(), stale_job)
        mock_request.assert_not_called()
        self._run_due_jobs()
        self._run_due_jobs()

        mock_request.assert_called_once()
        self.assertFalse(PendingNewsletterSignup.objects.exists())

    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_a_job_queued_before_dispatch_numbers_still_submits(self, mock_request: Mock) -> None:
        mock_request.return_value = Mock(status_code=200)
        mock_request.return_value.json.return_value = {"status": "subscribed"}
        self._post_json()
        row = PendingNewsletterSignup.objects.get()

        run_newsletter_subscription(Mock(), {"signup_id": row.pk})

        mock_request.assert_called_once()
        self.assertFalse(PendingNewsletterSignup.objects.exists())

    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_html_form_post_works_without_javascript(self, mock_request: Mock) -> None:
        self.answered_member_session()
        response = self.client.post(
            reverse("newsletter"),
            data={"email": "subscriber@example.invalid", "company": ""},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, escape(MESSAGES["subscribed"]))
        self.assertIn("no-store", response.headers["Cache-Control"])
        mock_request.assert_not_called()
        self.assertTrue(PendingNewsletterSignup.objects.exists())

    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_honeypot_short_circuits_without_calling_relay(self, mock_request: Mock) -> None:
        response = self.client.post(
            reverse("newsletter"),
            data=json.dumps({"email": "bot@example.invalid", "company": "Acme Corp"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"ok": True, "status": "subscribed", "message": MESSAGES["subscribed"]},
        )
        mock_request.assert_not_called()
        self.assertFalse(PendingNewsletterSignup.objects.exists())

    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_invalid_email_rejected_locally_without_calling_relay(self, mock_request: Mock) -> None:
        for bad_email in ("", "   ", "not-an-email"):
            with self.subTest(bad_email=bad_email):
                response = self._post_json(email=bad_email)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(
                    response.json(),
                    {
                        "ok": False,
                        "status": "invalid_email",
                        "message": MESSAGES["invalid_email"],
                    },
                )
        mock_request.assert_not_called()
        self.assertFalse(PendingNewsletterSignup.objects.exists())

    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_relay_outcomes_map_cleanly(self, mock_request: Mock) -> None:
        for relay_status in ("subscribed", "already_subscribed", "not_resubscribed"):
            with self.subTest(relay_status=relay_status):
                mock_request.side_effect = None
                mock_request.return_value = Mock(status_code=200)
                mock_request.return_value.json.return_value = {"status": relay_status}
                result = subscribe_to_newsletter("subscriber@example.invalid")
                self.assertEqual((result.ok, result.status), (True, relay_status))
                self.assertEqual(result.message, MESSAGES[relay_status])

        mock_request.return_value = Mock(status_code=429)
        mock_request.return_value.json.return_value = {}
        self.assertEqual(
            subscribe_to_newsletter("subscriber@example.invalid").status, "rate_limited"
        )

        mock_request.side_effect = requests.Timeout("timed out")
        self.assertEqual(subscribe_to_newsletter("subscriber@example.invalid").status, "timeout")

        mock_request.side_effect = requests.ConnectionError("unreachable")
        self.assertEqual(subscribe_to_newsletter("subscriber@example.invalid").status, "failed")

    @override_settings(COMMUNITY_BASE={**RELAY_SETTINGS, "RELAY_BASE_URL": ""})
    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_missing_relay_base_url_fails_closed(self, mock_request: Mock) -> None:
        response = self._post_json()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["status"], "failed")
        mock_request.assert_not_called()
        self.assertFalse(PendingNewsletterSignup.objects.exists())

    def test_unsupported_method_returns_405(self) -> None:
        response = self.client.put(reverse("newsletter"))
        self.assertEqual(response.status_code, 405)
        self.assertIn("no-store", response.headers["Cache-Control"])

    def test_direct_newsletter_post_skips_redundant_selects(self) -> None:
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from accounts.models import User
        from onboarding.tests.helpers import answered_member

        # 1. EmailVerification-confirmed member with newsletter_subscribed=False
        # reuses onboarding member_state and skips pre-insert SELECT.
        self.answered_member_session("direct-budget@example.invalid")
        with CaptureQueriesContext(connection) as captured:
            response = self.client.post(
                reverse("newsletter"),
                data=json.dumps({"email": "direct-budget@example.invalid", "company": ""}),
                content_type="application/json",
                HTTP_ACCEPT="application/json",
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "subscribed")
        sqls = [q["sql"] for q in captured]
        self.assertFalse(
            [s for s in sqls if 'FROM "core_pendingnewslettersignup"' in s],
            sqls,
        )
        self.assertFalse(
            [
                s
                for s in sqls
                if s.lstrip().upper().startswith("SELECT")
                and (
                    'FROM "socialaccount_socialaccount"' in s
                    or 'FROM "account_emailaddress"' in s
                    or 'FROM "courses_emailverification"' in s
                )
                and 'FROM "accounts_user"' not in s
            ],
            sqls,
        )

        # 2. Signed-in member posting a different address skips member_state.
        with CaptureQueriesContext(connection) as captured:
            other = self.client.post(
                reverse("newsletter"),
                data=json.dumps({"email": "other-budget@example.invalid", "company": ""}),
                content_type="application/json",
                HTTP_ACCEPT="application/json",
            )
        self.assertEqual(other.status_code, 200)
        self.assertEqual(other.json()["status"], "questionnaire")
        other_sqls = [q["sql"] for q in captured]
        self.assertFalse(
            [s for s in other_sqls if "onboarding_pendingintent" in s],
            other_sqls,
        )

        # 3. Signed-in unverified member reuses the address check from member_state.
        social = User.objects.create_user(
            username="social-budget", email="social-budget@example.invalid"
        )
        social.set_unusable_password()
        social.save()
        self.client.force_login(answered_member(social, verify=False))
        with CaptureQueriesContext(connection) as captured:
            unconfirmed = self.client.post(
                reverse("newsletter"),
                data=json.dumps({"email": social.email, "company": ""}),
                content_type="application/json",
                HTTP_ACCEPT="application/json",
            )
        self.assertEqual(unconfirmed.status_code, 200)
        self.assertEqual(unconfirmed.json()["status"], "questionnaire")
        unconfirmed_sqls = [q["sql"] for q in captured]
        self.assertFalse(
            [
                s
                for s in unconfirmed_sqls
                if s.lstrip().upper().startswith("SELECT")
                and 'FROM "courses_emailverification"' in s
                and 'FROM "accounts_user"' not in s
            ],
            unconfirmed_sqls,
        )


NEWSLETTER_SCRIPT = Path(settings.BASE_DIR) / "core" / "static" / "core" / "newsletter_signup.js"
NEWSLETTER_HARNESS = r"""
const [scriptPath, scenarioJson] = process.argv.slice(1);
const scenario = JSON.parse(scenarioJson);
const signup = require(scriptPath);
const calls = [];
const answers = scenario.answers.slice();
const status = {textContent: '', className: '', hidden: true};
const input = {value: 'someone@example.invalid', focus() {}};
const button = {disabled: false};
let submit = null;
const form = {
  parentNode: {querySelector() { return status; }},
  querySelector(sel) {
    if (sel.indexOf('button') === 0) { return button; }
    return sel.indexOf('[type=email]') > 0 ? input : null;
  },
  getAttribute() { return '/newsletter'; },
  addEventListener(_name, handler) { submit = handler; },
};
const shown = [];
const deps = {
  fetch(url, init) {
    calls.push({url, body: JSON.parse(init.body)});
    const answer = answers.length ? answers.shift() : {status: 'pending'};
    return Promise.resolve({json() { return Promise.resolve(answer); }});
  },
  AbortController: function () { this.signal = null; this.abort = function () {}; },
  setTimeout(fn) { return setImmediate(() => { fn(); shown.push(status.textContent); }); },
  clearTimeout() {},
  page() { return 'https://datatalks.club/'; },
  navigate(path) { navigated.push(path); },
};
const navigated = [];
signup.attach(form, deps);
submit({preventDefault() {}});
setTimeout(() => {
  process.stdout.write(JSON.stringify({calls, text: status.textContent, shown, navigated}));
}, 200);
"""


@skipIf(shutil.which("node") is None, "node is not installed")
class NewsletterScriptTests(SimpleTestCase):
    """Runs the shipped signup script in node with a stubbed form and fetch."""

    def run_submit(self, answers: list[dict[str, object]]) -> dict[str, Any]:
        completed = subprocess.run(
            [
                "node",
                "-e",
                NEWSLETTER_HARNESS,
                str(NEWSLETTER_SCRIPT),
                json.dumps({"answers": answers}),
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        return json.loads(completed.stdout)

    def queued(self) -> dict[str, object]:
        return {"ok": True, "status": "subscribed", "message": "QUEUED", "status_token": "tok"}

    def test_relay_s_different_outcome_replaces_the_immediate_message(self) -> None:
        result = self.run_submit(
            [
                self.queued(),
                {"status": "pending"},
                {"ok": False, "status": "not_resubscribed", "message": "UNSUBSCRIBED EARLIER"},
            ]
        )

        self.assertEqual(result["text"], "UNSUBSCRIBED EARLIER")
        self.assertEqual(
            [call["url"] for call in result["calls"]],
            ["/newsletter", "/newsletter/status", "/newsletter/status"],
        )
        self.assertEqual(result["calls"][1]["body"], {"status_token": "tok"})

    def test_a_confirmed_subscription_keeps_the_message_and_stops_asking(self) -> None:
        result = self.run_submit(
            [self.queued(), {"ok": True, "status": "subscribed", "message": "OTHER"}]
        )

        self.assertEqual(result["text"], "QUEUED")
        self.assertEqual(len(result["calls"]), 2)

    def test_the_questionnaire_answer_opens_the_onboarding_page_and_polls_nothing(self) -> None:
        result = self.run_submit(
            [
                {
                    "ok": True,
                    "status": "questionnaire",
                    "message": "ONE MORE STEP",
                    "redirect": "/onboarding/newsletter/",
                }
            ]
        )

        self.assertEqual(result["navigated"], ["/onboarding/newsletter/"])
        self.assertEqual(len(result["calls"]), 1)

    def test_an_off_site_redirect_is_never_followed(self) -> None:
        result = self.run_submit(
            [{"ok": True, "status": "questionnaire", "message": "X", "redirect": "//evil"}]
        )

        self.assertEqual(result["navigated"], [])

    def test_an_outcome_that_never_arrives_stops_after_the_poll_limit(self) -> None:
        result = self.run_submit([self.queued()])

        self.assertEqual(result["text"], "QUEUED")
        self.assertEqual(len(result["calls"]), 1 + 15)
