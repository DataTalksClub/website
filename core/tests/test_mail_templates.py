"""The email_templates/ source of truth and its Relay mirror (D1.2a).

Every DTC purpose must render from the committed markdown through the
package renderer with nothing more than the documented synthetic context,
and the deploy's import step must publish exactly the drafts those files
define - once, not on every deploy.
"""

from __future__ import annotations

from io import StringIO
from unittest import mock

from community_base import mail
from community_base.mail import jobs as mail_jobs
from community_base.mail.backends.ses_local import TEMPLATE_KEY_PATTERN, render_delivery
from community_base.mail.models import EmailDelivery
from community_base.mail.relay import RelayMailClient
from community_base.testing import FakeRelay
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.template import Context, Template
from django.test import SimpleTestCase, TestCase, override_settings

from core import mail_templates
from core.mail_render_fixtures import CONTEXT_OVERRIDES
from core.models import MailTemplatePublication

#: The five DTC purposes the plan commits as the initial catalog, plus the
#: application-review purposes mirroring CMP intake 4d0452a8.
EXPECTED_KEYS = frozenset(
    {
        "academy-recording",
        "academy-signup-confirm",
        "academy-syllabus",
        "account-already-exists",
        "account-password-changed",
        "account-password-reset",
        "account-verify-email",
        "application-approved",
        "application-rejected",
        "certificate-ready",
        "course-announcement",
        "cohort-session-invitation",
        "course-interest-confirm",
        "course-cohort-announced",
        "course-registered",
        "course-registered-self-paced",
        "course-registration-claim",
        "course-registration-confirmation",
        "course-registration-pending",
        "course-registration-recovered",
        "deadline-reminder",
        "registration-digest-operator",
        "enrollment-confirmation",
        "event-launch",
        "event-stream-calendar-update",
        "event-registration-confirmed",
        "event-registration-verify",
        "event-reminder",
        "newsletter-confirm",
        "onboarding-completed",
        "onboarding-verify",
        "ops-alert",
        "ops-mail-canary",
        "homework-score-notification",
        "homework-submission-confirmation",
        "peer-review-assignment",
        "project-score-notification",
        "project-submission-confirmation",
        "slack-access",
        "slack-application-decision",
        "slack-appeal-approved",
        "slack-appeal-declined",
        "slack-join-ban-request",
        "slack-join-suspended",
        "slack-pending-reminder",
        "survey-tree",
        "service_announcement",
        "series-registration-confirmed",
        "series-session-added",
    }
)

#: One design for every mail (owner, 2026-12-11): plain text only, no em
#: dashes, and one two-line sign-off. The Academy mails and the download's
#: Weekly opt-in are written in Alexey's voice.
SITE_SIGN_OFF = "Best,<br>\nThe {{ site_name }} team"
ALEXEY_SIGN_OFF = "Best,<br>\nAlexey"
ALEXEY_SIGNED = frozenset(
    {
        "academy-recording",
        "academy-signup-confirm",
        "academy-syllabus",
        "course-interest-confirm",
        "survey-tree",
    }
)
#: No "Best," sign-off: the owner's literal pending-reminder copy (it ends
#: "See you in Slack," plus the team) and the operator-only mails.
NO_SIGN_OFF = frozenset(
    {
        "slack-pending-reminder",
        "ops-alert",
        "ops-mail-canary",
        "registration-digest-operator",
        "slack-join-ban-request",
    }
)
#: The one inbox paragraph of every double opt-in mail: the same plain text,
#: never a heading, a bold lead-in or a numbered list.
INBOX_TIPS = (
    "If this email landed in Spam, mark it as Not spam. If it landed in "
    "Promotions, move it to Primary. A short reply, like "
    '"Looking forward to learning", also tells your email provider that you '
    "want to hear from us. Only the button confirms your email."
)
INBOX_TIPS_PURPOSES = frozenset(
    {
        "account-verify-email",
        "course-registration-confirmation",
        "course-registration-pending",
        "newsletter-confirm",
        "onboarding-verify",
        "survey-tree",
    }
)


class TemplateCatalogTests(SimpleTestCase):
    def test_the_five_purposes_are_committed_under_valid_keys(self):
        templates = mail_templates.load_templates()
        self.assertEqual({template.key for template in templates}, EXPECTED_KEYS)
        for template in templates:
            with self.subTest(template=template.key):
                self.assertGreater(len(template.subject), 0)
                self.assertGreater(len(template.body), 0)
                self.assertGreater(len(template.name), 0)
                self.assertTrue(TEMPLATE_KEY_PATTERN.fullmatch(template.key))

    def test_every_purpose_declares_its_send_context(self):
        for template in mail_templates.load_templates():
            with self.subTest(template=template.key):
                self.assertGreater(
                    len(template.required_context),
                    0,
                    "a purpose without extra context must say so deliberately",
                )
                self.assertEqual(
                    template.required_context,
                    tuple(sorted(template.required_context)),
                )


class OneMailDesignTests(SimpleTestCase):
    """Every purpose reads as one design: plain, unbolded, no dashes."""

    def test_no_bold_heading_or_dash_in_any_subject_or_body(self):
        for template in mail_templates.load_templates():
            with self.subTest(template=template.key):
                source = f"{template.subject}\n{template.body}"
                self.assertNotIn("**", source)
                for dash in ("—", "–", " - "):
                    self.assertNotIn(dash, source)
                self.assertFalse(
                    [line for line in template.body.splitlines() if line.startswith("#")]
                )

    def test_nothing_renders_bold_as_a_heading_or_with_a_dash(self):
        for template in mail_templates.load_templates():
            with self.subTest(template=template.key):
                delivery = EmailDelivery(
                    template_key=template.key, recipient_email="learner@example.com"
                )
                rendered = render_delivery(
                    delivery, {**RenderTests()._sentinel_context(template), **CONTEXT_OVERRIDES}
                )
                for markup in ("<strong>", "<b>", "<h1", "<h2", "<h3", "—"):
                    self.assertNotIn(markup, rendered.body_html)

    def test_every_purpose_ends_with_the_shared_sign_off_or_none(self):
        for template in mail_templates.load_templates():
            with self.subTest(template=template.key):
                body = template.body.rstrip()
                if template.key in NO_SIGN_OFF:
                    self.assertNotIn("Best,<br>", body)
                    continue
                expected = ALEXEY_SIGN_OFF if template.key in ALEXEY_SIGNED else SITE_SIGN_OFF
                self.assertTrue(body.endswith(expected), body[-80:])
                self.assertEqual(body.count("Best,<br>"), 1)

    def test_every_double_opt_in_mail_carries_the_one_inbox_paragraph(self):
        for template in mail_templates.load_templates():
            with self.subTest(template=template.key):
                carries = template.key in INBOX_TIPS_PURPOSES
                self.assertEqual(INBOX_TIPS in template.body, carries)
                self.assertEqual("Not spam" in template.body, carries)


class RenderTests(SimpleTestCase):
    def _sentinel_context(self, template):
        # The #670 pending reminder keeps the owner's literal "Hi there," and
        # greets no one by name; every other purpose greets with {{ user_name }}.
        context = {} if template.key == "slack-pending-reminder" else {"user_name": "Q1Z"}
        for position, key in enumerate(template.required_context, start=2):
            context[key] = f"Q{position}Z"
        return context

    def test_every_purpose_renders_from_email_templates(self):
        for template in mail_templates.load_templates():
            with self.subTest(template=template.key):
                context = self._sentinel_context(template)
                delivery = EmailDelivery(
                    template_key=template.key,
                    recipient_email="learner@example.com",
                )
                rendered = render_delivery(delivery, context)
                combined = f"{rendered.subject}\n{rendered.body_html}"
                for key, sentinel in context.items():
                    self.assertIn(sentinel, combined, f"{{{{ {key} }}}} never rendered")
                self.assertIn("DataTalks.Club", rendered.html)

    def test_service_announcement_renders_the_operators_markdown_and_subject(self):
        # The community-base batch context (mail.announcements): subject and
        # the operator's Markdown body, plus the recipient's own context.
        delivery = EmailDelivery(
            template_key="service_announcement", recipient_email="learner@example.invalid"
        )
        rendered = render_delivery(
            delivery,
            {
                "user_name": "Ada",
                "subject": "Office hours moved to Thursday",
                "body": "This week's **office hours** move to Thursday & the link is unchanged.",
                "body_html": "<p>unused by the DTC template</p>",
                "course_title": "Data Engineering Zoomcamp",
            },
        )
        self.assertEqual(rendered.subject, "Office hours moved to Thursday")
        self.assertIn("<strong>office hours</strong>", rendered.body_html)
        self.assertIn("Thursday &amp; the link", rendered.body_html)
        self.assertIn("Hi Ada,", rendered.body_html)


class ImportMailTemplatesTests(TestCase):
    def _client(self):
        transport = FakeRelay()
        client = RelayMailClient("https://relay.example.com", "relay-test-key", transport=transport)
        return client, transport

    def _run(self, client, *arguments):
        with mock.patch(
            "core.management.commands.import_mail_templates.relay_client",
            return_value=client,
        ):
            output = StringIO()
            call_command("import_mail_templates", *arguments, stdout=output)
        return output.getvalue()

    @staticmethod
    def _seed_published_content(client, transport):
        # Real Relay stores each published version with its rendered
        # contract; the fake's publish only bumps the number. Seed the real
        # shape so the unchanged check compares published content.
        drafts = {template.key: template.draft() for template in mail_templates.load_templates()}
        for key, draft in drafts.items():
            stored = transport.templates[key]
            stored["versions"] = [
                {
                    "template_key": key,
                    "version": stored["latest_version"],
                    "status": "published",
                    "subject": draft["subject"],
                    "markdown_body": draft["markdown_body"],
                    "required_context": draft["required_context"],
                }
            ]

    def test_first_mirror_publishes_every_purpose(self):
        client, _ = self._client()
        output = self._run(client)

        drafts = {template.key: template.draft() for template in mail_templates.load_templates()}
        self.assertEqual(set(drafts), EXPECTED_KEYS)
        for key, draft in drafts.items():
            self.assertIn(f"published: {key}", output)
            stored = {template["key"]: template for template in client.templates()}[key]
            for field, value in draft.items():
                self.assertEqual(stored[field], value)
        published = client.template_versions("deadline-reminder")
        self.assertEqual(published[0]["version"], 1)
        # The catalog answers with the versions it assigned; the mirror
        # records one row per shipped purpose so durable sends pin exactly
        # what a Relay render will validate against.
        self.assertEqual(
            {row.key: row.version for row in MailTemplatePublication.objects.all()},
            {key: 1 for key in EXPECTED_KEYS},
        )

    def test_second_mirror_publishes_nothing(self):
        client, transport = self._client()
        self._run(client)
        self._seed_published_content(client, transport)
        puts_after_first = [call for call in transport.calls if call[0] == "PUT"]

        output = self._run(client)

        self.assertEqual([call for call in transport.calls if call[0] == "PUT"], puts_after_first)
        self.assertNotIn("published:", output)
        for template in mail_templates.load_templates():
            self.assertIn(f"unchanged: {template.key}", output)
        self.assertEqual(
            {row.key: row.version for row in MailTemplatePublication.objects.all()},
            {key: 1 for key in EXPECTED_KEYS},
        )

    def test_draft_matches_the_relay_transactional_shape(self):
        # Relay's transactional template API stores ``markdown_body`` (what
        # a send renders) and has no ``body`` key. Sending ``body`` would
        # blank every template and differ forever, republishing each run.
        for template in mail_templates.load_templates():
            with self.subTest(template=template.key):
                draft = template.draft()
                self.assertEqual(
                    set(draft),
                    {"name", "subject", "markdown_body", "required_context"},
                )
                self.assertEqual(draft["markdown_body"], template.body)

    def test_mirror_is_stable_against_real_relay_stored_shape(self):
        # The fake stores the PUT verbatim; real Relay answers with
        # template_payload (extra keys, ``markdown_body``). Seed the real
        # shape and require the mirror to publish nothing.
        client, transport = self._client()
        self._run(client)
        for key, stored in transport.templates.items():
            transport.templates[key] = {
                "key": key,
                "client": "website",
                "name": stored["name"],
                "description": "",
                "subject": stored["subject"],
                "html_body": "",
                "text_body": "",
                "markdown_body": stored["markdown_body"],
                "category": "",
                "required_context": stored["required_context"],
                "example_context": {},
                "default_sender_id": "",
                "latest_version": 1,
                "is_transactional": True,
                "is_active": True,
            }
        self._seed_published_content(client, transport)
        puts_after_first = [call for call in transport.calls if call[0] == "PUT"]

        output = self._run(client)

        self.assertEqual([call for call in transport.calls if call[0] == "PUT"], puts_after_first)
        self.assertNotIn("published:", output)
        for template in mail_templates.load_templates():
            self.assertIn(f"unchanged: {template.key}", output)

    def test_a_drifted_remote_draft_over_an_unchanged_file_is_left_alone(self):
        # The file has not changed since the last mirror, so a different
        # Relay draft is an edit made with the Relay CLI (intake 3aed1d2b):
        # the deploy neither overwrites it nor publishes, and sends keep the
        # recorded version until such an edit is published.
        client, transport = self._client()
        self._run(client)
        self._seed_published_content(client, transport)
        transport.templates["slack-access"]["subject"] = "edited subject"
        puts_after_first = [call for call in transport.calls if call[0] == "PUT"]

        output = self._run(client)

        self.assertIn("unchanged: slack-access", output)
        self.assertEqual([call for call in transport.calls if call[0] == "PUT"], puts_after_first)
        stored = {template["key"]: template for template in client.templates()}
        self.assertEqual(stored["slack-access"]["subject"], "edited subject")
        self.assertEqual(
            {row.key: row.version for row in MailTemplatePublication.objects.all()}["slack-access"],
            1,
        )

    def test_a_drifted_remote_draft_is_republished_when_the_file_changed(self):
        client, transport = self._client()
        self._run(client)
        self._seed_published_content(client, transport)
        transport.templates["slack-access"]["subject"] = "stale subject"
        MailTemplatePublication.objects.filter(key="slack-access").update(source_digest="0" * 64)

        output = self._run(client)

        self.assertIn("published: slack-access", output)
        stored = {template["key"]: template for template in client.templates()}
        self.assertNotEqual(stored["slack-access"]["subject"], "stale subject")
        self.assertIn("unchanged: deadline-reminder", output)
        # The republished purpose resolves to the new catalog version; the
        # purposes the mirror left untouched keep their recorded versions.
        self.assertEqual(
            {row.key: row.version for row in MailTemplatePublication.objects.all()}["slack-access"],
            2,
        )
        self.assertEqual(
            {row.key: row.version for row in MailTemplatePublication.objects.all()}[
                "deadline-reminder"
            ],
            1,
        )

    def test_dry_run_never_contacts_relay(self):
        client, transport = self._client()
        output = self._run(client, "--dry-run")

        self.assertEqual(transport.calls, [])
        for template in mail_templates.load_templates():
            self.assertIn(f"would mirror: {template.key}", output)

    def test_a_matching_draft_over_a_stale_published_version_is_republished(self):
        # A run that died between PUT and publish leaves a draft matching
        # the shipped file over a published version carrying the retired
        # contract. The next run must republish from the published
        # snapshot's mismatch, not from the draft's, or sends keep pinning
        # the retired required-context forever.
        client, transport = self._client()
        self._run(client)
        self._seed_published_content(client, transport)
        transport.templates["slack-access"]["versions"][0]["required_context"] = [
            "start_date",
            "verify_email_prompt",
        ]
        # Rows written before the source record existed, so the run has to
        # judge the published snapshot itself.
        MailTemplatePublication.objects.update(source_digest="", source_version=None)

        output = self._run(client)

        self.assertIn("published: slack-access", output)
        self.assertEqual(
            {row.key: row.version for row in MailTemplatePublication.objects.all()}["slack-access"],
            2,
        )

    def test_a_shipped_purpose_missing_from_the_catalog_fails_the_import(self):
        # A shipped purpose the catalog listing never answers for has no
        # version a send could pin. The import must fail the deploy (exit
        # 23) instead of silently leaving sends on the unresolved default.
        client, transport = self._client()
        self._run(client)
        real_templates = client.templates

        def catalog_without_slack_access():
            return tuple(row for row in real_templates() if row["key"] != "slack-access")

        with mock.patch.object(client, "templates", catalog_without_slack_access):
            with self.assertRaises(CommandError):
                self._run(client)
        # The failed import recorded nothing new: the row is the successful
        # first import's, and the deploy stays failed until Relay answers
        # for every shipped purpose.
        self.assertEqual(
            {row.key: row.version for row in MailTemplatePublication.objects.all()}["slack-access"],
            1,
        )


class RelayVariablePathTests(TestCase):
    """Every purpose rendered from exactly the context Relay receives.

    Relay renders a name the context lacks as an empty string, so a template
    that relies on a built-in only reads correctly when the deliver path puts
    it into the payload. The send passes only the purpose's own values, as
    production callers do; the payload is taken from the fake Relay transport
    and rendered the way Relay's ``render_template_string`` does.
    """

    @staticmethod
    def _minimal_context(template):
        context = {key: f"value-{key}" for key in template.required_context}
        context.update(CONTEXT_OVERRIDES)
        return context

    @staticmethod
    def _render_like_relay(text, context):
        return Template(text).render(Context(context, autoescape=False))

    def _relay_payload_context(self, template, *, user, position):
        transport = FakeRelay()
        client = RelayMailClient("https://relay.invalid", "relay-test-key", transport=transport)
        delivery = mail.send(
            purpose=template.key,
            to="learner@example.com",
            context=self._minimal_context(template),
            idempotency_key=f"relay-variable-path-{position}-{template.key}",
            user=user,
        )
        settings_value = {**settings.COMMUNITY_BASE, "MAIL_BACKEND": "relay"}
        with (
            override_settings(COMMUNITY_BASE=settings_value),
            mock.patch("community_base.mail.backends.relay.configured_client", return_value=client),
        ):
            mail_jobs.deliver(None, {"delivery_id": str(delivery.id)})
        sends = [call for call in transport.calls if call.url.endswith("/api/transactional/send")]
        self.assertEqual(len(sends), 1)
        return sends[0].kwargs["json"]["context"]

    def test_every_purpose_greets_and_signs_off_through_relay(self):
        nameless = get_user_model().objects.create_user(
            username="nameless", email="nameless@example.com", password="x"
        )
        named = get_user_model().objects.create_user(
            username="named",
            email="named@example.com",
            password="x",
            first_name="Ada",
        )
        recipients = (("anonymous", None), ("nameless", nameless), ("named", named))
        for template in mail_templates.load_templates():
            for position, (label, user) in enumerate(recipients):
                with self.subTest(template=template.key, recipient=label):
                    context = self._relay_payload_context(template, user=user, position=position)
                    self.assertEqual(context["site_name"], "DataTalks.Club")
                    subject = self._render_like_relay(template.subject, context)
                    body = self._render_like_relay(template.body, context)
                    self.assertNotIn("Hi ,", body)
                    self.assertNotRegex(body, r"(?m)^Hi,")
                    lines = [line.strip() for line in body.splitlines()]
                    self.assertNotIn("—", lines, "no dash-separated sign-off")
                    self.assertNotIn("{{", f"{subject}\n{body}")
                    if user is named and "user_name" in template.body:
                        self.assertIn("Ada", body)
                    if template.key not in NO_SIGN_OFF:
                        signers = ("DataTalks.Club team", "Alexey")
                        self.assertTrue(
                            body.rstrip().endswith(signers), "the sign-off lost its name"
                        )


class ButtonTests(SimpleTestCase):
    def test_a_button_line_becomes_the_shared_table_button(self):
        body = "Intro.\n\n[Confirm your email]({{ confirm_url }}){: .button}\n\nMore."
        expanded = mail_templates.expand_buttons(body)
        self.assertIn('<table role="presentation"', expanded)
        self.assertIn('href="{{ confirm_url }}"', expanded)
        self.assertIn(">Confirm your email</a>", expanded)
        self.assertNotIn("{: .button}", expanded)
        # An ordinary link is untouched.
        self.assertEqual(mail_templates.expand_buttons("[Open]({{ url }})"), "[Open]({{ url }})")

    def test_button_is_the_approved_common_design_blue_with_dark_mode_hooks(self):
        # Hub intake 30ddc8fa: the Relay layout draws the button blue (#315f8f,
        # white text) and restyles the same classes for its dark preference.
        expanded = mail_templates.expand_buttons(
            "[Confirm registration]({{ confirmation_url }}){: .button}"
        )
        self.assertIn('class="btn-td" align="center" bgcolor="#315f8f"', expanded)
        self.assertIn('class="btn-a" href="{{ confirmation_url }}"', expanded)
        self.assertIn("background-color:#315f8f", expanded)
        self.assertIn("color:#ffffff", expanded)
        self.assertNotIn("#0a0a0a", expanded)
        # 44px touch height: 14px padding top and bottom around a 16px/1.2 line.
        self.assertIn("padding:14px 28px;font-size:16px;", expanded)
        self.assertIn("line-height:1.2;", expanded)

    def test_catalog_and_package_renderer_send_the_same_button(self):
        survey = {t.key: t for t in mail_templates.load_templates()}["survey-tree"]
        self.assertIn('<table role="presentation"', survey.body)
        self.assertIn("confirm_url", survey.optional_context)
        loaded = mail_templates.override_loader("survey-tree")
        assert loaded is not None
        _, body, _ = loaded
        self.assertEqual(body, survey.body.strip())
        delivery = EmailDelivery(template_key="survey-tree", recipient_email="x@example.com")
        context = {key: f"V-{key}" for key in survey.required_context}
        rendered = render_delivery(delivery, {**context, "confirm_url": "https://e.x/c?a=1&b=2"})
        self.assertIn('href="https://e.x/c?a=1&amp;b=2"', rendered.body_html)
        # The button comes before the explanation and the thank-you.
        self.assertLess(
            rendered.body_html.index("Confirm newsletter subscription</a>"),
            rendered.body_html.index("we will plant a tree on your behalf"),
        )

    def test_survey_mail_shows_the_certificate_preview_only_when_present(self):
        survey = {template.key: template for template in mail_templates.load_templates()}[
            "survey-tree"
        ]
        context = {key: f"V-{key}" for key in survey.required_context}
        delivery = EmailDelivery(template_key="survey-tree", recipient_email="x@example.com")
        pdf = "https://example.com/signed-certificate/"
        png = "https://example.com/signed-certificate/preview.png"
        rendered = render_delivery(
            delivery, {**context, "certificate_url": pdf, "certificate_image_url": png}
        )
        self.assertIn(f'<a href="{pdf}"><img src="{png}"', rendered.body_html)
        self.assertIn("Download your certificate (PDF)", rendered.body_html)
        self.assertIn("Download your certificate (PDF)", rendered.plain_text)
        self.assertNotIn("PDF to keep", rendered.body_html)
        self.assertNotIn("PDF to keep", rendered.plain_text)

        older_delivery = render_delivery(delivery, {**context, "certificate_url": pdf})
        self.assertIn("Download your certificate (PDF)", older_delivery.body_html)
        self.assertNotIn("<img", older_delivery.body_html)
        without_certificate = render_delivery(delivery, context)
        self.assertNotIn("Download your certificate", without_certificate.body_html)
        self.assertNotIn("<img", without_certificate.body_html)


class DeadlineReminderTemplateTests(SimpleTestCase):
    """The deadline reminder names the work, the deadline and the one action.

    It goes only to learners who still miss that one piece of coursework, so
    the retired "you have something due, go to the course, ignore if you have
    already submitted" wording is gone: homework, project and peer-review
    reminders each name their item, its course, the deadline in the learner's
    timezone and the page where the work is done.
    """

    TEMPLATE_CONTEXT = {
        "user_name": "Ada",
        "site_name": "DataTalks.Club",
        "site_url": "https://datatalks.club",
        "email_subject": (
            "Machine Learning Zoomcamp 2026: Homework 10 is due on "
            "Tuesday, 22 December 2026, 23:00 Europe/Berlin"
        ),
        "intro_text": "Please submit Homework 10 for Machine Learning Zoomcamp 2026.",
        "deadline": "Tuesday, 22 December 2026, 23:00 Europe/Berlin",
        "action_text": "Submit homework",
        "action_url": "https://courses.datatalks.club/ml-zoomcamp/2026/homework/homework-10",
    }

    def template(self):
        return {item.key: item for item in mail_templates.load_templates()}["deadline-reminder"]

    def test_it_names_the_item_the_course_the_deadline_and_the_action(self):
        template = self.template()
        delivery = EmailDelivery(template_key=template.key, recipient_email="learner@example.com")
        rendered = render_delivery(delivery, self.TEMPLATE_CONTEXT)
        self.assertEqual(rendered.subject, self.TEMPLATE_CONTEXT["email_subject"])
        self.assertIn(self.TEMPLATE_CONTEXT["intro_text"], rendered.body_html)
        self.assertIn(f"Deadline: {self.TEMPLATE_CONTEXT['deadline']}", rendered.plain_text)
        self.assertIn(f">{self.TEMPLATE_CONTEXT['action_text']}</a>", rendered.body_html)
        self.assertIn(f'href="{self.TEMPLATE_CONTEXT["action_url"]}"', rendered.body_html)
        # The opt-out information is the footer note, once, not a body paragraph.
        self.assertIn(template.footer_note, rendered.html)
        self.assertNotIn("email settings", rendered.body_html)
        for retired in ("has something due", "Go to the course", "already submitted"):
            self.assertNotIn(retired, f"{rendered.subject}\n{rendered.body_html}")

    def test_the_body_is_one_static_design_with_one_deadline_and_one_button(self):
        template = self.template()
        self.assertIn('<table role="presentation"', template.body)
        self.assertEqual(template.body.count("Deadline:"), 1)
        # No kind branches: the per-kind wording is built per send; the only
        # block tags are the shared unconfirmed-email banner's.
        body_without_banner = template.body.replace(
            "{% if unconfirmed_email_confirm_url %}", ""
        ).replace("{% endif %}", "")
        self.assertNotIn("{%", body_without_banner)
        self.assertEqual([line for line in template.body.splitlines() if line.startswith("#")], [])
        self.assertTrue(template.body.rstrip().endswith(SITE_SIGN_OFF))
