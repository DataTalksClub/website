"""The D1.2b package-mail migration contracts, updated for D1.2ca.

The outbox enqueue path is gone and the grep gate keeps it gone. Category
opt-outs are fields on the site user; the site resolver suppresses on an
explicit opt-out and allows everything else (Relay-side global unsubscribe
still applies on top).
"""

from community_base.mail.models import EmailDelivery
from django.test import TestCase

from accounts.models import User
from course_management.mail_preferences import resolve_mail_preference
from course_management.package_mail import send_package_mail


def enqueue_symbol():
    # Composed so this negative test does not itself match the grep gate it
    # encodes.
    return "enqueue_" + "datamailer_outbox_event"


def repository_python_files():
    from pathlib import Path

    root = Path("course_management")
    for path in root.rglob("*.py"):
        if "migrations" in path.parts or "__pycache__" in path.parts:
            continue
        yield path


class OutboxEnqueueGateTest(TestCase):
    def test_no_enqueue_path_remains_outside_migrations(self):
        symbol = enqueue_symbol()
        offenders = [
            str(path)
            for path in repository_python_files()
            if symbol in path.read_text(encoding="utf-8")
        ]
        self.assertEqual(offenders, [])


class MailPreferenceResolverTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="resolver@example.com",
            email="resolver@example.com",
            password="test",
        )

    def resolve(
        self,
        purpose="homework-score-notification",
        category="submission-results",
        to=None,
        user="default",
    ):
        return resolve_mail_preference(
            purpose=purpose,
            category=category,
            to=to if to is not None else self.user.email,
            user=self.user if user == "default" else user,
        )

    def test_an_explicit_opt_out_suppresses_its_category(self):
        self.user.email_deadline_reminders = False
        self.user.save(update_fields=["email_deadline_reminders"])

        decision = self.resolve(category="deadline-reminders")

        self.assertNotEqual(decision, True)

    def test_an_unset_field_allows(self):
        self.assertIsNone(self.user.email_course_updates)
        self.assertIs(self.resolve(category="course-updates"), True)

    def test_a_userless_send_is_allowed(self):
        self.user.email_deadline_reminders = False
        self.user.save(update_fields=["email_deadline_reminders"])

        self.assertIs(self.resolve(user=None), True)

    def test_an_unknown_category_is_allowed(self):
        self.assertIs(self.resolve(category="transactional"), True)

    def test_no_category_is_allowed(self):
        self.assertIs(self.resolve(category=""), True)

    def test_transactional_dry_run_suppresses_every_send(self):
        with self.settings(RELAY_TRANSACTIONAL_DRY_RUN=True):
            from core.runtime_config import reset_runtime_settings_cache

            reset_runtime_settings_cache()
            try:
                self.assertEqual(
                    self.resolve(category="deadline-reminders"), "transactional_dry_run"
                )
                self.assertEqual(self.resolve(category="", user=None), "transactional_dry_run")
                self.assertEqual(self.resolve(category="transactional"), "transactional_dry_run")
            finally:
                reset_runtime_settings_cache()

    def test_live_sends_stay_allowed_when_dry_run_is_off(self):
        with self.settings(RELAY_TRANSACTIONAL_DRY_RUN=False):
            from core.runtime_config import reset_runtime_settings_cache

            reset_runtime_settings_cache()
            try:
                self.assertIs(self.resolve(category="transactional"), True)
            finally:
                reset_runtime_settings_cache()


class PackageSendDurableRecordTest(TestCase):
    def test_a_send_records_one_durable_delivery(self):
        User.objects.create_user(
            username="worker",
            email="worker@example.com",
            password="password",
        )
        send_package_mail(
            purpose="slack-access",
            to="worker@example.com",
            context={
                "invite_url": "https://s.example.com",
                "expires_at": "20 December 2026, 10:00 UTC",
                "request_url": "https://datatalks.club/community/slack/",
            },
            idempotency_key="slack-access:durable",
        )

        delivery = EmailDelivery.objects.get()
        self.assertEqual(delivery.state, EmailDelivery.State.PENDING)
        self.assertEqual(
            delivery.context_data["invite_url"],
            "https://s.example.com",
        )
