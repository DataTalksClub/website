"""Relay email layout failures are loud: no generic fallback shell.

The Relay dtc-website layout is ported from the site's pre-Relay package-mail
override (``templates/community_base/mail/email.html``). These tests pin both
halves of that contract from the website side:

1. The committed site shell is the pre-Relay DTC design (black header, DTC
   olive links, a footer that carries the verify/unsubscribe blocks) -- not a
   generic 600px sans-serif fallback shell. The footer has no copyright line
   (owner, 2026-12-11) and renders only when a mail has something to put in
   it. The Relay dtc-website layout is the port of this shell and needs the
   same edit to drop the line in production.
2. When Relay answers preview/send with a missing-layout error, the website
   surfaces it (``RelayMailError`` / dead delivery) instead of rendering any
   local fallback shell.
"""

from __future__ import annotations

from unittest import mock

from community_base import mail
from community_base.jobs.runner import PermanentJobError
from community_base.mail import jobs as mail_jobs
from community_base.mail.backends.ses_local import render_delivery
from community_base.mail.models import EmailDelivery
from community_base.mail.relay import RelayMailClient, RelayMailError
from community_base.testing import FakeRelay, FakeResponse
from django.conf import settings
from django.test import SimpleTestCase, TestCase, override_settings

from core.mail_templates import load_templates


def site_mail_shell_source() -> str:
    from pathlib import Path  # noqa: PLC0415

    path = Path(settings.BASE_DIR) / "templates" / "community_base" / "mail" / "email.html"
    return path.read_text(encoding="utf-8")


class DtcMailShellTests(SimpleTestCase):
    def test_site_shell_is_the_pre_relay_dtc_design(self):
        source = site_mail_shell_source()
        # Pre-Relay DTC design markers (the Relay dtc-website layout ports these).
        self.assertIn("#0a0a0a", source)  # black header
        self.assertIn("#4f6f13", source)  # DTC olive body links
        self.assertIn("#666666", source)  # footer ink
        self.assertIn("#595959", source)  # footer links
        self.assertIn("{{ site_name }}", source)
        self.assertIn("{{ body_html|safe }}", source)
        self.assertIn("footer_note", source)
        self.assertIn("verify_email_url", source)
        self.assertIn("unsubscribe_url", source)

    def test_site_shell_is_not_the_generic_fallback(self):
        source = site_mail_shell_source()
        # The generic fallback is one 600px sans-serif div with no branded
        # header/footer classes; the DTC shell has both.
        self.assertIn(".email-header", source)
        self.assertIn(".email-footer", source)
        self.assertIn("email-wrapper", source)
        self.assertNotIn("font-family: sans-serif;", source)

    def test_site_shell_has_no_copyright_footer_line(self):
        # Owner, 2026-12-11: the header already names the site, so no mail
        # ends with "© DataTalks.Club".
        self.assertNotIn("&copy;", site_mail_shell_source())

    def test_footer_renders_only_when_a_mail_has_something_to_put_in_it(self):
        templates = {item.key: item for item in load_templates()}
        plain = render_delivery(
            EmailDelivery(
                template_key="course-registration-recovered",
                recipient_email="learner@example.com",
            ),
            {"user_name": "Ada", "course_title": "ML Zoomcamp", "course_url": "https://x.invalid/"},
        )
        self.assertNotIn('<div class="email-footer">', plain.html)
        self.assertNotIn("©", plain.html)
        deadline = templates["deadline-reminder"]
        with_note = render_delivery(
            EmailDelivery(template_key="deadline-reminder", recipient_email="learner@example.com"),
            {
                "user_name": "Ada",
                "email_subject": "ML Zoomcamp: Homework 1 is due on Monday",
                "intro_text": "Please submit Homework 1 for ML Zoomcamp.",
                "deadline": "Monday",
                "action_text": "Submit homework",
                "action_url": "https://x.invalid/",
            },
        )
        self.assertIn('<div class="email-footer">', with_note.html)
        self.assertIn(deadline.footer_note, with_note.html)
        self.assertNotIn("©", with_note.html)

    def test_every_purpose_renders_inside_the_dtc_shell(self):
        template = {item.key: item for item in load_templates()}["course-registration-recovered"]
        delivery = EmailDelivery(
            template_key=template.key,
            recipient_email="learner@example.com",
        )
        rendered = render_delivery(
            delivery,
            {
                "user_name": "Ada",
                "course_title": "ML Zoomcamp",
                "requires_approval": False,
                "course_url": "https://courses.datatalks.club/ml-zoomcamp/",
                "site_name": "DataTalks.Club",
                "site_url": "https://datatalks.club",
            },
        )
        self.assertIn("DataTalks.Club", rendered.html)
        self.assertIn("#4f6f13", rendered.html)
        self.assertIn("You're registered for", rendered.subject)


class RelayLayoutFailureTests(TestCase):
    def _client(self):
        transport = FakeRelay()
        return (
            RelayMailClient("https://relay.invalid", "relay-test-key", transport=transport),
            transport,
        )

    def test_preview_missing_layout_raises_instead_of_fallback(self):
        client, transport = self._client()
        transport.next_response = FakeResponse(
            400, {"error": {"code": "validation_error", "fields": {"layout": "not_found"}}}
        )
        with self.assertRaises(RelayMailError):
            client.preview_template("course-registration-recovered", {"user_name": "Ada"})

    def test_send_missing_layout_raises_instead_of_fallback(self):
        client, transport = self._client()
        transport.next_response = FakeResponse(
            400, {"error": {"code": "validation_error", "fields": {"layout": "not_found"}}}
        )
        delivery = EmailDelivery(
            template_key="course-registration-recovered",
            recipient_email="learner@example.com",
            idempotency_key="layout-fail-send",
            template_version=1,
        )
        with self.assertRaises(RelayMailError):
            client.send(delivery, context={"user_name": "Ada"})

    def test_relay_deliver_marks_dead_and_raises_on_layout_error(self):
        transport = FakeRelay()
        client = RelayMailClient("https://relay.invalid", "relay-test-key", transport=transport)
        delivery = mail.send(
            purpose="course-registration-recovered",
            to="learner@example.com",
            context={
                "user_name": "Ada",
                "course_title": "ML Zoomcamp",
                "requires_approval": False,
                "course_url": "https://courses.datatalks.club/ml-zoomcamp/",
            },
            idempotency_key="layout-fail-deliver",
        )
        transport.next_response = FakeResponse(
            400, {"error": {"code": "validation_error", "fields": {"layout": "not_found"}}}
        )
        settings_value = {**settings.COMMUNITY_BASE, "MAIL_BACKEND": "relay"}
        with (
            override_settings(COMMUNITY_BASE=settings_value),
            mock.patch("community_base.mail.backends.relay.configured_client", return_value=client),
            self.assertRaises(PermanentJobError),
        ):
            mail_jobs.deliver(None, {"delivery_id": str(delivery.id)})
        delivery.refresh_from_db()
        # Loud and terminal: dead, never provider-accepted, no fallback render.
        self.assertEqual(delivery.state, EmailDelivery.State.DEAD)
        self.assertNotEqual(delivery.state, EmailDelivery.State.PROVIDER_ACCEPTED)
