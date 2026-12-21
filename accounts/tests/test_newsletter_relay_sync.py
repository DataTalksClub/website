"""A member's newsletter decisions reach Relay audience ``dtc`` after commit.

``_docs/architecture/email-audience-merge.md``: only an *active* (confirmed)
consent is pushed, never a pending one; only the member's own account-page
opt-out is pushed as an unsubscribe, never an unticked box.
"""

from datetime import timedelta
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

import requests
from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount
from community_base.jobs.models import JobIntent
from community_base.jobs.runner import run_intent
from community_base.mail.models import EmailDelivery
from django.db import transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from accounts.services import newsletter_consent
from accounts.services.newsletter_relay import (
    CHECKED_CONSENT_HANDLER,
    CONSENT_HANDLER,
    MAX_ATTEMPTS,
    OPT_OUT_HANDLER,
    queue_account_consent,
    sync_account_consent,
    sync_account_opt_out,
)
from accounts.tests.relay_fixtures import (
    CONTACTS_URL,
    NEWSLETTER_KEY,
    NO_OPT_OUT,
    PREFERENCES_URL,
    RELAY_SETTINGS,
    TRANSPORT,
    UNSUBSCRIBE_URL,
    relay_calls,
    relay_keys,
    relay_reply,
)
from courses.models import CourseRegistration

PROFILE = {
    "certificate_name": "Nia Newcomer",
    "country": "Germany",
    "registration_role": CourseRegistration.Role.DATA_ANALYST,
}


def _pref_reply(preferences):
    """Answer the opt-out preferences read with ``preferences``; writes succeed."""

    def reply(method, url, **kwargs):
        if url == PREFERENCES_URL:
            response = Mock(status_code=200)
            response.json.return_value = {**NO_OPT_OUT, **preferences}
            return response
        return relay_reply(method, url, **kwargs)

    return reply


@override_settings(
    COMMUNITY_BASE=RELAY_SETTINGS,
    RELAY_NEWSLETTER_API_KEY=NEWSLETTER_KEY,
    SIGNUP_NEWSLETTER_CONSENT_VERSION="test-v1",
)
@patch(TRANSPORT, side_effect=relay_reply)
class NewsletterRelaySyncTests(TestCase):
    def social_user(self, *, verified=True):
        user = User.objects.create_user(username="social-new", email="Social@Example.invalid")
        user.set_unusable_password()
        user.save()
        SocialAccount.objects.create(user=user, provider="google", uid="g-1")
        EmailAddress.objects.create(user=user, email=user.email, verified=verified, primary=True)
        return user

    def email_user(self):
        user = User.objects.create_user(
            username="email-new", email="email@example.invalid", password="pw-123456789"
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        return user

    def post_onboarding(self, user, **extra):
        self.client.force_login(user)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                reverse("account_welcome"),
                {"next": "/courses/", "onboarding": "1", **PROFILE, **extra},
            )

    def click_confirm_link(self):
        url = (
            EmailDelivery.objects.filter(template_key="newsletter-confirm")
            .latest("created_at")
            .context_data["confirm_url"]
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.client.get(
                urlsplit(url).path, {"token": parse_qs(urlsplit(url).query)["token"][0]}
            )

    def save_settings(self, **extra):
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("account_settings"), {"preferred_timezone": "", **extra})

    # --- consent ---------------------------------------------------------------

    def test_an_email_signup_pushes_its_active_consent_once(self, request):
        user = self.email_user()

        self.post_onboarding(user, newsletter="on")

        self.assertEqual(
            relay_calls(request),
            [
                (
                    CONTACTS_URL,
                    {
                        "email": "email@example.invalid",
                        "audience": "dtc",
                        "client": "dtc-newsletter",
                        "status": "subscribed",
                        "verified": True,
                        "email_validation": {"status": "externally_validated"},
                        "tags": ["consent-site", "consent-signup-onboarding"],
                    },
                )
            ],
        )
        self.assertEqual(relay_keys(request), {f"Bearer {NEWSLETTER_KEY}"})
        # A signup box's consent checks Relay for an opt-out before pushing (#670).
        intent = JobIntent.objects.get(handler=CHECKED_CONSENT_HANDLER)
        self.assertEqual(intent.payload, {"user_id": user.pk})
        self.assertEqual(intent.status, JobIntent.Status.SUCCEEDED)
        self.assertEqual(run_intent(intent.pk), "not_claimed")
        # One opt-out read and one write; a rerun calls Relay no more.
        self.assertEqual(request.call_count, 2)

    def test_pending_consent_is_not_pushed_until_the_link_is_clicked(self, request):
        user = self.social_user(verified=False)

        self.post_onboarding(user, newsletter="on")

        user.refresh_from_db()
        self.assertEqual(newsletter_consent.newsletter_state(user), "pending")
        request.assert_not_called()
        self.assertFalse(JobIntent.objects.filter(handler=CONSENT_HANDLER).exists())

        self.click_confirm_link()

        ((url, payload),) = relay_calls(request)
        self.assertEqual(url, CONTACTS_URL)
        self.assertEqual(payload["email"], "social@example.invalid")
        self.assertEqual(payload["status"], "subscribed")

    def test_an_unticked_onboarding_box_pushes_nothing(self, request):
        self.post_onboarding(self.social_user())

        request.assert_not_called()
        self.assertFalse(
            JobIntent.objects.filter(handler__in=[CONSENT_HANDLER, OPT_OUT_HANDLER]).exists()
        )

    def test_turning_it_back_on_in_settings_reuses_the_verified_account_address(self, request):
        user = self.social_user()
        self.client.force_login(user)

        self.save_settings(newsletter="on")

        user.refresh_from_db()
        self.assertTrue(user.newsletter_subscribed)
        self.assertFalse(EmailDelivery.objects.filter(template_key="newsletter-confirm").exists())
        ((_, payload),) = relay_calls(request)
        self.assertEqual(payload["tags"], ["consent-site", "consent-account-settings"])

    # --- opt-out ---------------------------------------------------------------

    def test_the_account_page_opt_out_unsubscribes_from_the_whole_audience(self, request):
        user = self.email_user()
        self.post_onboarding(user, newsletter="on")
        request.reset_mock()

        self.save_settings()

        user.refresh_from_db()
        self.assertFalse(user.newsletter_subscribed)
        self.assertEqual(
            relay_calls(request),
            [
                (
                    UNSUBSCRIBE_URL,
                    {
                        "email": "email@example.invalid",
                        "audience": "dtc",
                        "client": "dtc-newsletter",
                        "scope": "audience",
                        "reason": "account_settings",
                    },
                )
            ],
        )
        intent = JobIntent.objects.get(handler=OPT_OUT_HANDLER)
        self.assertEqual(intent.payload, {"user_id": user.pk})
        self.assertEqual(intent.status, JobIntent.Status.SUCCEEDED)

    def test_a_stale_opt_out_never_undoes_a_newer_confirmed_consent(self, request):
        user = self.email_user()
        user.newsletter_subscribed = True
        user.save()

        self.assertEqual(sync_account_opt_out(user.pk), "skipped")
        request.assert_not_called()

    def test_a_consent_withdrawn_before_its_job_runs_is_not_pushed(self, request):
        user = self.email_user()
        user.newsletter_subscribed = True
        user.newsletter_consented_at = timezone.now()
        user.save()
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            queue_account_consent(user)
        User.objects.filter(pk=user.pk).update(newsletter_subscribed=False)

        with self.captureOnCommitCallbacks(execute=True):
            for callback in callbacks:
                callback()

        request.assert_not_called()
        self.assertEqual(
            JobIntent.objects.get(handler=CONSENT_HANDLER).status, JobIntent.Status.SUCCEEDED
        )

    def test_a_delayed_consent_respects_a_relay_unsubscribe(self, request):
        """A late consent job keeps the ``dtc-newsletter`` opt-out it finds.

        The job can run long after its click (retries, a submission the
        sweeper revives); its push must not flip the subscription back.
        """

        user = self.email_user()
        user.newsletter_subscribed = True
        user.save()
        request.side_effect = _pref_reply({"client_unsubscribed": True})

        self.assertEqual(sync_account_consent(user.pk), "client_unsubscribe")

        self.assertEqual(relay_calls(request), [])

    def test_a_delayed_consent_respects_the_newsletter_category(self, request):
        user = self.email_user()
        user.newsletter_subscribed = True
        user.save()
        request.side_effect = _pref_reply(
            {"categories": [{"tag": "newsletter", "label": "Newsletter", "enabled": False}]}
        )

        self.assertEqual(sync_account_consent(user.pk), "newsletter_category_opt_out")

        self.assertEqual(relay_calls(request), [])
        # The single opt-out read asks Relay for the newsletter category too.
        (read,) = [call for call in request.call_args_list if call.args == ("GET", PREFERENCES_URL)]
        self.assertEqual(read.kwargs["params"]["category_tags"], "newsletter")

    def test_a_newly_confirmed_opt_in_still_pushes_after_the_checks(self, request):
        """The checks only gate opt-outs; a real consent is pushed as before."""

        user = self.email_user()
        user.newsletter_subscribed = True
        user.save()

        self.assertEqual(sync_account_consent(user.pk), "synced")

        ((url, payload),) = relay_calls(request)
        self.assertEqual(url, CONTACTS_URL)
        self.assertEqual(payload["status"], "subscribed")
        self.assertEqual(payload["tags"], ["consent-site"])

    def test_rollback_pushes_nothing(self, request):
        user = self.email_user()
        user.newsletter_subscribed = True
        user.save()
        with self.captureOnCommitCallbacks(execute=True):
            try:
                with transaction.atomic():
                    newsletter_consent.unsubscribe(user)
                    raise RuntimeError("rollback")
            except RuntimeError:
                pass

        request.assert_not_called()
        self.assertFalse(
            JobIntent.objects.filter(handler__in=[CONSENT_HANDLER, OPT_OUT_HANDLER]).exists()
        )

    # --- failures --------------------------------------------------------------

    @patch("accounts.services.newsletter_relay.notify_operator_alert")
    def test_a_relay_failure_keeps_a_retryable_job_logged_by_user_id(self, alert, request):
        private = "private provider text"
        request.side_effect = requests.ConnectionError(private)
        user = self.email_user()
        user.newsletter_subscribed = True
        user.save()
        self.client.force_login(user)

        with self.assertLogs("accounts.services.newsletter_relay", level="ERROR") as logs:
            self.save_settings()

        intent = JobIntent.objects.get(handler=OPT_OUT_HANDLER)
        self.assertEqual(intent.status, JobIntent.Status.FAILED)
        self.assertEqual(intent.last_error, "newsletter_contacts_failed")
        self.assertGreater(intent.available_at, timezone.now() - timedelta(seconds=1))
        alert.assert_called_once_with("newsletter_contacts_failed", {"user_id": user.pk})
        self.assertEqual(getattr(logs.records[0], "user_id", None), user.pk)
        output = str(logs.output) + str([vars(record) for record in logs.records])
        self.assertNotIn(user.email, output)
        self.assertNotIn(private, output)

        # The retry succeeds once Relay answers.
        request.side_effect = relay_reply
        JobIntent.objects.filter(pk=intent.pk).update(available_at=timezone.now())
        run_intent(intent.pk)
        intent.refresh_from_db()
        self.assertEqual(intent.status, JobIntent.Status.SUCCEEDED)

    @override_settings(COMMUNITY_BASE={**RELAY_SETTINGS, "RELAY_BASE_URL": ""})
    @patch("accounts.services.newsletter_relay.notify_operator_alert")
    def test_missing_relay_config_fails_loudly_without_breaking_the_save(self, alert, request):
        user = self.email_user()
        user.newsletter_subscribed = True
        user.save()
        self.client.force_login(user)

        with self.assertLogs("accounts.services.newsletter_relay", level="ERROR"):
            self.save_settings()

        user.refresh_from_db()
        self.assertFalse(user.newsletter_subscribed)
        request.assert_not_called()
        alert.assert_called_once_with("newsletter_contacts_failed", {"user_id": user.pk})

    @override_settings(RELAY_NEWSLETTER_API_KEY="")
    @patch("accounts.services.newsletter_relay.notify_operator_alert")
    def test_a_missing_newsletter_key_waits_and_never_uses_the_site_key(self, alert, request):
        user = self.email_user()
        user.newsletter_subscribed = True
        user.save()
        self.client.force_login(user)

        with self.assertLogs("accounts.services.newsletter_relay", level="ERROR"):
            self.save_settings()

        # The site's own `dtc-website` key is configured, yet nothing is sent.
        request.assert_not_called()
        intent = JobIntent.objects.get(handler=OPT_OUT_HANDLER)
        self.assertEqual(intent.status, JobIntent.Status.FAILED)
        self.assertEqual(intent.max_attempts, MAX_ATTEMPTS)
        alert.assert_called_once_with("newsletter_contacts_failed", {"user_id": user.pk})

        # Once the key is configured, the waiting job goes through as dtc-newsletter.
        JobIntent.objects.filter(pk=intent.pk).update(available_at=timezone.now())
        with self.settings(RELAY_NEWSLETTER_API_KEY=NEWSLETTER_KEY):
            run_intent(intent.pk)
        intent.refresh_from_db()
        self.assertEqual(intent.status, JobIntent.Status.SUCCEEDED)
        self.assertEqual(relay_keys(request), {f"Bearer {NEWSLETTER_KEY}"})
        self.assertEqual(relay_calls(request)[0][1]["client"], "dtc-newsletter")

    def test_batch_preferences_records_edge_and_timeout_failures_as_retryable_without_pii(
        self, request
    ):
        from unittest.mock import Mock

        from community_base.mail.relay_contacts import RelayContactsError

        from accounts.services.newsletter_relay import relay_batch_opt_out_reasons
        from core.models import RelayRequestFailure

        edge_403 = Mock(status_code=403, headers={"x-cache": "Error from cloudfront"})
        edge_403.json.side_effect = ValueError("not json")
        edge_403.text = "<html>blocked secret-learner@example.invalid</html>"
        request.side_effect = None
        request.return_value = edge_403

        with self.assertRaises(RelayContactsError) as caught_403:
            relay_batch_opt_out_reasons(["secret-learner@example.invalid"])
        self.assertEqual(caught_403.exception.code, "relay_batch_http_error")
        self.assertEqual(caught_403.exception.status, 403)
        self.assertTrue(caught_403.exception.retryable)

        request.side_effect = requests.Timeout("secret-learner@example.invalid")
        with self.assertRaises(RelayContactsError) as caught_timeout:
            relay_batch_opt_out_reasons(["secret-learner@example.invalid"])
        self.assertEqual(caught_timeout.exception.code, "relay_timeout")
        self.assertTrue(caught_timeout.exception.retryable)

        rows = list(RelayRequestFailure.objects.order_by("id"))
        self.assertEqual(
            [(r.method, r.path, r.status, r.error_code) for r in rows],
            [
                ("POST", "/api/contacts/preferences/batch", 403, "relay_batch_http_error"),
                ("POST", "/api/contacts/preferences/batch", None, "relay_timeout"),
            ],
        )
        for row in rows:
            self.assertNotIn("secret-learner@example.invalid", row.detail)


class NoRealRelayInTests(TestCase):
    def test_the_test_settings_name_no_relay(self):
        from django.conf import settings

        self.assertEqual(settings.COMMUNITY_BASE["RELAY_BASE_URL"], "")
        self.assertEqual(settings.COMMUNITY_BASE["RELAY_API_KEY"], "")
        self.assertEqual(settings.RELAY_NEWSLETTER_API_KEY, "")
