"""Template bodies published with the Relay CLI reach new DTC deliveries (intake 3aed1d2b).

Owner requirement: "these templates should be editable without releasing
relay - just using cli". A compatible CLI publish is pinned by newly created
deliveries without any release, survives a deploy whose repository file is
unchanged, and never alters a delivery that already exists.
"""

from __future__ import annotations

import copy
from io import StringIO
from unittest import mock

from community_base import mail
from community_base.mail import jobs as mail_jobs
from community_base.mail.models import EmailDelivery
from community_base.mail.relay import RelayMailClient
from community_base.testing import FakeRelay
from community_base.testing.relay import FakeResponse
from django.conf import settings
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings

from core import mail_templates
from core.mail_template_jobs import MAIL_TEMPLATE_VERSIONS_SCHEDULE
from core.mail_template_versions import refresh_published_versions
from core.models import MailTemplatePublication
from core.ttl_cache import clear_all_ttl_caches

KEY = "deadline-reminder"


class PublishingRelay(FakeRelay):
    """FakeRelay whose publish snapshots the draft, newest version first, like Relay."""

    def _template_request(self, method, path, payload):
        response = super()._template_request(method, path, payload)
        key, _, action = path.removeprefix("/api/transactional/templates/").partition("/")
        template = self.templates.get(key)
        if method == "POST" and action == "publish" and template is not None:
            version = template["versions"][-1]
            for field in ("subject", "markdown_body", "required_context"):
                version[field] = copy.deepcopy(template.get(field))
        if method == "GET" and action == "versions" and template is not None:
            versions = sorted(template["versions"], key=lambda row: row["version"], reverse=True)
            return FakeResponse(200, {"versions": copy.deepcopy(versions)})
        return response


def template(key=KEY):
    return {row.key: row for row in mail_templates.load_templates()}[key]


class CliPublishedVersionTests(TestCase):
    def setUp(self):
        clear_all_ttl_caches()
        self.transport = PublishingRelay()
        self.relay = RelayMailClient(
            "https://relay.example.com", "relay-test-key", transport=self.transport
        )

    def import_templates(self, *arguments):
        output = StringIO()
        with mock.patch(
            "core.management.commands.import_mail_templates.relay_client",
            return_value=self.relay,
        ):
            call_command("import_mail_templates", *arguments, stdout=output)
        return output.getvalue()

    def cli_publish(self, key=KEY, **changes):
        """What ``relay operator templates edit`` + ``publish --confirm`` do."""

        stored = {row["key"]: row for row in self.relay.templates()}[key]
        draft = {
            field: stored[field]
            for field in ("name", "subject", "markdown_body", "required_context")
        }
        draft.update(changes)
        self.relay.put_template(key, draft)
        return self.relay.publish_template(key)["version"]

    def pin(self, key=KEY):
        return MailTemplatePublication.objects.get(key=key).version

    def publishes(self):
        return [call for call in self.transport.calls if call.url.endswith("/publish")]

    def send(self, idempotency_key, key=KEY):
        context = {name: f"value-{name}" for name in template(key).required_context}
        return mail.send(
            purpose=key, to="learner@example.com", context=context, idempotency_key=idempotency_key
        )

    def deliver(self, delivery):
        settings_value = {**settings.COMMUNITY_BASE, "MAIL_BACKEND": "relay"}
        with (
            override_settings(COMMUNITY_BASE=settings_value),
            mock.patch(
                "community_base.mail.backends.relay.configured_client", return_value=self.relay
            ),
        ):
            mail_jobs.deliver(None, {"delivery_id": str(delivery.id)})
        sends = [call for call in self.transport.calls if call.url.endswith("/transactional/send")]
        return sends[-1].kwargs["json"]

    def test_a_cli_publish_is_pinned_by_new_sends_and_pending_mail_keeps_its_version(self):
        self.import_templates()
        self.assertEqual(self.pin(), 1)
        pending = self.send("pending-before-cli-edit")
        self.assertEqual(pending.template_version, 1)

        body = template().body.replace("Hi", "Hello", 1)
        self.assertEqual(self.cli_publish(markdown_body=body), 2)
        changes = refresh_published_versions(self.relay)

        self.assertEqual(
            [(change.key, change.previous, change.version) for change in changes], [(KEY, 1, 2)]
        )
        self.assertEqual(self.pin(), 2)
        fresh = self.send("new-after-cli-edit")
        self.assertEqual(fresh.template_version, 2)
        # The delivery created before the edit is immutable: it and any retry
        # render the version pinned at enqueue.
        pending.refresh_from_db()
        self.assertEqual(pending.template_version, 1)
        self.assertEqual(self.deliver(pending)["template_version"], 1)
        self.assertEqual(self.deliver(fresh)["template_version"], 2)
        # An idempotent replay returns the existing delivery and its pin.
        self.assertEqual(self.send("pending-before-cli-edit").pk, pending.pk)
        self.assertEqual(EmailDelivery.objects.get(pk=pending.pk).template_version, 1)

    def test_a_deploy_with_an_unchanged_file_keeps_the_cli_edit(self):
        self.import_templates()
        body = template().body + "\nEdited with the Relay CLI.\n"
        self.cli_publish(markdown_body=body)
        publishes_before = len(self.publishes())

        output = self.import_templates()

        self.assertEqual(len(self.publishes()), publishes_before)
        self.assertIn(f"unchanged: {KEY}", output)
        self.assertIn(f"pinned: {KEY} v2 (published over repository v1)", output)
        self.assertEqual(self.pin(), 2)
        stored = {row["key"]: row for row in self.relay.templates()}[KEY]
        self.assertEqual(stored["markdown_body"], body, "the deploy must not overwrite the draft")
        # A further deploy is a no-op as well.
        self.import_templates()
        self.assertEqual(len(self.publishes()), publishes_before)
        self.assertEqual(self.pin(), 2)

    def test_an_unpublished_cli_draft_is_neither_sent_nor_overwritten(self):
        self.import_templates()
        self.relay.put_template(KEY, {**template().draft(), "subject": "work in progress"})

        self.import_templates()
        refresh_published_versions(self.relay)

        self.assertEqual(self.pin(), 1)
        stored = {row["key"]: row for row in self.relay.templates()}[KEY]
        self.assertEqual(stored["subject"], "work in progress")

    def test_a_version_needing_context_the_site_does_not_send_is_never_pinned(self):
        self.import_templates()
        compatible = self.cli_publish(markdown_body=template().body + "\nv2\n")
        required = [*template().required_context, "coupon_code"]
        self.cli_publish(
            markdown_body=template().body + "\n{{ coupon_code }}\n", required_context=required
        )

        with self.assertLogs("core.mail_template_versions", "WARNING") as logs:
            refresh_published_versions(self.relay)

        self.assertEqual(self.pin(), compatible)
        self.assertIn("missing=coupon_code", "\n".join(logs.output))
        # Dropping a required name is compatible: the send still provides it.
        fewer = list(template().required_context[1:])
        newest = self.cli_publish(required_context=fewer)
        refresh_published_versions(self.relay)
        self.assertEqual(self.pin(), newest)

    def test_a_repository_change_republishes_over_the_cli_edit(self):
        self.import_templates()
        self.cli_publish(markdown_body=template().body + "\nCLI\n")
        refresh_published_versions(self.relay)
        self.assertEqual(self.pin(), 2)
        # The next release ships a changed file, e.g. a new required context.
        MailTemplatePublication.objects.filter(key=KEY).update(source_digest="0" * 64)

        output = self.import_templates()

        self.assertIn(f"published: {KEY}", output)
        row = MailTemplatePublication.objects.get(key=KEY)
        self.assertEqual((row.version, row.source_version), (3, 3))
        self.assertEqual(row.source_digest, template().source_digest())
        # CLI versions made on top of the previous copy are never pinned again.
        self.assertEqual(refresh_published_versions(self.relay), [])
        self.assertEqual(self.pin(), 3)

    def test_restore_republishes_the_repository_copy(self):
        self.import_templates()
        self.cli_publish(markdown_body="Broken edit")
        refresh_published_versions(self.relay)

        output = self.import_templates("--restore", KEY)

        self.assertIn(f"restored: {KEY}", output)
        self.assertEqual(self.pin(), 3)
        stored = {row["key"]: row for row in self.relay.templates()}[KEY]
        self.assertEqual(stored["markdown_body"], template().body)
        with self.assertRaises(CommandError):
            self.import_templates("--restore", "no-such-purpose")

    def test_first_run_after_upgrade_keeps_an_earlier_cli_publish(self):
        # Rows written by the previous import carry no source record.
        self.import_templates()
        MailTemplatePublication.objects.update(source_digest="", source_version=None)
        self.cli_publish(markdown_body=template().body + "\nEarlier CLI edit\n")
        publishes_before = len(self.publishes())

        self.import_templates()

        self.assertEqual(len(self.publishes()), publishes_before)
        row = MailTemplatePublication.objects.get(key=KEY)
        self.assertEqual((row.version, row.source_version), (2, 1))

    def test_first_run_after_upgrade_publishes_a_file_reverted_to_older_text(self):
        self.import_templates()
        old_body = template().body
        # A later release published new text (v2) and the previous import pinned it ...
        self.relay.put_template(KEY, {**template().draft(), "markdown_body": "Newer text"})
        self.relay.publish_template(KEY)
        MailTemplatePublication.objects.filter(key=KEY).update(
            version=2, source_digest="", source_version=None
        )
        # ... and this release reverts the file to v1's text.
        output = self.import_templates()

        self.assertIn(f"published: {KEY}", output)
        self.assertEqual(self.pin(), 3)
        latest = self.relay.template_versions(KEY)[0]
        self.assertEqual(latest["markdown_body"], old_body)

    def test_refresh_leaves_rows_the_deploy_has_not_mirrored_for_this_file(self):
        self.import_templates()
        self.cli_publish(markdown_body=template().body + "\nCLI\n")
        # An older image (or a run before this release's import) ships another file.
        MailTemplatePublication.objects.filter(key=KEY).update(source_digest="f" * 64)

        self.assertEqual(refresh_published_versions(self.relay), [])
        self.assertEqual(self.pin(), 1)

    def test_refresh_command_and_worker_schedule(self):
        self.import_templates()
        self.cli_publish(markdown_body=template().body + "\nCLI\n")
        output = StringIO()
        with mock.patch(
            "core.management.commands.refresh_mail_template_versions.relay_client",
            return_value=self.relay,
        ):
            call_command("refresh_mail_template_versions", stdout=output)
        self.assertIn(f"pinned: {KEY} v1 -> v2 (repository v1)", output.getvalue())
        self.assertIn(f"in use: {KEY} v2 (repository v1)", output.getvalue())

    def test_the_refresh_runs_on_the_worker_every_five_minutes(self):
        from community_base.jobs.registry import registered_schedules

        from core.tests import test_bootstrap_context

        definition = {item.name: item for item in registered_schedules()}[
            MAIL_TEMPLATE_VERSIONS_SCHEDULE
        ]
        self.assertEqual(definition.cron, "*/5 * * * *")
        result = test_bootstrap_context.BootstrapParserTests().import_deployed_settings(
            "production",
            command=(
                "from website.settings import worker; "
                f"assert {MAIL_TEMPLATE_VERSIONS_SCHEDULE!r} in worker.WORKER_LOCAL_SCHEDULES"
            ),
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_send_path_reads_the_refreshed_pin_after_the_cache_window(self):
        from core.mail_templates import published_version

        self.import_templates()
        self.assertEqual(published_version(KEY), 1)
        self.cli_publish(markdown_body=template().body + "\nCLI\n")
        refresh_published_versions(self.relay)
        # Same process: the refresh invalidates the cache at once. Other
        # processes see it within the 60 s TTL.
        self.assertEqual(published_version(KEY), 2)
