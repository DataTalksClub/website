"""No mail leaves with a context its template is known to refuse.

Relay answers a send that lacks a required key with HTTP 400 and the delivery
goes dead.  It happened twice in ten days (2,003 event confirmations without
``slack_url``; 46 re-sent course mails without ``download_title`` or
``slack_url``), each time in a sender whose own tests passed.  These tests
close the class: every sender in the source tree is found and must pass its
context through ``core.mail_required``, which fails the suite at the sender
and, in production, stops the delivery with a named reason instead of sending
a request that is known to fail.
"""

from __future__ import annotations

import re
import tempfile
import textwrap
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from community_base.jobs.models import JobIntent
from community_base.mail.models import EmailDelivery
from django.conf import settings
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from core import mail_required
from core.dead_work import build_report, render
from core.mail_context import resolve_mail_context
from core.mail_required import (
    MailContextError,
    checked_batch_context,
    checked_context,
    missing_required,
    required_keys,
)
from core.mail_sender_audit import Sender, find_senders, source_files
from core.mail_templates import load_templates
from core.models import MailTemplatePublication, RelayRequestFailure
from course_management.package_mail import send_package_mail

ROOT = Path(settings.BASE_DIR)
COURSE_REGISTERED = {
    "course_title": "Data Engineering Zoomcamp 2027",
    "course_url": "https://datatalks.club/courses/de-zoomcamp/2027",
    "slack_url": "https://datatalks.club/community/slack/join/",
}
#: Functions that build an ``EmailDelivery`` in memory only to render it; no
#: row is written and nothing is sent, so there is nothing to check.
RENDER_ONLY = {
    "core/mail_render_fixtures.py:render_package_template",
    "course_management/package_mail_preview.py:preview_cohort_package_mail",
}


class RequiredKeysTests(SimpleTestCase):
    def test_a_key_is_missing_when_absent_none_or_an_empty_string_as_relay_judges_it(self):
        self.assertEqual(missing_required("course-registered", COURSE_REGISTERED), [])
        for broken in ({}, {"slack_url": None}, {"slack_url": ""}):
            context = {**COURSE_REGISTERED, **broken}
            if not broken:
                del context["slack_url"]
            self.assertEqual(missing_required("course-registered", context), ["slack_url"])
        # Relay accepts 0 and False: they are values.
        self.assertEqual(
            missing_required("course-registered", {**COURSE_REGISTERED, "slack_url": 0}), []
        )

    def test_optional_and_built_in_names_and_unknown_purposes_require_nothing(self):
        required = required_keys("course-registered")
        self.assertIn("slack_url", required)
        for name in ("start_date", "user_name", "site_name", "resend_note"):
            self.assertNotIn(name, required)
        self.assertEqual(missing_required("no-such-purpose", {}), [])

    def test_the_helper_fails_the_test_suite_and_names_the_purpose_and_the_key(self):
        self.assertTrue(settings.MAIL_REQUIRED_CONTEXT_STRICT)
        context = {key: value for key, value in COURSE_REGISTERED.items() if key != "slack_url"}
        with self.assertRaises(MailContextError) as raised:
            checked_context("course-registered", context)
        self.assertEqual(raised.exception.purpose, "course-registered")
        self.assertEqual(raised.exception.missing, ["slack_url"])
        self.assertIn("slack_url", str(raised.exception))
        self.assertIs(checked_context("course-registered", COURSE_REGISTERED), COURSE_REGISTERED)

    def test_a_batch_is_judged_by_the_shared_context_plus_each_members_metadata(self):
        shared = {"course_title": "DE", "course_url": "https://datatalks.club/c"}
        complete = [{"email": "a@example.com", "metadata": {"slack_url": "https://x.test/"}}]
        self.assertIs(checked_batch_context("course-registered", shared, complete), shared)
        with self.assertRaises(MailContextError) as raised:
            checked_batch_context(
                "course-registered", shared, [*complete, {"email": "b@example.com"}]
            )
        self.assertEqual(raised.exception.missing, ["slack_url"])

    @override_settings(MAIL_REQUIRED_CONTEXT_STRICT=False)
    def test_outside_tests_the_helper_logs_the_purpose_and_key_and_does_not_raise(self):
        context = {"course_title": "DE", "course_url": "https://datatalks.club/c"}
        with self.assertLogs("core.mail_required", level="ERROR") as logs:
            self.assertIs(checked_context("course-registered", context), context)
            checked_batch_context("course-registered", context, [{"email": "a@example.com"}])
        self.assertEqual(len(logs.records), 2)
        for record in logs.records:
            self.assertEqual(record.getMessage(), "mail_required_context_missing")
            self.assertEqual(record.__dict__["mail_purpose"], "course-registered")
            self.assertEqual(record.__dict__["missing_keys"], "slack_url")


class SendHelperTests(TestCase):
    def test_send_package_mail_refuses_an_incomplete_context_before_any_row_is_written(self):
        with self.assertRaises(MailContextError):
            send_package_mail(
                purpose="course-interest-confirm",
                to="reader@example.com",
                context={"course_title": "DE", "confirm_url": "https://datatalks.club/x"},
                idempotency_key="course-interest-confirm:1:abcd",
            )
        self.assertFalse(EmailDelivery.objects.exists())


@override_settings(MAIL_REQUIRED_CONTEXT_STRICT=False)
class DeliverGuardTests(TestCase):
    """Production: the delivery is stopped and explained, and no request is sent."""

    PURPOSE = "course-registered"
    INCOMPLETE = {"course_title": "DE", "course_url": "https://datatalks.club/c"}

    def publish(self, version: int) -> None:
        template = next(item for item in load_templates() if item.key == self.PURPOSE)
        MailTemplatePublication.objects.update_or_create(
            key=self.PURPOSE,
            defaults={
                "version": version,
                "source_version": version,
                "source_digest": template.source_digest(),
            },
        )

    def queue(self, context: dict, key: str = "course-registered:77") -> EmailDelivery:
        with self.assertLogs("core.mail_required", level="ERROR"):
            return send_package_mail(
                purpose=self.PURPOSE,
                to="learner-private@example.com",
                context=context,
                idempotency_key=key,
            )

    def test_an_incomplete_delivery_dies_with_a_named_reason_and_reaches_no_backend(self):
        self.publish(13)
        with (
            patch("community_base.mail.jobs.get_backend") as backend,
            self.captureOnCommitCallbacks(execute=True),
        ):
            delivery = self.queue(self.INCOMPLETE)

        backend.assert_not_called()
        delivery.refresh_from_db()
        self.assertEqual(delivery.state, EmailDelivery.State.DEAD)
        self.assertEqual(delivery.reason_code, "missing_required_context")
        failure = RelayRequestFailure.objects.get(idempotency_key=delivery.idempotency_key)
        self.assertEqual(
            (failure.method, failure.status, failure.error_code, failure.detail),
            ("LOCAL", None, "missing_required_context", "context.slack_url=required"),
        )
        job = JobIntent.objects.get(handler="cb_mail.deliver")
        self.assertEqual((job.status, job.last_error), ("dead", "mail_context_incomplete"))

        # The dead-work alert names the purpose and the key, never the person.
        report = build_report(timezone.now() + timedelta(hours=1), digest=True)
        assert report is not None
        _, body = render(report)
        self.assertIn("course-registered", body)
        self.assertIn("missing_required_context", body)
        self.assertIn("1 x not sent context.slack_url=required", body)
        self.assertNotIn("learner-private", body)

    def test_a_complete_delivery_is_sent_and_costs_the_check_no_query(self):
        self.publish(13)
        with self.captureOnCommitCallbacks(execute=True):
            delivery = send_package_mail(
                purpose=self.PURPOSE,
                to="learner@example.com",
                context=COURSE_REGISTERED,
                idempotency_key="course-registered:78",
            )
        delivery.refresh_from_db()
        self.assertEqual(delivery.state, EmailDelivery.State.PROVIDER_ACCEPTED)
        self.assertFalse(RelayRequestFailure.objects.exists())
        with self.assertNumQueries(0):
            mail_required.refuse_incomplete(delivery, COURSE_REGISTERED)

    def test_a_delivery_that_pins_an_older_template_version_is_left_to_relay(self):
        # Queued before a release added the key: Relay renders the pinned,
        # older version, which does not require it.
        self.publish(12)
        with self.captureOnCommitCallbacks() as callbacks:
            delivery = self.queue(self.INCOMPLETE)
        self.publish(13)
        for callback in callbacks:
            callback()
        delivery.refresh_from_db()
        self.assertEqual(delivery.template_version, 12)
        self.assertEqual(delivery.state, EmailDelivery.State.PROVIDER_ACCEPTED)
        self.assertFalse(RelayRequestFailure.objects.exists())

    def test_resolving_a_context_outside_the_delivery_job_stops_nothing(self):
        # A preview, the canary and each member of a batch resolve a context too.
        self.publish(13)
        with self.captureOnCommitCallbacks():
            delivery = self.queue(self.INCOMPLETE)
        resolved = resolve_mail_context(delivery=delivery, context=dict(self.INCOMPLETE))
        self.assertNotIn("slack_url", resolved)
        delivery.refresh_from_db()
        self.assertEqual(delivery.state, EmailDelivery.State.PENDING)
        self.assertFalse(RelayRequestFailure.objects.exists())


class EverySenderTests(SimpleTestCase):
    """The source tree, read once: every sender and every purpose."""

    senders: list[Sender]
    required: dict[str, set[str]]

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.senders = find_senders(ROOT)
        cls.required = {item.key: set(item.required_context) for item in load_templates()}

    def test_the_audit_sees_the_senders_this_site_is_known_to_have(self):
        self.assertGreater(len(self.senders), 50)
        seen = {(sender.where, sender.kind, sender.purpose) for sender in self.senders}
        for known in (
            ("courses/services/registration_flow.py:send_registered_mail", "helper"),
            ("accounts/services/course_interest.py:send_confirmation_mail", "helper"),
            ("event_registrants/signup_events.py:_send_one_confirmation", "helper"),
            ("onboarding/jobs.py:queue_mail", "row"),
            ("onboarding/services.py:_send_verify_mail", "wrapper"),
            ("accounts/auth.py:_send_account_package_mail", "row"),
            ("events/launch_mail.py:_prepare_deliveries", "direct"),
            ("courses/deadline_reminder_payloads.py:submit_reminder_event", "batch"),
        ):
            self.assertTrue(any(item[:2] == known for item in seen), known)
        self.assertIn(
            (
                "courses/services/registration_flow.py:send_registered_mail",
                "helper",
                "course-registered",
            ),
            seen,
        )

    def test_every_sender_passes_its_context_through_the_required_key_check(self):
        unchecked = {sender.where for sender in self.senders if not sender.checked}
        self.assertEqual(
            unchecked - RENDER_ONLY,
            set(),
            "These functions record or submit a mail without core.mail_required: use "
            "send_package_mail, or call checked_context / checked_batch_context first.",
        )
        # An entry that no longer matches a function is a stale exemption.
        self.assertEqual(RENDER_ONLY - unchecked, set())

    def test_every_purpose_a_sender_names_has_a_template(self):
        unknown = {
            f"{sender.where} -> {sender.purpose}"
            for sender in self.senders
            if sender.purpose is not None and sender.purpose not in self.required
        }
        self.assertEqual(unknown, set())

    def test_every_literal_context_carries_every_key_its_template_requires(self):
        literal = 0
        short = set()
        for sender in self.senders:
            if sender.purpose is None or sender.literal_keys is None:
                continue
            literal += 1
            lacking = self.required.get(sender.purpose, set()) - sender.literal_keys
            if lacking:
                short.add(f"{sender.where} -> {sender.purpose}: {sorted(lacking)}")
        self.assertGreater(literal, 15)
        self.assertEqual(short, set())

    def test_every_template_is_named_by_the_code_that_sends_it(self):
        # A purpose built at run time (an allauth mail, an Academy request)
        # is not resolved above; its key must still be in the source, so a
        # template nobody sends does not stay in the Relay catalog unseen.
        resolved = {sender.purpose for sender in self.senders}
        source = "\n".join(path.read_text(encoding="utf-8") for path in source_files(ROOT))
        orphans = {
            key
            for key in set(self.required) - resolved
            if f'"{key}"' not in source and f"'{key}'" not in source
        }
        self.assertEqual(orphans, set())


class TemplateOptionalKeyTests(SimpleTestCase):
    """A key the body itself treats as possibly empty must not be required."""

    #: The body guards the link, but the mail is nothing without it: every
    #: caller issues a token first (``send_registration_confirmation_mail``).
    GUARDED_BUT_REQUIRED = {("course-registration-confirmation", "confirmation_url")}

    def test_a_key_the_template_tests_for_emptiness_is_declared_optional(self):
        # ``{% if key %}...{{ key }}...{% endif %}`` says the sender may leave
        # the key empty; Relay refuses an empty required key all the same.
        # Five templates had such keys until 19 December 2026.
        tested = re.compile(r"\{%\s*(?:if|elif)\s+(?:not\s+)?([a-zA-Z_][a-zA-Z0-9_]*)\s*%\}")
        found = set()
        for template in load_templates():
            names = set(tested.findall(f"{template.subject}\n{template.body}"))
            for name in names & set(template.required_context):
                found.add((template.key, name))
        self.assertEqual(found - self.GUARDED_BUT_REQUIRED, set())
        self.assertEqual(self.GUARDED_BUT_REQUIRED - found, set())

    def test_the_keys_that_were_wrongly_required_are_optional_now(self):
        optional = {item.key: set(item.optional_context) for item in load_templates()}
        self.assertIn("course_title", optional["course-interest-confirm"])
        self.assertLessEqual(
            {"submitted_fields_text", "submitted_answers_text"},
            optional["homework-submission-confirmation"],
        )
        self.assertIn("submitted_fields_text", optional["project-submission-confirmation"])
        self.assertLessEqual({"github_link", "commit_id"}, optional["project-score-notification"])
        self.assertIn("submitted_at", optional["peer-review-assignment"])


class AuditSelfTests(SimpleTestCase):
    """The audit must notice the two ways a sender goes wrong."""

    def audit(self, body: str):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "shop").mkdir()
            (root / "shop" / "mailers.py").write_text(textwrap.dedent(body), encoding="utf-8")
            return find_senders(root)

    def test_a_direct_send_without_the_check_is_reported_unchecked(self):
        senders = self.audit(
            """
            from community_base.mail import send
            from community_base.mail.models import EmailDelivery

            PURPOSE = "course-registered"

            def bare(to):
                return send(PURPOSE, to, {"course_title": "DE"}, "key")

            def row(to, context):
                return EmailDelivery(purpose=PURPOSE, recipient_email=to, context_data=context)

            def batch(members):
                return submit_transient_list(template_key=PURPOSE, context={}, members=members)

            def guarded(to, context):
                return send(PURPOSE, to, checked_context(PURPOSE, context), "key")
            """
        )
        self.assertEqual(
            [(item.function, item.kind, item.purpose, item.checked) for item in senders],
            [
                ("bare", "direct", "course-registered", False),
                ("row", "row", "course-registered", False),
                ("batch", "batch", "course-registered", False),
                ("guarded", "direct", "course-registered", True),
            ],
        )
        self.assertEqual(senders[0].literal_keys, frozenset({"course_title"}))

    def test_a_literal_context_and_a_spread_are_told_apart(self):
        senders = self.audit(
            """
            from course_management.package_mail import send_package_mail

            def literal(to):
                send_package_mail(purpose="x", to=to, context={"a": 1, "b": 2}, idempotency_key="k")

            def spread(to, base):
                send_package_mail(purpose="x", to=to, context={**base, "a": 1}, idempotency_key="k")
            """
        )
        self.assertEqual(senders[0].literal_keys, frozenset({"a", "b"}))
        self.assertIsNone(senders[1].literal_keys)
