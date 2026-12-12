import ast
import json
from contextlib import contextmanager
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch

from allauth.account.models import EmailAddress
from community_base.mail.backends.ses_local import render_delivery
from community_base.mail.models import EmailDelivery
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from accounts_ext.models import IdentityState
from core.models import MailTemplatePublication
from course_management.relay_campaigns import RelayCampaignError
from slack_access import pending_reminder, services
from slack_access.management.commands.slack_pending_reminder import APPROVAL_ENV
from slack_access.models import Application, Decision, LinkedInEvidence, Membership

PURPOSE = pending_reminder.PURPOSE

#: The owner's copy for the follow-up (#670), with straight apostrophes. The
#: template may arrange it (a list, a quotation, one button) but not reword it.
OWNER_PARAGRAPHS = (
    "Hi there,",
    "It looks like you're still waiting for your invitation to the DataTalks.Club Slack. "
    "We've been dealing with a lot of spam and scam messages, so we've added a verification "
    "step. You can finish your existing request in either of these ways.",
    "Ask a Slack member to vouch for you. Open your request and copy your personal vouch "
    "link. Once an eligible member vouches for you, we'll email you a single-use invitation "
    "that's valid for 24 hours. If it expires unused, you can request manual addition from "
    "the same page.",
    "Use your verified LinkedIn profile. Follow the template on your request page. Publish a "
    "public post that mentions @DataTalksClub, includes the community join link and ends "
    "with your verification code. Paste the link to your published post into your request. "
    "We review posts daily. You can delete yours after we approve your request.",
    "Someone you already know might be in Slack. You can use the template below to ask "
    "around on social media.",
    "Hey everyone! I'm [name], and I [say a little about what you do].",
    "I'd like to join the DataTalksClub Slack to [say what you want to learn or discuss].",
    "If you're already a member and feel comfortable vouching for me, could you use the "
    "link below?",
    "[Paste your personal vouch link here]",
    "See you in Slack,",
    "The DataTalks.Club team",
)


class FakeTransientRelay:
    """Records each transient-list submission and acknowledges it as Relay does."""

    def __init__(self, *, published_version=3, member_count=None):
        self.published_version = published_version
        self.member_count = member_count
        self.submissions = []

    def submit(self, **payload):
        self.submissions.append(payload)
        members = len(payload["members"])
        return {
            "transient_recipient_list": {
                "key": payload["list_key"],
                "member_count": members if self.member_count is None else self.member_count,
            },
            "template_key": payload["template_key"],
            "template_version": payload.get("template_version"),
            "idempotency_key": payload["idempotency_key"],
            "created_count": members,
            "enqueued_count": members,
            "skipped_count": 0,
            "idempotent_replay_count": 0,
            "skipped": [],
        }

    @contextmanager
    def installed(self):
        with (
            patch.object(pending_reminder, "submit_transient_list", side_effect=self.submit),
            patch.object(
                pending_reminder, "relay_published_version", return_value=self.published_version
            ),
        ):
            yield self


class PendingReminderCopyTests(SimpleTestCase):
    def test_the_owners_copy_reaches_text_and_html_verbatim(self):
        url = pending_reminder.request_url()
        self.assertEqual(url, "https://datatalks.club/community/slack/")
        delivery = EmailDelivery(
            template_key=PURPOSE, category="account", recipient_email="preview@example.invalid"
        )
        rendered = render_delivery(delivery, {"request_url": url})
        self.assertEqual(rendered.subject, "How to join the DataTalks.Club Slack")
        for text in (rendered.body_html, rendered.plain_text):
            for paragraph in OWNER_PARAGRAPHS:
                self.assertIn(paragraph, text)
            # Nothing per recipient: the mail carries no vouch link or invitation.
            self.assertNotIn("/vouch/", text)
            self.assertNotIn("invite=", text)
        # One call to action, in the owner's words.
        self.assertIn(f'href="{url}"', rendered.html)
        self.assertIn(f"Open your Slack request ({url})", rendered.plain_text)
        self.assertEqual(rendered.body_html.count("<table"), 1)
        # The two ways as a list, and the sample post quoted once.
        self.assertEqual(rendered.body_html.count("<ol>"), 1)
        self.assertEqual(rendered.body_html.count("<li>"), 2)
        # Each way links to its own explanation on the Slack page.
        for anchor in ("member-vouch", "linkedin-verification"):
            link = f"https://datatalks.club/slack#{anchor}"
            self.assertIn(f'href="{link}"', rendered.body_html)
            self.assertIn(f"({link})", rendered.plain_text)


class PendingReminderTests(TestCase):
    def application(self, label, *, verified=True, **fields):
        user = get_user_model().objects.create_user(
            username=label, email=f"{label}@example.invalid"
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=verified)
        return Application.objects.create(user=user, **fields)

    def publish(self):
        MailTemplatePublication.objects.update_or_create(key=PURPOSE, defaults={"version": 3})

    def approved_digest(self, cutoff=None):
        return pending_reminder.snapshot(cutoff or timezone.now()).approval_digest

    def test_confined_to_pending_applicants_who_have_no_usable_evidence(self):
        eligible = self.application("eligible")
        awaiting_post = self.application("awaiting-post")
        mismatched = self.application("mismatched")
        LinkedInEvidence.objects.create(application=awaiting_post, code="DTC-AWAIT")
        LinkedInEvidence.objects.create(
            application=mismatched, code="DTC-FIX", status=LinkedInEvidence.Status.MISMATCHED
        )
        self.application("unverified", verified=False)
        self.application("rejected", state=Application.State.REJECTED)
        self.application("banned", state=Application.State.BANNED)
        self.application("joined", joined_at=timezone.now())
        self.application("renewal", approval_source=Application.VOUCH_APPROVAL)
        self.application("approved-before", approved_at=timezone.now())
        inactive = self.application("inactive")
        get_user_model().objects.filter(pk=inactive.user_id).update(is_active=False)
        quarantined = self.application("quarantined")
        IdentityState.objects.filter(user=quarantined.user).update(
            identity_state=IdentityState.States.QUARANTINED
        )
        absorbed = self.application("absorbed")
        IdentityState.objects.filter(user=absorbed.user).update(
            identity_state=IdentityState.States.ABSORBED
        )
        stale_email = self.application("stale-email")
        # A stale identity index must not validate the account's old address.
        get_user_model().objects.filter(pk=stale_email.user_id).update(email="new@example.invalid")
        wildcard = self.application("withXwildcard")
        get_user_model().objects.filter(pk=wildcard.user_id).update(
            email="with_wildcard@example.invalid"
        )
        member = self.application("member")
        sponsor = Membership.objects.create(user=member.user, slack_user_id="USYNTH01")
        suspended = self.application("suspended")
        Membership.objects.create(
            user=suspended.user, slack_user_id="USYNTH02", banned_at=timezone.now(), present=False
        )
        self.application("sponsored", sponsor=sponsor)
        Decision.objects.create(application=self.application("vouched"), action="vouch")
        Decision.objects.create(
            application=self.application("old-approval"), action="approve_linkedin"
        )
        for status in (LinkedInEvidence.Status.SUBMITTED, LinkedInEvidence.Status.VERIFIED):
            LinkedInEvidence.objects.create(
                application=self.application(status), code=f"DTC-{status}", status=status
            )
        cutoff = timezone.now()
        newer = self.application("after-cutoff")
        Application.objects.filter(pk=newer.pk).update(created_at=cutoff + timedelta(seconds=1))
        self.assertSetEqual(
            set(pending_reminder.snapshot(cutoff).public_ids),
            {eligible.public_id, awaiting_post.public_id, mismatched.public_id},
        )

    def test_aggregate_preview_and_one_approved_submission(self):
        application = self.application("pending")
        cutoff = timezone.now().isoformat()
        self.publish()
        out = StringIO()
        call_command("slack_pending_reminder", cutoff=cutoff, stdout=out)
        preview = json.loads(out.getvalue())
        self.assertEqual(preview["eligible"], 1)
        self.assertEqual(preview["template_version"], 3)
        # Aggregates only: no identifier, key or address leaves the dry run.
        for private in (
            str(application.public_id),
            application.user.email,
            str(application.vouch_key),
        ):
            self.assertNotIn(private, out.getvalue())
        self.assertEqual(
            set(preview), {"eligible", "batch_digest", "copy_sha256", "template_version"}
        )
        relay = FakeTransientRelay()
        with relay.installed():
            with (
                patch.dict("os.environ", {APPROVAL_ENV: ""}),
                self.assertRaisesMessage(CommandError, "owner-approved batch digest is required"),
            ):
                call_command("slack_pending_reminder", cutoff=cutoff, enqueue=True)
            with (
                patch.dict("os.environ", {APPROVAL_ENV: "0" * 64}),
                self.assertRaisesMessage(CommandError, "no longer matches"),
            ):
                call_command("slack_pending_reminder", cutoff=cutoff, enqueue=True)
            self.assertEqual(relay.submissions, [])
            # The operator may paste the digest with the quotes or spaces around it.
            with patch.dict("os.environ", {APPROVAL_ENV: f'  "{preview["batch_digest"]}"  '}):
                out = StringIO()
                call_command("slack_pending_reminder", cutoff=cutoff, enqueue=True, stdout=out)
        key = f"{PURPOSE}-{preview['batch_digest'][:32]}"
        self.assertEqual(
            json.loads(out.getvalue()),
            {
                "batch_key": key,
                "members": 1,
                "created_count": 1,
                "enqueued_count": 1,
                "skipped_count": 0,
                "idempotent_replay_count": 0,
            },
        )
        for private in (application.user.email, str(application.vouch_key), "@"):
            self.assertNotIn(private, out.getvalue())
        # One request for the whole batch, keyed by the approved batch.
        self.assertEqual(len(relay.submissions), 1)
        submission = relay.submissions[0]
        self.assertEqual(submission["list_key"], key)
        self.assertEqual(submission["idempotency_key"], key)
        self.assertEqual(submission["template_key"], PURPOSE)
        self.assertEqual(
            submission["context"],
            {"request_url": pending_reminder.request_url(), "site_name": "DataTalks.Club"},
        )
        self.assertEqual(
            submission["members"],
            [
                {
                    "source_object_key": f"application-{application.public_id}",
                    "email": application.user.email,
                    "metadata": {},
                }
            ],
        )
        # Nothing about the applicant beyond the address: no vouch link, no invitation.
        self.assertNotIn(str(application.vouch_key), str(submission))
        # Relay owns delivery and status: the site records no delivery rows.
        self.assertFalse(EmailDelivery.objects.filter(purpose=PURPOSE).exists())

    def test_the_client_makes_one_http_call_to_the_transient_list_endpoint(self):
        application = self.application("pending")
        other = self.application("second")
        self.publish()
        cutoff = timezone.now()
        approved = self.approved_digest(cutoff)
        key = f"{PURPOSE}-{approved[:32]}"
        calls = []

        def fake_request(method, url, **kwargs):
            calls.append((method, url, kwargs["json"]))
            body = kwargs["json"]
            response = Mock(status_code=202, content=b"{}")
            response.json.return_value = {
                "transient_recipient_list": {
                    "key": body["list"]["key"],
                    "member_count": len(body["members"]),
                },
                "template_key": body["template_key"],
                "template_version": body.get("template_version"),
                "idempotency_key": body["idempotency_key"],
                "created_count": 2,
                "enqueued_count": 2,
                "skipped_count": 0,
                "idempotent_replay_count": 0,
            }
            return response

        relay_settings = {
            **settings.COMMUNITY_BASE,
            "RELAY_BASE_URL": "https://relay.invalid",
            "RELAY_API_KEY": "relay-test-key",
        }
        with (
            override_settings(COMMUNITY_BASE=relay_settings),
            patch.object(pending_reminder, "relay_published_version", return_value=3),
            patch("course_management.relay_campaigns.requests.request", side_effect=fake_request),
        ):
            result = pending_reminder.enqueue(cutoff, approved)
        self.assertEqual(result["members"], 2)
        self.assertEqual(len(calls), 1)
        method, url, body = calls[0]
        self.assertEqual(
            (method, url),
            ("POST", "https://relay.invalid/api/transient-recipient-lists/transactional-send"),
        )
        self.assertEqual(body["list"], {"key": key, "name": "Slack pending request follow-up"})
        self.assertEqual(body["idempotency_key"], key)
        self.assertEqual(body["template_version"], 3)
        self.assertNotIn("category_tag", body)
        self.assertEqual(
            {member["email"] for member in body["members"]},
            {application.user.email, other.user.email},
        )

    def test_a_receipt_without_the_pinned_version_is_an_error(self):
        self.application("pending")
        self.publish()
        cutoff = timezone.now()
        relay = FakeTransientRelay()
        unpinned = relay.submit

        def submit(**payload):
            return unpinned(**payload) | {"template_version": None}

        with (
            patch.object(relay, "submit", side_effect=submit),
            relay.installed(),
            self.assertRaisesMessage(RelayCampaignError, "approved template version"),
        ):
            pending_reminder.enqueue(cutoff, self.approved_digest(cutoff))

    def test_readback_and_cancel_address_the_approved_batch_only(self):
        digest = "a" * 64
        key = f"{PURPOSE}-{'a' * 32}"
        calls = []

        def fake_request(method, url, **kwargs):
            calls.append((method, url, kwargs.get("json")))
            response = Mock(status_code=200, content=b"{}")
            response.json.return_value = {
                "idempotency_key": key,
                "message_count": 2,
                "status_counts": {"skipped": 2},
                "pending_count": 0,
                "skip_reasons": {"batch_cancelled": 2},
                "template_versions": [3],
                "cancelled_count": 2,
                "not_cancellable_count": 0,
                "first_created_at": "2026-12-11T00:00:00Z",
            }
            return response

        relay_settings = {
            **settings.COMMUNITY_BASE,
            "RELAY_BASE_URL": "https://relay.invalid",
            "RELAY_API_KEY": "relay-test-key",
        }
        with (
            override_settings(COMMUNITY_BASE=relay_settings),
            patch("course_management.relay_campaigns.requests.request", side_effect=fake_request),
            patch.dict("os.environ", {APPROVAL_ENV: digest}),
        ):
            read_out, cancel_out = StringIO(), StringIO()
            call_command("slack_pending_reminder", readback=True, stdout=read_out)
            call_command("slack_pending_reminder", cancel=True, stdout=cancel_out)
            with self.assertRaisesMessage(CommandError, "Use one of"):
                call_command("slack_pending_reminder", readback=True, cancel=True)
        base = "https://relay.invalid/api/transient-recipient-lists/batches/"
        self.assertEqual(
            [(method, url) for method, url, _ in calls],
            [("GET", base + key), ("POST", base + key + "/cancel")],
        )
        cancelled = json.loads(cancel_out.getvalue())
        self.assertEqual(cancelled["batch_key"], key)
        self.assertEqual(cancelled["cancelled_count"], 2)
        self.assertEqual(cancelled["skip_reasons"], {"batch_cancelled": 2})
        self.assertNotIn("first_created_at", cancelled)
        self.assertEqual(json.loads(read_out.getvalue())["status_counts"], {"skipped": 2})

    def test_an_unacknowledged_submission_is_an_error(self):
        self.application("pending")
        self.publish()
        cutoff = timezone.now()
        relay = FakeTransientRelay(member_count=0)
        with (
            relay.installed(),
            self.assertRaisesMessage(RelayCampaignError, "did not acknowledge"),
        ):
            pending_reminder.enqueue(cutoff, self.approved_digest(cutoff))

    def test_a_changed_audience_refuses_the_whole_batch(self):
        self.application("pending")
        cutoff = timezone.now()
        approved = self.approved_digest(cutoff)
        self.publish()
        # Anything that moves the audience since the approval: here one more
        # eligible request inside the cutoff.
        late = self.application("late")
        Application.objects.filter(pk=late.pk).update(created_at=cutoff - timedelta(days=1))
        relay = FakeTransientRelay()
        with (
            relay.installed(),
            self.assertRaisesMessage(pending_reminder.BatchChanged, "no longer matches"),
        ):
            pending_reminder.enqueue(cutoff, approved)
        self.assertEqual(relay.submissions, [])

    def test_an_unpublished_template_blocks_enqueue(self):
        self.application("pending")
        cutoff = timezone.now()
        out = StringIO()
        call_command("slack_pending_reminder", cutoff=cutoff.isoformat(), stdout=out)
        self.assertIsNone(json.loads(out.getvalue())["template_version"])
        relay = FakeTransientRelay()
        with (
            relay.installed(),
            self.assertRaisesMessage(pending_reminder.BatchChanged, "no longer matches"),
        ):
            pending_reminder.enqueue(cutoff, self.approved_digest(cutoff))
        self.assertEqual(relay.submissions, [])

    def test_a_newer_relay_template_version_refuses_the_batch(self):
        self.application("pending")
        self.publish()
        cutoff = timezone.now()
        for version in (None, 2, 4):
            relay = FakeTransientRelay(published_version=version)
            with (
                self.subTest(version=version),
                relay.installed(),
                self.assertRaisesMessage(pending_reminder.BatchChanged, "approved version"),
            ):
                pending_reminder.enqueue(cutoff, self.approved_digest(cutoff))
            self.assertEqual(relay.submissions, [])

    def test_each_request_is_checked_again_before_the_batch_is_submitted(self):
        cases = {
            "vouched": lambda application: Decision.objects.create(
                application=application, action="vouch"
            ),
            "sponsored": lambda application: Application.objects.filter(pk=application.pk).update(
                sponsor=Membership.objects.create(
                    user=self.application(f"sponsor-{application.pk}").user,
                    slack_user_id=f"USPONSOR{application.pk}",
                )
            ),
            "linkedin-submitted": lambda application: LinkedInEvidence.objects.create(
                application=application,
                code=f"DTC-{application.pk}",
                status=LinkedInEvidence.Status.SUBMITTED,
            ),
            "linkedin-verified": lambda application: LinkedInEvidence.objects.create(
                application=application,
                code=f"DTC-{application.pk}",
                status=LinkedInEvidence.Status.VERIFIED,
            ),
            "already-a-member": lambda application: Membership.objects.create(
                user=application.user, slack_user_id=f"U{application.pk}"
            ),
            "not-pending": lambda application: Application.objects.filter(pk=application.pk).update(
                state=Application.State.REJECTED
            ),
            "account-inactive": lambda application: (
                get_user_model().objects.filter(pk=application.user_id).update(is_active=False)
            ),
            "identity-quarantined": lambda application: IdentityState.objects.filter(
                user=application.user
            ).update(identity_state=IdentityState.States.QUARANTINED),
            "address-unverified": lambda application: EmailAddress.objects.filter(
                user=application.user
            ).update(verified=False),
            "address-changed": lambda application: (
                get_user_model()
                .objects.filter(pk=application.user_id)
                .update(email="moved@example.invalid")
            ),
        }
        self.publish()
        for label, change in cases.items():
            with self.subTest(case=label):
                Application.objects.all().delete()
                application = self.application(label)
                cutoff = timezone.now()
                # Approved while the request was eligible, as a real batch is.
                approved = self.approved_digest(cutoff)
                change(application)
                relay = FakeTransientRelay()
                with relay.installed(), self.assertRaises(pending_reminder.BatchChanged):
                    pending_reminder.enqueue(cutoff, approved)
                self.assertEqual(relay.submissions, [])

    def test_a_request_that_changes_after_the_snapshot_fails_closed(self):
        application = self.application("pending")
        self.publish()
        cutoff = timezone.now()
        approved = self.approved_digest(cutoff)
        relay = FakeTransientRelay()
        # The per-row recheck catches what the audience hash cannot: a change
        # that lands between the snapshot and the row lock.
        with (
            relay.installed(),
            patch.object(services, "lock_pending_reminder_recipient", return_value=None),
            self.assertRaisesMessage(pending_reminder.BatchChanged, "no longer eligible"),
        ):
            pending_reminder.enqueue(cutoff, approved)
        self.assertEqual(relay.submissions, [])
        self.assertTrue(Application.objects.filter(pk=application.pk).exists())

    def test_the_recipient_lock_holds_the_verified_address_and_identity(self):
        user = self.application("pending").user
        get_user_model().objects.filter(pk=user.pk).update(email="  Pending@Example.Invalid ")
        recipient = services.lock_pending_reminder_recipient(user.pk)
        self.assertEqual((recipient[0].pk, recipient[1]), (user.pk, "pending@example.invalid"))
        changes = {
            "inactive": lambda account: (
                get_user_model().objects.filter(pk=account.pk).update(is_active=False)
            ),
            "quarantined": lambda account: IdentityState.objects.filter(user=account).update(
                identity_state=IdentityState.States.QUARANTINED
            ),
            "unverified": lambda account: EmailAddress.objects.filter(user=account).update(
                verified=False
            ),
            "moved": lambda account: (
                get_user_model().objects.filter(pk=account.pk).update(email="moved@example.invalid")
            ),
        }
        for label, change in changes.items():
            with self.subTest(case=label):
                account = self.application(f"lock-{label}").user
                change(account)
                self.assertIsNone(services.lock_pending_reminder_recipient(account.pk))
        self.assertIsNone(services.lock_pending_reminder_recipient(0))

    def test_global_transactional_dry_run_refuses_before_relay(self):
        self.application("transactional-dry-run")
        self.publish()
        cutoff = timezone.now()
        relay = FakeTransientRelay()
        with (
            relay.installed(),
            patch.object(pending_reminder, "get_bool_setting", return_value=True),
            self.assertRaisesMessage(pending_reminder.BatchChanged, "in dry-run mode"),
        ):
            pending_reminder.enqueue(cutoff, self.approved_digest(cutoff))
        self.assertEqual(relay.submissions, [])

    def test_the_command_needs_a_cutoff(self):
        with self.assertRaisesMessage(CommandError, "--cutoff is required"):
            call_command("slack_pending_reminder")

    def test_the_command_refuses_an_unusable_cutoff_or_digest(self):
        self.application("pending")
        self.publish()
        for cutoff in ("not-a-date", "2026-12-10T12:00:00", "2999-01-01T00:00:00+00:00"):
            with (
                self.subTest(cutoff=cutoff),
                self.assertRaisesMessage(CommandError, "--cutoff must be"),
            ):
                call_command("slack_pending_reminder", cutoff=cutoff)
        for digest in ("", "not-a-digest", "abc"):
            with (
                self.subTest(digest=digest),
                patch.dict("os.environ", {APPROVAL_ENV: digest}),
                self.assertRaises(CommandError),
            ):
                call_command(
                    "slack_pending_reminder", cutoff=timezone.now().isoformat(), enqueue=True
                )
        self.assertFalse(EmailDelivery.objects.filter(purpose=PURPOSE).exists())


class PendingReminderRelayContractTests(SimpleTestCase):
    """Relay client contract (bots-management t3309u-t3310u), clause 4."""

    def test_no_loop_over_recipients_calls_a_send(self):
        source = Path(pending_reminder.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
                body = ast.unparse(node)
                for send in (
                    "send_package_mail",
                    "submit_transient_list",
                    "/api/transactional/send",
                    "community_base.mail",
                ):
                    self.assertNotIn(send, body)
        # The whole batch goes to Relay in exactly one call site.
        self.assertEqual(source.count("submit_transient_list("), 1)
