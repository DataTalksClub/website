"""Registration consent, leased Relay requests and sanitized failure boundaries."""

import ast
import inspect
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount
from community_base.jobs.models import JobIntent
from community_base.jobs.runner import run_intent
from django.conf import settings
from django.db import transaction
from django.test import override_settings

from accounts.models import User
from accounts.services.newsletter_relay import MAX_ATTEMPTS
from accounts.tests.relay_fixtures import NEWSLETTER_KEY
from courses.models import CourseRegistration
from courses.services.registration_contacts import HANDLER, queue_registration_contacts
from courses.tests.registration_campaign_base import RegistrationCampaignBase
from onboarding.tests.helpers import answered_member

CONTACT = {
    "contact_id": 19,
    "exists": True,
    "verified": True,
    "verified_at": None,
    "email_validation": {"status": "externally_validated"},
    "global_unsubscribed": False,
    "hard_bounced": False,
    "complained": False,
    "audience": {"status": "subscribed"},
    "client": {"status": "subscribed"},
    "can_send_marketing": True,
    "can_send_transactional": True,
    "tags": ["course-llm-zoomcamp", "course-cohort-llm-zoomcamp-2026"],
    # GET /api/contacts/preferences fields read before every consent push.
    "suppression_reasons": [],
    "audience_unsubscribed": False,
    "client_unsubscribed": False,
}
PUSH_TAGS = [
    "consent-site",
    "consent-course-registration",
    "course-llm-zoomcamp",
    "course-cohort-llm-zoomcamp-2026",
]
COURSE_TAGS = ["course-llm-zoomcamp", "course-cohort-llm-zoomcamp-2026"]
PREFERENCES_URL = "https://relay.example.invalid/api/contacts/preferences"
STATUS_URL = "https://relay.example.invalid/api/contacts/status"
RELAY_SETTINGS = {
    **settings.COMMUNITY_BASE,
    "SITE_KEY": "dtc",
    "JOBS_BACKEND": "sync",
    "MAIL_BACKEND": "memory",
    "RELAY_BASE_URL": "https://relay.example.invalid",
    "RELAY_API_KEY": "synthetic-contacts-key",
}


@override_settings(COMMUNITY_BASE=RELAY_SETTINGS, RELAY_NEWSLETTER_API_KEY=NEWSLETTER_KEY)
class RegistrationContactsTests(RegistrationCampaignBase):
    def member(self):
        """A signed-in social member: verified address, newsletter not confirmed.

        Exactly the 2026-12-07 gap: the account's ``newsletter_subscribed`` is
        false (its own confirmation mail is pending), yet the box ticked on
        the registration is consent and must be pushed (t4284u).
        """

        user = User.objects.create_user(username="contact", email="Contact@Example.invalid")
        user.set_unusable_password()
        user.save()
        SocialAccount.objects.create(user=user, provider="google", uid="g-contact")
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        return user

    def submit_anonymous(self, **changes):
        payload = self.registration_payload(email="Contact@Example.invalid")
        payload.update(changes)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self.campaign_url(), payload)

    def submit(self, **changes):
        user = self.member()
        self.client.force_login(answered_member(user))
        payload = self.registration_payload(email="Contact@Example.invalid")
        payload.update(changes)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self.campaign_url(), payload)

    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_registration_reaches_relay_contacts_with_newsletter_scope_and_cmp_payload(
        self, request
    ):
        from courses.registration_confirmation import confirm_registration_by_token

        request.return_value = Mock(status_code=200)
        request.return_value.json.return_value = CONTACT
        response = self.submit()
        self.assertIn(response.status_code, {200, 302})
        registration = CourseRegistration.objects.get()
        assert registration.user is not None
        # At submit time the account itself is still unsubscribed: the ticked
        # box is consent and must be pushed anyway (t4284u).
        self.assertFalse(registration.user.newsletter_subscribed)
        # Double opt-in (t4344u): the submit queues a contacts intent that
        # skips the unconfirmed address; the confirmation click queues the
        # ``stage="confirmed"`` push, which is the intent that reaches Relay.
        # The same click also activates the account's own consent, which
        # pushes too (one POST without a preferences read).
        with self.captureOnCommitCallbacks(execute=True):
            _, outcome = confirm_registration_by_token(
                CourseRegistration, registration.email_confirmation_token
            )
        self.assertEqual(outcome, "confirmed")
        intent = JobIntent.objects.filter(handler=HANDLER).order_by("created_at").last()
        self.assertEqual(intent.payload, {"registration_id": registration.pk})
        self.assertEqual(intent.status, JobIntent.Status.SUCCEEDED)
        self.assertEqual(intent.max_attempts, MAX_ATTEMPTS)
        # Plus the account consent's opt-out read: a form's box never
        # overrides an opt-out Relay holds (#670).
        self.assertEqual(request.call_count, 4)
        preferences_reads = [
            call for call in request.call_args_list if call.args == ("GET", PREFERENCES_URL)
        ]
        # The registration's and the account consent's opt-out reads.
        self.assertEqual(len(preferences_reads), 2)
        self.assertEqual(preferences_reads[0].args, ("GET", PREFERENCES_URL))
        args, kwargs = request.call_args
        self.assertEqual(args, ("POST", "https://relay.example.invalid/api/contacts"))
        self.assertEqual(kwargs["headers"]["Authorization"], f"Bearer {NEWSLETTER_KEY}")
        self.assertEqual(
            kwargs["json"],
            {
                "email": "contact@example.invalid",
                "audience": "dtc",
                "client": "dtc-newsletter",
                "status": "subscribed",
                "verified": True,
                "email_validation": {"status": "externally_validated"},
                "tags": PUSH_TAGS,
            },
        )
        self.assertTrue(registration.accepted_newsletter)
        self.assertFalse(registration.accepted_nebius_sharing)
        self.assertEqual(run_intent(intent.pk), "not_claimed")
        self.assertEqual(request.call_count, 4)

    @patch("courses.services.registration_contacts.notify_operator_alert")
    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_timeout_retains_registration_and_retryable_job_with_log_and_alert(
        self, request, alert
    ):
        from courses.registration_confirmation import confirm_registration_by_token

        private = "private recipient and provider credential"
        request.side_effect = requests.Timeout(private)
        with self.assertLogs("courses.services.registration_contacts", level="ERROR") as logs:
            response = self.submit()
            registration = CourseRegistration.objects.get()
            # Double opt-in (t4344u): the submit queues a contacts intent
            # that skips the unconfirmed address without a Relay call; the
            # confirmation click queues the ``stage="confirmed"`` push,
            # which is the intent that times out, retries and alerts.
            with self.captureOnCommitCallbacks(execute=True):
                _, outcome = confirm_registration_by_token(
                    CourseRegistration, registration.email_confirmation_token
                )
            self.assertEqual(outcome, "confirmed")
        registration = CourseRegistration.objects.get()
        self.assertIn(response.status_code, {200, 302})
        intent = JobIntent.objects.filter(handler=HANDLER).order_by("created_at").last()
        self.assertEqual(intent.status, JobIntent.Status.FAILED)
        self.assertEqual(intent.last_error, "registration_contacts_failed")
        alert.assert_called_once_with(
            "registration_contacts_failed", {"registration_id": registration.pk}
        )
        (failed,) = [r for r in logs.records if r.getMessage() == "registration_contacts_failed"]
        self.assertEqual(
            (vars(failed)["error_type"], vars(failed)["reason"]),
            ("RelayContactsError", "relay_timeout"),
        )
        self.assertNotIn(private, str(logs.output))
        self.assertNotIn(registration.email, str(logs.output))
        self.assertTrue(all(record.exc_info is None for record in logs.records))

    @patch("courses.services.registration_contacts.notify_operator_alert")
    @patch("community_base.jobs.backends.relay.configured_client")
    @override_settings(
        COMMUNITY_BASE={**RELAY_SETTINGS, "JOBS_BACKEND": "relay", "RELAY_SUBMIT_ASYNC": False}
    )
    def test_scheduler_submission_failure_is_logged_and_alerted(self, scheduler, alert):
        from courses.services.registration_flow import REGISTRATION_CREATED_HANDLER

        scheduler.return_value.submit_webhook.side_effect = RuntimeError("private scheduler data")
        response = self.submit()
        registration = CourseRegistration.objects.get()
        self.assertIn(response.status_code, {200, 302})
        # The submit's one durable intent stays pending for the sweeper; when
        # it runs, the contacts intent it queues fails to submit and alerts.
        created = JobIntent.objects.get(handler=REGISTRATION_CREATED_HANDLER)
        self.assertEqual(created.status, JobIntent.Status.PENDING)
        with (
            self.assertLogs("courses.services.registration_contacts", level="ERROR") as logs,
            self.captureOnCommitCallbacks(execute=True),
        ):
            run_intent(created.id, worker_id="test")
        self.assertEqual(JobIntent.objects.get(handler=HANDLER).status, JobIntent.Status.PENDING)
        alert.assert_called_once_with(
            "registration_contacts_failed", {"registration_id": registration.pk}
        )
        self.assertNotIn("private", str(logs.output))

    @patch("courses.services.registration_contacts.notify_operator_alert")
    @patch("courses.services.registration_contacts.dispatch_after_commit")
    def test_enqueue_failure_and_alert_failure_do_not_break_submit(self, dispatch, alert):
        dispatch.side_effect = RuntimeError("private queue details")
        alert.side_effect = RuntimeError("private alert details")
        with self.assertLogs("courses.services.registration_contacts", level="ERROR") as logs:
            response = self.submit()
        self.assertIn(response.status_code, {200, 302})
        self.assertEqual(CourseRegistration.objects.count(), 1)
        (alert_failed,) = [
            r for r in logs.records if r.getMessage() == "registration_contacts_alert_failed"
        ]
        self.assertEqual(
            (vars(alert_failed)["error_type"], vars(alert_failed)["reason"]),
            ("RuntimeError", "unexpected"),
        )
        (failed,) = [r for r in logs.records if r.getMessage() == "registration_contacts_failed"]
        self.assertEqual(
            (vars(failed)["error_type"], vars(failed)["reason"]), ("RuntimeError", "unexpected")
        )
        for record in logs.records:
            self.assertNotIn("private", str(vars(record)))

    @patch("courses.services.registration_contacts.notify_operator_alert")
    @override_settings(COMMUNITY_BASE={**RELAY_SETTINGS, "RELAY_BASE_URL": ""})
    def test_missing_config_is_not_silent_or_registration_failure(self, alert):
        from courses.registration_confirmation import confirm_registration_by_token

        with self.assertLogs("courses.services.registration_contacts", level="ERROR"):
            response = self.submit()
            registration = CourseRegistration.objects.get()
            # Double opt-in (t4344u): the submit queues a contacts intent
            # that skips the unconfirmed address; the confirmation click
            # queues the ``stage="confirmed"`` push, which is the intent
            # that observes the missing Relay configuration.
            with self.captureOnCommitCallbacks(execute=True):
                _, outcome = confirm_registration_by_token(
                    CourseRegistration, registration.email_confirmation_token
                )
            self.assertEqual(outcome, "confirmed")
        self.assertIn(response.status_code, {200, 302})
        self.assertEqual(
            JobIntent.objects.filter(handler=HANDLER).order_by("created_at").last().status,
            JobIntent.Status.FAILED,
        )
        alert.assert_called_once()

    @patch("courses.services.registration_contacts.notify_operator_alert")
    @patch("community_base.mail.relay.RequestsTransport.request")
    @override_settings(RELAY_NEWSLETTER_API_KEY="")
    def test_missing_newsletter_key_never_falls_back_to_the_site_key(self, request, alert):
        from courses.registration_confirmation import confirm_registration_by_token

        with self.assertLogs("courses.services.registration_contacts", level="ERROR"):
            response = self.submit()
            registration = CourseRegistration.objects.get()
            # Double opt-in (t4344u): the submit queues a contacts intent
            # that skips the unconfirmed address; the confirmation click
            # queues the ``stage="confirmed"`` push, which is the intent
            # that observes the missing newsletter key.
            with self.captureOnCommitCallbacks(execute=True):
                _, outcome = confirm_registration_by_token(
                    CourseRegistration, registration.email_confirmation_token
                )
            self.assertEqual(outcome, "confirmed")
        self.assertIn(response.status_code, {200, 302})
        self.assertEqual(
            JobIntent.objects.filter(handler=HANDLER).order_by("created_at").last().status,
            JobIntent.Status.FAILED,
        )
        request.assert_not_called()
        alert.assert_called_once()

    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_missing_newsletter_consent_never_saves_or_calls_relay(self, request):
        response = self.submit_anonymous(accepted_newsletter="")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(CourseRegistration.objects.exists())
        self.assertFalse(JobIntent.objects.filter(handler=HANDLER).exists())
        request.assert_not_called()

    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_application_consent_and_pending_status_are_preserved(self, request):
        from courses.registration_confirmation import confirm_registration_by_token

        request.return_value = Mock(status_code=200)
        request.return_value.json.return_value = CONTACT
        self.campaign.requires_approval = True
        self.campaign.save(update_fields=["requires_approval"])
        self.submit(experience="Synthetic experience", accepted_nebius_sharing="on")
        registration = CourseRegistration.objects.get()
        self.assertEqual(registration.status, CourseRegistration.Status.PENDING)
        self.assertTrue(registration.accepted_newsletter)
        self.assertTrue(registration.accepted_nebius_sharing)
        # Double opt-in (t4344u): the submit queues a contacts intent that
        # skips the unconfirmed address; the confirmation click queues the
        # ``stage="confirmed"`` push, which still leaves the application
        # pending approval.
        with self.captureOnCommitCallbacks(execute=True):
            _, outcome = confirm_registration_by_token(
                CourseRegistration, registration.email_confirmation_token
            )
        self.assertEqual(outcome, "confirmed")
        self.assertEqual(
            CourseRegistration.objects.get(pk=registration.pk).status,
            CourseRegistration.Status.PENDING,
        )
        self.assertEqual(request.call_args.kwargs["json"]["client"], "dtc-newsletter")

    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_rollback_never_calls_relay_and_import_does_not_enqueue(self, request):
        with self.captureOnCommitCallbacks(execute=True):
            try:
                with transaction.atomic():
                    queue_registration_contacts(42)
                    raise RuntimeError("rollback")
            except RuntimeError:
                pass
        self.assertFalse(JobIntent.objects.filter(handler=HANDLER).exists())
        request.assert_not_called()

    def test_registration_path_has_no_datamailer_imports_or_configuration(self):
        from courses import registration_jobs
        from courses.services import registration_contacts
        from courses.views import registration, registration_form

        # Walk actual first-party imports, including imports inside functions.
        root = Path(__file__).resolve().parents[2]
        pending = [
            Path(inspect.getfile(module))
            for module in (
                registration,
                registration_form,
                registration_contacts,
                registration_jobs,
            )
        ]
        seen = set()
        while pending:
            path = pending.pop()
            if path in seen:
                continue
            seen.add(path)
            tree = ast.parse(path.read_text())
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or "", *(alias.name for alias in node.names)]
                elif isinstance(node, ast.Attribute):
                    names = [node.attr]
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    # Docstrings may describe retired history, never runtime config.
                    names = [node.value] if node.value.isidentifier() else []
                for name in names:
                    self.assertNotIn("datamailer", name.lower(), f"{path.name}: {name}")
                if isinstance(node, ast.ImportFrom) and node.module:
                    candidate = root / (node.module.replace(".", "/") + ".py")
                    if candidate.is_file():
                        pending.append(candidate)


def _relay(preferences=None):
    """Answer GET preferences with ``preferences`` and POST contacts with CONTACT."""

    def reply(method, url, **kwargs):
        response = Mock(status_code=200)
        if method == "GET" and url == PREFERENCES_URL:
            response.json.return_value = {
                "global_unsubscribed": False,
                "suppressed": False,
                "suppression_reasons": [],
                "audience_unsubscribed": False,
                "client_unsubscribed": False,
                "categories": [],
                **(preferences or {}),
            }
        else:
            response.json.return_value = CONTACT
        return response

    return reply


def _status_contact(*, exists=True, audience="subscribed", client="subscribed", **flags):
    """A ``GET /api/contacts/status`` body Relay would return for the member."""

    body = {
        "contact_id": 19 if exists else None,
        "exists": exists,
        "verified": True,
        "verified_at": None,
        "email_validation": {"status": "externally_validated"},
        "global_unsubscribed": False,
        "hard_bounced": False,
        "complained": False,
        "audience": {"status": audience},
        "client": {"status": client},
        "can_send_marketing": True,
        "can_send_transactional": True,
    }
    body.update(flags)
    return body


def _status_relay(preferences=None, **contact):
    """Answer the status read with ``contact`` and preferences with ``preferences``.

    Used for the no-new-tick member path, which reads the contact status
    before it may add tags.
    """

    def reply(method, url, **kwargs):
        response = Mock(status_code=200)
        if method == "GET" and url == STATUS_URL:
            response.json.return_value = _status_contact(**contact)
        elif method == "GET" and url == PREFERENCES_URL:
            response.json.return_value = {
                "global_unsubscribed": False,
                "suppressed": False,
                "suppression_reasons": [],
                "audience_unsubscribed": False,
                "client_unsubscribed": False,
                "categories": [],
                **(preferences or {}),
            }
        else:
            response.json.return_value = CONTACT
        return response

    return reply


def _posts(request):
    return [call for call in request.call_args_list if call.args[0] == "POST"]


@override_settings(COMMUNITY_BASE=RELAY_SETTINGS, RELAY_NEWSLETTER_API_KEY=NEWSLETTER_KEY)
class TickedRegistrationPushRuleTests(RegistrationCampaignBase):
    """Double opt-in (2026-12-11): only confirmed newsletter opt-in reaches Relay."""

    def registration(self, *, subscribed=True, confirmed=True, ticked=True, **user_fields):
        from django.utils import timezone

        user = User.objects.create_user(
            username="ticked",
            email="ticked@example.invalid",
            newsletter_subscribed=subscribed,
            **user_fields,
        )
        return CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.course,
            user=user,
            email=user.email,
            name="Ticked",
            country="Germany",
            region="Europe",
            role=CourseRegistration.Role.DATA_ENGINEER,
            accepted_newsletter=ticked,
            email_confirmed=confirmed,
            email_confirmation_confirmed_at=timezone.now() if confirmed else None,
        )

    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_historical_registration_cannot_restore_an_erased_contact(self, request):
        from courses.services.registration_contacts import (
            registration_newsletter_consent,
            sync_registration_to_relay,
        )

        self.campaign.slug = "historical-de"
        self.campaign.save(update_fields=["slug"])
        registration = self.registration(subscribed=True)
        self.assertFalse(registration_newsletter_consent(registration))
        self.assertEqual(sync_registration_to_relay(registration.pk), "skipped")
        request.assert_not_called()

    @patch("community_base.mail.relay.RequestsTransport.request", side_effect=_relay())
    def test_ticked_confirmed_registration_waits_for_account_double_opt_in(self, request):
        from accounts.services.newsletter_consent import confirm_from_token, confirmation_token
        from courses.services.registration_contacts import sync_registration_to_relay

        registration = self.registration(subscribed=False)
        # Unconfirmed account (e.g. social OAuth signup) must NOT be pushed to Relay.
        self.assertEqual(sync_registration_to_relay(registration.pk), "skipped")
        self.assertEqual(_posts(request), [])

        # Clicking newsletter-confirm flips newsletter_subscribed=True and syncs
        # Relay including the course tags.
        with self.captureOnCommitCallbacks(execute=True):
            confirm_from_token(confirmation_token(registration.user))
        registration.user.refresh_from_db()
        self.assertTrue(registration.user.newsletter_subscribed)
        posts = _posts(request)
        self.assertIn(PUSH_TAGS, [call.kwargs["json"]["tags"] for call in posts])

    def test_relay_opt_outs_are_never_overridden(self):
        from courses.services.registration_contacts import sync_registration_to_relay

        cases = {
            "global_unsubscribe": {
                "global_unsubscribed": True,
                "suppression_reasons": ["global_unsubscribed"],
            },
            "audience_unsubscribe": {"audience_unsubscribed": True},
            "client_unsubscribe": {"client_unsubscribed": True},
            "hard_bounce": {"suppressed": True, "suppression_reasons": ["hard_bounce"]},
            "complaint": {"suppressed": True, "suppression_reasons": ["complaint"]},
            "newsletter_category_opt_out": {
                "categories": [{"tag": "newsletter", "label": "Newsletter", "enabled": False}]
            },
        }
        registration = self.registration()
        for reason, preferences in cases.items():
            with self.subTest(reason=reason):
                with patch(
                    "community_base.mail.relay.RequestsTransport.request",
                    side_effect=_relay(preferences),
                ) as request:
                    self.assertEqual(sync_registration_to_relay(registration.pk), reason)
                self.assertEqual(_posts(request), [])

    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_member_without_a_new_tick_never_recreates_a_missing_contact(self, request):
        from courses.services.registration_contacts import sync_registration_to_relay

        # Already active on the site, so the registration form did not ask
        # again (no tick): the local flag is not consent, and Relay holds no
        # contact.  The job must leave Relay as it is -- the missing contact
        # is a reconciliation gap, not something a course visit resurrects.
        request.side_effect = _status_relay(exists=False)
        registration = self.registration(ticked=False)
        self.assertTrue(registration.user.newsletter_subscribed)
        self.assertEqual(sync_registration_to_relay(registration.pk), "missing")
        self.assertEqual(_posts(request), [])

    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_member_without_a_new_tick_gets_course_tags_only(self, request):
        from courses.services.registration_contacts import sync_registration_to_relay

        # Relay still holds the member subscribed: the registration adds its
        # course tags and changes nothing else -- no consent tags, no state.
        request.side_effect = _status_relay()
        registration = self.registration(ticked=False)
        self.assertEqual(sync_registration_to_relay(registration.pk), "synced")
        self.assertEqual(
            [call.args[1] for call in _posts(request)],
            [f"https://relay.example.invalid/api/contacts/19/tags/{tag}" for tag in COURSE_TAGS],
        )

    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_member_tags_respect_what_relay_holds(self, request):
        from courses.services.registration_contacts import sync_registration_to_relay

        registration = self.registration(ticked=False)
        held: dict[str, dict[str, object]] = {
            "global_unsubscribe": {"global_unsubscribed": True},
            "audience_unsubscribe": {"audience": "unsubscribed"},
            "client_unsubscribe": {"client": "unsubscribed"},
            "hard_bounce": {"hard_bounced": True},
            "complaint": {"complained": True},
            # A double opt-in Relay is still waiting for is not a yes.
            "other": {"audience": "pending"},
        }
        for expected, contact in held.items():
            with self.subTest(expected=expected):
                request.side_effect = _status_relay(**contact)
                self.assertEqual(sync_registration_to_relay(registration.pk), expected)
                self.assertEqual(_posts(request), [])

    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_a_new_tick_still_creates_a_missing_contact(self, request):
        from courses.services.registration_contacts import sync_registration_to_relay

        # The double opt-in confirmed this fresh tick: consent pushes even
        # though Relay holds no contact yet -- and the consented path reads
        # the opt-out preferences, never the contact status.
        request.side_effect = _status_relay(exists=False)
        registration = self.registration(subscribed=True)
        self.assertEqual(sync_registration_to_relay(registration.pk), "synced")
        (post,) = _posts(request)
        self.assertEqual(post.kwargs["json"]["tags"], PUSH_TAGS)
        self.assertEqual(
            [call.args[1] for call in request.call_args_list if call.args[0] == "GET"],
            [PREFERENCES_URL],
        )

    @patch("community_base.mail.relay.RequestsTransport.request")
    def test_relay_without_opt_out_flags_is_unknown_not_a_yes(self, request):
        from community_base.mail.relay_contacts import RelayContactsError

        from courses.services.registration_contacts import sync_registration_to_relay

        request.return_value = Mock(status_code=200)
        request.return_value.json.return_value = {
            "global_unsubscribed": False,
            "suppression_reasons": [],
        }
        with self.assertRaises(RelayContactsError):
            sync_registration_to_relay(self.registration().pk)
        self.assertEqual(_posts(request), [])

    @patch("community_base.mail.relay.RequestsTransport.request", side_effect=_relay())
    def test_later_site_opt_out_outranks_the_ticked_box(self, request):
        from datetime import timedelta

        from django.utils import timezone

        from courses.services.registration_contacts import sync_registration_to_relay

        registration = self.registration(subscribed=False)
        User.objects.filter(pk=registration.user_id).update(
            newsletter_preference_changed_at=timezone.now() + timedelta(minutes=1)
        )
        self.assertEqual(sync_registration_to_relay(registration.pk), "skipped")
        request.assert_not_called()

    @patch("community_base.mail.relay.RequestsTransport.request", side_effect=_relay())
    def test_unticked_or_unconfirmed_registration_is_not_pushed(self, request):
        from courses.services.registration_contacts import sync_registration_to_relay

        self.assertEqual(
            sync_registration_to_relay(self.registration(subscribed=False, ticked=False).pk),
            "skipped",
        )
        CourseRegistration.objects.all().delete()
        User.objects.all().delete()
        self.assertEqual(
            sync_registration_to_relay(self.registration(subscribed=False, confirmed=False).pk),
            "skipped",
        )
        request.assert_not_called()

    @patch("community_base.mail.relay.RequestsTransport.request", side_effect=_relay())
    def test_confirmation_click_pushes_the_ticked_box(self, request):
        from courses.registration_confirmation import (
            confirm_registration_by_token,
            issue_confirmation_token,
        )

        registration = self.registration(subscribed=False, confirmed=False)
        with self.captureOnCommitCallbacks(execute=True):
            issue_confirmation_token(registration)
            registration.save()
        token = CourseRegistration.objects.get(pk=registration.pk).email_confirmation_token
        with self.captureOnCommitCallbacks(execute=True):
            _, outcome = confirm_registration_by_token(CourseRegistration, token)
        self.assertEqual(outcome, "confirmed")
        intent = JobIntent.objects.get(handler=HANDLER)
        self.assertEqual(intent.status, JobIntent.Status.SUCCEEDED)
        # The same click also activates the account's consent, which pushes too.
        self.assertIn(PUSH_TAGS, [call.kwargs["json"]["tags"] for call in _posts(request)])
